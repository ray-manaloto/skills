"""Let Codex on pc read every changed plugin, and collect its answers for catalog-bump.yml.

    python3 scripts/read_with_codex.py STATE_DIR

The hourly timer of dotfiles-v2 runs this in a fresh checkout of `main` and then
sends STATE_DIR/payload.json as the `client_payload` of its event. Nothing is
decided here: the workflow builds the same requests itself and judges the answers
(`text_verdicts.py`). Codex runs on the subscription, in an empty folder, without
our settings, MCP servers or a usable tool. If it still tries one, its answer is
thrown away. The same change is read once. Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import text_verdicts as tv

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("catalog", "catalog-live")
MODEL = "gpt-6.2-sol"
EFFORT = "medium"
TIMEOUT_S = 300
# The next event is due after an hour. What is not read by then goes on in the next one.
READING_TIME_S = 1200
AT_ONCE = 4
# The first reading of a large plugin takes most of an hour's allowance, so only one is read at a time.
LARGE = 10
MAX_ATTEMPTS = 3
# GitHub takes 65,535 characters of client_payload. What does not fit goes with a later event.
MAX_PAYLOAD_BYTES = 60_000
# Everything that could act or bring in text of its own. Without the code mode host, tool calls fail.
OFF = (
    "shell_tool", "unified_exec", "code_mode_host", "apps", "plugins", "hooks", "goals", "multi_agent", "view_image",
    "image_generation", "browser_use", "browser_use_external", "in_app_browser", "sleep_tool", "tool_suggest",
)
HARMLESS_ITEMS = frozenset({"agent_message", "reasoning", "error"})


class Unusable(Exception):
    """Codex finished, but this answer does not count."""


class Unavailable(Exception):
    """Codex could not answer at all, so the next hour tries again."""


def collect(requests_dir: Path) -> None:
    """Write the requests, exactly like the `collect` job of the workflow."""
    for package in PACKAGES:
        subprocess.run(
            [
                sys.executable, "scripts/catalog_bump.py", "update", "--dry-run", "--skip-apm-crosscheck",
                "--apm-file", f"{package}/apm.yml", "--sources-file", f"{package}-sources.toml",
                "--texts-dir", str(requests_dir),
            ],
            cwd=ROOT, check=False, stdin=subprocess.DEVNULL,
        )  # The workflow reports a broken plugin; here it only means no request.


def final_answer(stdout: str) -> object:
    """Return the message that ended a finished turn in which Codex used no tool."""
    try:
        events = [json.loads(line) for line in stdout.split("\n") if line.startswith("{")]
        items = [event["item"] for event in events if str(event["type"]).startswith("item.")]
        used = sorted({item["type"] for item in items} - HARMLESS_ITEMS)
        if used:
            raise Unusable(f"it tried to use a tool ({', '.join(used)})")
        if not events or events[-1]["type"] != "turn.completed":
            raise Unavailable("it did not finish")
        last = events[-2]  # After an error, an earlier message is no answer.
        if last["type"] != "item.completed" or last["item"]["type"] != "agent_message":
            raise Unusable("it did not end with an answer")
        return json.loads(last["item"]["text"])
    except (ValueError, KeyError, TypeError, IndexError):
        raise Unusable("its answer is not JSON") from None


def ask(request: dict) -> object:
    with tempfile.TemporaryDirectory(prefix="read-with-codex-") as tmp:
        empty = Path(tmp) / "empty"
        empty.mkdir()
        schema = Path(tmp) / "schema.json"
        schema.write_text(json.dumps(tv.ANSWER_SCHEMA), encoding="utf-8")
        command = [
            "codex", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "--cd", str(empty), "--sandbox", "read-only", "--web-search", "disabled", "--no-subagents",
            *(arg for feature in OFF for arg in ("--disable", feature)),
            "-c", 'approval_policy="never"', "-c", "skills.include_instructions=false",
            "-c", f"developer_instructions={json.dumps(tv.SYSTEM_PROMPT, ensure_ascii=False)}",
            "--model", MODEL, "--effort", EFFORT, "--output-schema", str(schema), "--json", "-",
        ]
        env = {name: os.environ[name] for name in ("PATH", "HOME", "CODEX_HOME") if name in os.environ}
        try:
            done = subprocess.run(
                command, input=json.dumps(request, ensure_ascii=False), cwd=empty, env=env,
                capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable(type(exc).__name__) from None
    if done.returncode:
        raise Unavailable(f"exit code {done.returncode}")
    answer = final_answer(done.stdout)
    verdict = tv.judge(request, answer)
    if not verdict["read"]:
        raise Unusable(verdict["reasons"][0].rpartition("no verdict, ")[2])
    if size(answer) > MAX_PAYLOAD_BYTES - 1000:
        raise Unusable("its answer is too long to be sent")
    return answer


def load(path: Path) -> dict:
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        return stored if isinstance(stored, dict) else {}
    except (OSError, ValueError):
        return {}


def read(name: str, request: dict, answers_dir: Path, deadline: float = float("inf")) -> dict:
    """Return the stored or new answer to one request, or the problem with it."""
    target = answers_dir / f"{tv.digest(request)}.json"
    stored = load(target)
    if "answer" in stored:
        print(f"{name}: already read")
        return stored
    attempts = int(stored.get("attempts", 0))
    if problem := tv.unreadable(request):
        stored = {**stored, "problem": problem}
    elif attempts < MAX_ATTEMPTS and time.monotonic() > deadline:
        stored = stored if "problem" in stored else {"problem": "Codex: no time left in this hour", "later": True}
    elif attempts < MAX_ATTEMPTS:
        try:
            stored = {"answer": ask(request)}
        except Unusable as exc:
            stored = {**stored, "problem": f"Codex: {exc}", "attempts": attempts + 1}
        except Unavailable as exc:
            outages = stored.get("outages", 0) + 1
            stored = {**stored, "problem": f"Codex: {exc}", "attempts": attempts, "outages": outages}
        target.write_text(json.dumps(stored), encoding="utf-8")
    print(f"{name}: {stored.get('problem', 'read')}")
    return stored


def read_all(requests: dict[str, dict], answers_dir: Path, start: float | None = None) -> dict[str, dict]:
    """Read several requests at once. Those that Codex failed on before go last, so they hold up nothing else.

    The hour's time counts from `start`, so slow downloads leave less time for reading and the timer kills nothing.
    """

    def failures(name: str) -> tuple[int, str]:
        stored = load(answers_dir / f"{tv.digest(requests[name])}.json")
        return stored.get("outages", 0) + stored.get("attempts", 0), name

    unread: dict[str, list[str]] = {}
    for name, request in requests.items():
        if "kind" in request and "answer" not in load(answers_dir / f"{tv.digest(request)}.json"):
            unread.setdefault(request["plugin"], []).append(name)
    large = sorted((names for names in unread.values() if len(names) > LARGE), key=lambda names: (len(names), names))
    later = {name for names in large[1:] for name in names}
    deadline = (time.monotonic() if start is None else start) + READING_TIME_S
    names = sorted(requests, key=lambda name: ("kind" in requests[name], failures(name)))
    with ThreadPoolExecutor(AT_ONCE) as pool:
        found = pool.map(
            lambda name: read(name, requests[name], answers_dir, float("-inf") if name in later else deadline), names
        )
        return {tv.digest(requests[name]): result for name, result in zip(names, found, strict=True)}


def size(value: object) -> int:
    return len(json.dumps(value).encode())


def pack(results: dict[str, dict]) -> tuple[dict, list[str]]:
    """Put as many answers as fit into one payload. Return it and the digests of the answers in it.

    Those that were sent least often go first, so every answer gets its turn.
    GitHub keeps each verdict, so the parts of one plugin can arrive in different hours.
    What is only read later is not mentioned: a first reading has hundreds of such parts.
    """
    results = {digest: result for digest, result in results.items() if not result.get("later")}
    payload: dict = {"by": f"Codex, {MODEL}", "answers": {}, "problems": {}}
    sent = []

    def turn(item: tuple[str, dict]) -> tuple:
        return item[1].get("sent", 0), "answer" not in item[1], size(item[1]), item[0]

    for digest, result in sorted(results.items(), key=turn):
        kind, value = ("answers", result["answer"]) if "answer" in result else ("problems", result["problem"])
        grown = {**payload, kind: {**payload[kind], digest: value}}
        if size(grown) > MAX_PAYLOAD_BYTES:
            continue
        payload = grown
        sent.append(digest)
    if left := len(results) - len(sent):
        print(f"{left} answers do not fit into this event and go with a later one")
    return payload, sent


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    start = time.monotonic()
    state = Path(sys.argv[1])
    answers_dir = state / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="read-with-codex-") as tmp:
        requests_dir = Path(tmp)
        collect(requests_dir)
        requests = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in requests_dir.glob("*.json")}
    results = read_all(requests, answers_dir, start)
    payload, sent = pack(results)
    (state / "payload.json").write_text(json.dumps(payload), encoding="utf-8")
    for digest in sent:
        stored = {**results[digest], "sent": results[digest].get("sent", 0) + 1}
        (answers_dir / f"{digest}.json").write_text(json.dumps(stored), encoding="utf-8")
    print(f"ok: {len(payload['answers'])} answers, {len(payload['problems'])} problems")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

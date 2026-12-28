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
from pathlib import Path

import text_verdicts as tv

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("catalog", "catalog-live")
MODEL = "gpt-6.2-sol"
EFFORT = "medium"
TIMEOUT_S = 900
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
    """Return the last message of a finished turn in which Codex used no tool."""
    try:
        events = [json.loads(line) for line in stdout.split("\n") if line.startswith("{")]
        items = [event["item"] for event in events if str(event["type"]).startswith("item.")]
        used = sorted({item["type"] for item in items} - HARMLESS_ITEMS)
        if used:
            raise Unusable(f"it tried to use a tool ({', '.join(used)})")
        if not events or events[-1]["type"] != "turn.completed":
            raise Unavailable("it did not finish")
        return json.loads([item["text"] for item in items if item["type"] == "agent_message"][-1])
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


def read(name: str, request: dict, answers_dir: Path) -> dict:
    """Return the stored or new answer to one request, or the problem with it."""
    target = answers_dir / f"{tv.digest(request)}.json"
    stored = load(target)
    if "answer" in stored:
        print(f"{name}: already read")
        return stored
    attempts = int(stored.get("attempts", 0))
    if problem := tv.unreadable(request):
        stored = {**stored, "problem": problem}
    elif attempts < MAX_ATTEMPTS:
        try:
            stored = {"answer": ask(request)}
        except Unusable as exc:
            stored = {**stored, "problem": f"Codex: {exc}", "attempts": attempts + 1}
        except Unavailable as exc:
            stored = {**stored, "problem": f"Codex: {exc}", "attempts": attempts}
        target.write_text(json.dumps(stored), encoding="utf-8")
    print(f"{name}: {stored.get('problem', 'read')}")
    return stored


def size(value: object) -> int:
    return len(json.dumps(value).encode())


def pack(results: dict[str, dict]) -> tuple[dict, list[str]]:
    """Put as many answers as fit into one payload. Return it and the digests of the answers in it.

    Those that were sent least often go first, so every answer gets its turn.
    GitHub keeps each verdict, so the parts of one plugin can arrive in different hours.
    """
    payload: dict = {"by": f"Codex, {MODEL}", "answers": {}, "problems": {}}
    sent = []
    for digest, result in sorted(results.items(), key=lambda item: (item[1].get("sent", 0), size(item[1]), item[0])):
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
    state = Path(sys.argv[1])
    answers_dir = state / "answers"
    answers_dir.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="read-with-codex-") as tmp:
        requests_dir = Path(tmp)
        collect(requests_dir)
        for path in sorted(requests_dir.glob("*.json")):
            request = json.loads(path.read_text(encoding="utf-8"))
            results[tv.digest(request)] = read(path.stem, request, answers_dir)
    payload, sent = pack(results)
    (state / "payload.json").write_text(json.dumps(payload), encoding="utf-8")
    for digest in sent:
        stored = {**results[digest], "sent": results[digest].get("sent", 0) + 1}
        (answers_dir / f"{digest}.json").write_text(json.dumps(stored), encoding="utf-8")
    print(f"ok: {len(payload['answers'])} answers, {len(payload['problems'])} problems")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

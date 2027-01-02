"""Private plan checkpoints for the mod. Run as python3 -IB <scripts directory>."""

import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

import worktree
from worktree import Refusal, git, run


def read(path):
    if path.is_symlink() or not path.is_file():
        raise Refusal(f"missing or unsafe {path.name}")
    return path.read_bytes()


def selected():
    root = Path.cwd()
    pin = os.environ.get("PWF_PLAN_ROOT")
    if pin and (not Path(pin).is_absolute() or Path(pin).resolve() != root):
        raise Refusal("PWF_PLAN_ROOT does not match this worktree")
    plans = root / ".planning"
    if plans.is_symlink() or not plans.is_dir():
        raise Refusal("no safe .planning directory")
    name = os.environ.get("PLAN_ID") or None
    pointer = plans / ".active_plan"
    if name is None:
        matches = list(plans.glob("*/task_plan.md"))
        if len(matches) != 1 or ((plans / "sessions").is_dir() and (root / "task_plan.md").is_file()):
            raise Refusal("select one named plan with PLAN_ID")
        name = matches[0].parent.name
        if os.path.lexists(pointer) and read(pointer).decode().strip() != name:
            raise Refusal("active plan pointer does not match")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*", name):
        raise Refusal("select one named plan with PLAN_ID")
    folder = plans / name
    if folder.is_symlink() or not folder.is_dir():
        raise Refusal("selected plan is missing or linked")
    return folder


def plan_state(folder):
    if os.path.lexists(folder / "plan-clear.hold"):
        raise Refusal("merge or rollout hold in the plan folder")
    task = folder / "task_plan.md"
    content = read(task)
    digest = hashlib.sha256(content).hexdigest()
    if read(folder / ".attestation").decode().strip() != digest:
        raise Refusal("plan attestation mismatch")
    if not content.strip():
        raise Refusal("empty task plan")
    progress = folder / "progress.md"
    note = read(progress) if os.path.lexists(progress) else b""
    updated = max(task.stat().st_mtime_ns, progress.stat().st_mtime_ns if note.strip() else 0)
    return (
        {
            "plan": folder.name,
            "digest": digest,
            "progress": hashlib.sha256(note).hexdigest(),
            "size": len(note),
            "updated": updated // 1_000_000,
        },
        content.decode(),
        note.decode(),
    )


def owner_events(path, session):
    # The engine's session.messages() view is bounded and omits timestamps.
    # Use the persisted main transcript, including rows before compaction.
    if path.name != session + ".jsonl" or path.is_symlink() or not path.is_file():
        raise Refusal("no saved transcript for this session")
    questions = set()
    saw_message = False
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("isSidechain") or row.get("isMeta") or row.get("isCompactSummary"):
                continue
            kind = row.get("type")
            if kind == "attachment":
                # A prompt queued during a tool step can be consumed as an
                # attachment. Ignore injected reminders and background deliveries.
                source = row["attachment"]
                if source.get("type") != "queued_command" or source.get("humanTurn") is not True:
                    continue
                content = source["prompt"]
            elif kind in ("assistant", "user"):
                source = row
                content = row["message"]["content"]
            else:
                continue
            saw_message = True
            blocks = content if isinstance(content, list) else []
            if kind == "assistant":
                questions.update(
                    b["id"]
                    for b in blocks
                    if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion"
                )
                continue
            origin = (source.get("origin") or {}).get("kind", source.get("turnOrigin"))
            record = {}
            if origin in (None, "human", "bridge", "sdk", "composer"):
                texts = (
                    [content]
                    if isinstance(content, str)
                    else [b["text"] for b in blocks if b["type"] == "text"]
                )
                # The CLI stores the person's words separately from the tool
                # error. Never interpret a tool's failure text as an instruction.
                if row.get("feedbackTyped") is True:
                    feedback = row.get("userFeedback")
                    if not isinstance(feedback, str):
                        raise Refusal("cannot verify typed feedback")
                    texts.append(feedback)
                if texts:
                    record["messages"] = texts
            answers = [
                block
                for block in blocks
                if block.get("type") == "tool_result"
                and block["tool_use_id"] in questions
                and not block.get("is_error")
            ]
            if len(answers) == 1:
                record["answer"] = row.get("toolUseResult") or answers[0]["content"]
            elif answers:
                # A row-level result cannot tell the individual replies apart.
                record["answers"] = answers
                if "toolUseResult" in row:
                    record["answer"] = row["toolUseResult"]
            if record:
                timestamp = row["timestamp"]
                fmt = "%Y-%m-%dT%H:%M:%S.%f%z" if "." in timestamp else "%Y-%m-%dT%H:%M:%S%z"
                moment = datetime.strptime(timestamp, fmt)
                if moment.tzinfo is None:
                    raise ValueError("owner timestamp has no time zone")
                yield dict(timestamp=timestamp, timeMs=round(moment.timestamp() * 1000), **record)
    if not saw_message:
        raise Refusal("session transcript has no saved conversation")


def pull_requests(remote, deadline=None):
    url = git("remote", "get-url", remote)
    match = re.fullmatch(
        r"(?:https?://(?:[^/@]+@)?|ssh://git@|git@)github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?", url
    )
    if not match:
        return {"source": "non-GitHub remote", "open": None}
    pages = json.loads(
        run(
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{match[1]}/pulls?state=open&per_page=100",
            deadline=deadline,
        )
    )
    if not isinstance(pages, list) or not pages:
        raise Refusal("missing GitHub pull request inventory")
    return {
        "source": "GitHub",
        "open": [
            {
                "number": pr["number"],
                "title": pr["title"],
                "branch": pr["head"]["ref"],
                "head": pr["head"]["sha"],
            }
            for page in pages
            for pr in page
        ],
    }


def save(folder, name, facts):
    # Never expose the transcript to version control or overwrite another file.
    if not re.fullmatch(r"clear-[a-f0-9]{32}(-result)?\.json", name):
        raise Refusal("invalid checkpoint name")
    try:
        git("check-ignore", "-q", "--", str(folder / name))
    except Refusal:
        raise Refusal("checkpoint path must be ignored by Git")
    # An engine-truncated description can end with an unpaired UTF-16 surrogate.
    data = json.dumps(facts, indent=2).encode() + b"\n"
    parent = os.open(".planning", os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = os.open(folder.name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(fd, "w+b") as file:
                file.write(data)
                file.flush()
                os.fsync(fd)
                file.seek(0)
                if file.read() != data or not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise Refusal("checkpoint verification failed")
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.close(parent)
    return hashlib.sha256(data).hexdigest()


def handle(request):
    folder = selected()
    mode = request["mode"]
    if mode == "result":
        if folder.name != request["plan"]:
            raise Refusal("plan changed before comparison")
        save(folder, request["name"].replace(".json", "-result.json"), request["result"])
        return {}
    state, text, progress = plan_state(folder)
    if mode == "plan":
        return {"plan": folder.name, "text": text}
    if mode in ("apply", "verify"):
        receipt = request["receipt"]

        def recheck():
            # plan_state() also refuses while plan-clear.hold exists.
            if (
                receipt["state"] != plan_state(selected())[0]
                or hashlib.sha256(read(folder / receipt["name"])).hexdigest() != receipt["sha"]
            ):
                raise Refusal("plan or saved facts changed before clear")

        recheck()
        if mode == "apply":
            worktree.apply(receipt["git"], recheck)
        elif worktree.clean() != ("refs/heads/" + receipt["git"]["branch"], receipt["git"]["new"]):
            raise Refusal("worktree moved before clear")
        return {}
    if mode != "prepare":
        raise Refusal("unknown operation")
    deadline = time.monotonic() + 480
    session = request["session"]
    events = list(owner_events(Path(request["transcript"]), session))
    latest = max((event["timeMs"] for event in events), default=0)
    proof = request.get("proof")
    if proof:
        previous = proof["state"]
        content = progress.encode()
        added = content[previous["size"] :].decode().strip().splitlines()
        if (
            previous["plan"] != state["plan"]
            or previous["digest"] != state["digest"]
            or hashlib.sha256(content[: previous["size"]]).hexdigest() != previous["progress"]
            or len(added) < 2
            or added[-1] != proof["marker"]
            or state["updated"] < proof["asked"]
        ):
            raise Refusal("plan update not confirmed")
    git_state = worktree.preview(deadline)
    result = {"state": state, "git": git_state, "stale": latest > state["updated"]}
    if result["stale"]:
        result["marker"] = "plan-clear-" + secrets.token_hex(12)
        return result
    prs = pull_requests(git_state["remote"], deadline)
    result["prs"] = prs["source"]
    if not request["dry"]:
        name = "clear-" + secrets.token_hex(16) + ".json"
        facts = dict(
            session=session,
            owner=events,
            git=git_state,
            pullRequests=prs,
            state=state,
            tokens=request["tokens"],
            **request["inventory"],
        )
        result.update(name=name, sha=save(folder, name, facts))
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(handle(json.load(sys.stdin))))
    except Refusal as exc:
        print(json.dumps({"error": str(exc)}))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Never echo a transcript row, remote URL, private path or subprocess stderr.
        print(json.dumps({"error": "cannot read or save plan, transcript or repository data"}))

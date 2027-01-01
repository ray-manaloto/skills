"""Preview a fast-forward or a linear rebase without changing any local ref."""

import hashlib
import os
import subprocess
import time
from pathlib import Path


class Refusal(Exception):
    """Only fixed, non-sensitive explanations cross the boundary to the UI."""


def run(*args, stdin=None, deadline=None):
    timeout = 30 if deadline is None else deadline - time.monotonic()
    if timeout < 30:
        raise Refusal("not enough time left to check or update the worktree")
    try:
        with subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                **os.environ,
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GH_PROMPT_DISABLED": "1",
            },
        ) as result:
            try:
                # Git's NUL-delimited pathnames can contain literal carriage returns.
                output = result.communicate((stdin or "").encode(), timeout=timeout)[0].decode()
            except subprocess.TimeoutExpired:
                # Let Git's signal handlers release any locks before resorting to SIGKILL.
                result.terminate()
                try:
                    result.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    result.kill()
                if args[:2] in (("git", "merge"), ("git", "reset"), ("git", "update-index")):
                    raise Refusal("Git update interrupted")
                raise
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise Refusal(f"{args[0]} unavailable, timed out or returned unreadable text")
    if result.returncode:
        raise Refusal(f"{args[0]} {args[1]} failed")
    return output.rstrip("\n")


def git(*args, **kwargs):
    return run("git", *args, **kwargs)


def clean():
    if Path(git("rev-parse", "--show-toplevel")).resolve() != Path.cwd():
        raise Refusal("start at the worktree root")
    directory, common = git(
        "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    ).splitlines()
    for marker in (
        "MERGE_HEAD",
        "MERGE_AUTOSTASH",
        "REBASE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "rebase-merge",
        "rebase-apply",
        "sequencer",
        "BISECT_START",
        "FETCH_HEAD.lock",
        "index.lock",
        "HEAD.lock",
    ):
        if os.path.lexists(Path(directory, marker)):
            raise Refusal(f"Git operation in progress ({marker})")
    if git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"):
        raise Refusal("dirty worktree")
    if any(
        item and (item[0].islower() or item[0] == "S") for item in git("ls-files", "-v", "-z").split("\0")
    ):
        raise Refusal("hidden index entries prevent checking for edits")
    branch = git("branch", "--show-current")
    if not branch:
        raise Refusal("detached HEAD")
    ref = "refs/heads/" + branch
    if any(
        os.path.lexists(Path(common, lock)) for lock in (ref + ".lock", "packed-refs.lock", "config.lock")
    ):
        raise Refusal("Git operation in progress (ref lock)")
    if git("rev-parse", "--is-shallow-repository") != "false":
        raise Refusal("shallow history cannot prove branch ownership")
    return ref, git("rev-parse", "--verify", "HEAD")


def check_destinations(ref, remotes):
    # A branch can point straight at a URL that 'git remote' never lists.
    # Inspect only the relevant values, including all configured merge refs.
    branch = "branch." + ref[11:]
    keys = {branch + ".remote", branch + ".pushremote", "remote.pushdefault", branch + ".merge"}
    configured = git("config", "--null", "--list", "--name-only").split("\0")
    for key in keys.intersection(configured):
        values = git("config", "--null", "--get-all", key).split("\0")[:-1]
        if key == branch + ".merge":
            if any(not value.startswith("refs/heads/") for value in values):
                raise Refusal("unchecked branch merge ref")
        elif any(value not in remotes for value in values):
            raise Refusal("unchecked branch remote or push destination")


def remote_refs(remote, deadline):
    if git("remote", "get-url", "--push", "--all", remote) != git("remote", "get-url", remote):
        raise Refusal("separate push destination cannot be checked safely")
    refs = {}
    default = None
    for line in git("ls-remote", "--symref", "--", remote, deadline=deadline).splitlines():
        value, ref = line.split("\t")
        if value.startswith("ref: "):
            if ref == "HEAD" and value.startswith("ref: refs/heads/"):
                default = value[5:]
        elif ref.startswith("refs/"):
            # Include tag, pull request and other published tips. Git advertises
            # a peeled tag after its object. Only the real ref name is fetchable.
            refs[ref.removesuffix("^{}")] = value
    return refs, default


def ensure_objects(remote, refs, deadline):
    # No tracking ref, FETCH_HEAD, tags, pruning or submodule updates, even with
    # custom fetch refspecs. An unknown tip makes the publication check fail.
    check = git("cat-file", "--batch-check=%(objecttype)", stdin="\n".join(refs.values()) + "\n")
    missing = [ref for ref, kind in zip(refs, check.splitlines()) if kind != "commit"]
    if missing:
        git(
            "fetch",
            "--no-write-fetch-head",
            "--no-tags",
            "--no-prune",
            "--no-auto-maintenance",
            "--no-recurse-submodules",
            "--refmap=",
            "--stdin",
            "--",
            remote,
            stdin="\n".join(missing) + "\n",
            deadline=deadline,
        )


def publication(ref, deadline):
    remotes = git("remote").splitlines()
    if not remotes or ("origin" not in remotes and len(remotes) > 1):
        raise Refusal("no unambiguous upstream remote")
    remote = "origin" if "origin" in remotes else remotes[0]
    if any(name.startswith("-") for name in remotes):
        raise Refusal("unsupported remote name")
    check_destinations(ref, remotes)
    known = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/").splitlines()
    targets, base = {}, None
    for name in remotes:
        refs, default = remote_refs(name, deadline)
        if ref in refs or any(line.startswith(f"refs/remotes/{name}/{ref[11:]} ") for line in known):
            raise Refusal("pushed branch")
        targets[name] = refs
        if name == remote:
            base = "refs/heads/main" if "refs/heads/main" in refs else default
    if not base or base not in targets[remote]:
        raise Refusal("upstream has no main or default branch")
    fingerprint = hashlib.sha256(repr((remote, base, targets, known)).encode()).hexdigest()
    return remote, base, targets, known, fingerprint


def check_signing(target, head):
    # Replay replaces commit objects and does not sign their replacements.
    if git("config", "--bool", "--default", "false", "--get", "commit.gpgSign") == "true":
        raise Refusal("rebase requires signing, update this branch manually")
    history = git("rev-list", "--format=raw", f"{target}..{head}")
    if any(line.startswith(("gpgsig ", "gpgsig-sha256 ")) for line in history.splitlines()):
        raise Refusal("rebase would discard a commit signature")


def check_paths(head, new):
    # Tree pathspecs are case sensitive even on a case-insensitive worktree.
    if git("diff", "--name-only", "-z", head, new, "--", ":(icase).gitignore", ":(icase).planning"):
        raise Refusal("update changes the plan folder or its ignore rules")
    # With renames off, each raw record has exactly one NUL-delimited pathname.
    diff = git("diff", "--raw", "--no-renames", "--ignore-submodules=none", "-z", head, new)
    fields = diff.split("\0")
    if fields.pop():
        raise Refusal("incomplete Git path list")
    for index in range(0, len(fields), 2):
        header, path = fields[index : index + 2]
        old_mode, new_mode, _, _, change = header[1:].split()
        if "160000" in (old_mode, new_mode):
            raise Refusal("update changes a submodule, sync manually")
        if change in ("D", "T"):
            raise Refusal("update would remove or replace a tracked path")
        if change == "A" and (
            os.path.lexists(path)
            or any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in Path(path).parents)
        ):
            raise Refusal("update would overwrite an ignored path")


def preview(deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 480
    ref, head = clean()
    remote, base, targets, known, fingerprint = publication(ref, deadline)
    target = targets[remote][base]
    ensure_objects(remote, {base: target}, deadline)
    behind, ahead = map(int, git("rev-list", "--left-right", "--count", f"{target}...{head}").split())
    if ahead:
        try:
            git("merge-base", target, head)
        except Refusal:
            raise Refusal("unrelated histories")
        if git("rev-list", "--merges", "--max-count=1", f"{target}..{head}"):
            raise Refusal("local merge history requires manual sync")
        # Even a single published commit beneath an unpushed tip forbids replay.
        first = git("rev-list", "--reverse", f"{target}..{head}").splitlines()[0]
        tips = {line.split()[1] for line in known}
        for name, refs in targets.items():
            ensure_objects(name, refs, deadline)
            tips.update(refs.values())
        if not git(
            "rev-list", "--max-count=1", "--stdin", stdin=first + "\n" + "".join(f"^{t}\n" for t in tips)
        ):
            raise Refusal("pushed commit in branch history")
    action = "current" if not behind else "rebase" if ahead else "fast-forward"
    new = head if not behind else target
    if action == "rebase":
        check_signing(target, head)
        # Git's in-memory rebase checks *each* commit, including conflicts
        # hidden by a clean merge of the final trees. Never start a sequencer.
        try:
            result = git("replay", "--ref-action=print", f"--onto={target}", f"{target}..{ref}").split()
        except Refusal:
            raise Refusal("rebase conflict or Git lacks replay --ref-action=print")
        if len(result) != 4 or result[:2] != ["update", ref] or result[3] != head:
            raise Refusal("unexpected rebase preview")
        new = result[2]
        if int(git("rev-list", "--count", f"{target}..{new}")) != ahead:
            raise Refusal("rebase would drop commits")
    check_paths(head, new)
    return {
        "branch": ref[11:],
        "head": head,
        "remote": remote,
        "publication": fingerprint,
        "upstream": f"{remote}/{base[11:]}",
        "target": target,
        "action": action,
        "new": new,
        "ahead": ahead,
        "behind": behind,
    }


def apply(state, recheck):
    # The engine allows ten minutes for this call, including all preflight checks.
    # recheck() reads the plan, its saved facts and the hold file again: a
    # rollout can start during the slow remote lookup, so it runs right before
    # each branch move and even when the branch is already current.
    deadline = time.monotonic() + 480
    ref = "refs/heads/" + state["branch"]
    if publication(ref, deadline)[-1] != state["publication"]:
        raise Refusal("remote branches changed since the preview")
    check_paths(state["head"], state["new"])
    if state["action"] == "rebase":
        check_signing(state["target"], state["head"])
    if clean() != (ref, state["head"]):
        raise Refusal("worktree changed during preparation")
    if state["action"] == "fast-forward":
        recheck()
        git(
            "merge",
            "--ff-only",
            "--no-autostash",
            "--no-overwrite-ignore",
            state["target"],
            deadline=deadline,
        )
    elif state["action"] == "rebase":
        # Install the exact conflict-checked replay. --keep refuses local edits,
        # unlike a hard reset. No other branch moves and no stash is needed.
        # Read-only status does not persist a changed stat cache for a clean file.
        git("update-index", "--refresh", deadline=deadline)
        recheck()
        if git("symbolic-ref", "HEAD") != ref or git("rev-parse", "--verify", "HEAD") != state["head"]:
            raise Refusal("worktree changed during index refresh")
        git("reset", "--keep", state["new"], deadline=deadline)
    else:
        recheck()
    if clean() != (ref, state["new"]):
        raise Refusal("could not verify the updated worktree")

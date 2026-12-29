#!/usr/bin/env python3
"""Verify the branch-ownership guard of `scripts/publish_catalog_bump.sh` across 14 scenarios.

Moved from unit tests to an hk/doctor gate per verification-altitude rules because it
asserts behavior of the real publishing script that `.github/workflows/catalog-bump.yml` runs.
All git calls pass `-c core.hooksPath=/dev/null` so global hk hooks never reject fixture pushes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "catalog-bump.yml"
SCRIPT = ROOT / "scripts" / "publish_catalog_bump.sh"


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _assert_under_temp(path: Path) -> None:
    tmp_root = Path(tempfile.gettempdir()).resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(tmp_root):
        raise AssertionError(f"refusing to run git fixture outside temp dir {tmp_root}: {resolved}")


def _git(repo: Path, *args: str) -> str:
    _assert_under_temp(repo)
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        env=_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    _assert_under_temp(path)
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir")).resolve()
    if not git_dir.is_relative_to(path.resolve()):
        raise AssertionError(f"fixture git dir escaped repo {path.resolve()}: {git_dir}")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.invalid")


def _load_script() -> str:
    if "bash scripts/publish_catalog_bump.sh" not in WORKFLOW.read_text(encoding="utf-8"):
        raise ValueError(f"{WORKFLOW} does not run scripts/publish_catalog_bump.sh")
    script = SCRIPT.read_text(encoding="utf-8")
    for token in ("git ls-remote --heads origin", "verify_bot_owned_tip", "createCommitOnBranch"):
        if token not in script:
            raise ValueError(f"{SCRIPT} is missing required token: {token}")
    return script


def _run_case(
    step_script: str,
    name: str,
    existing_remote: bool,
    pr_json: str,
    expect: str,
    clean_manifest: bool,
    auto_merge_val: str,
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        origin = tmp_path / "origin.git"
        work = tmp_path / "work"
        runner_tmp = tmp_path / "runner"
        bin_dir = tmp_path / "bin"
        for d in (origin, work, runner_tmp, bin_dir):
            d.mkdir()
        _git(origin, "init", "--bare", "-b", "main")
        _init_repo(work)
        (work / "catalog").mkdir()
        # "refresh" needs a second pin that moves on main; the others get by with one line.
        second_pin = "# other\nother-1\n" if expect == "refresh" else ""
        (work / "catalog" / "apm.yml").write_text(f"v1\n{second_pin}", encoding="utf-8")
        _git(work, "add", "--", "catalog/apm.yml")
        _git(work, "commit", "-q", "-m", "init")
        _git(work, "remote", "add", "origin", str(origin))
        _git(work, "push", "-q", "origin", "main")

        existing_sha = ""
        compare_payload = json.dumps({"ahead_by": 0, "commits": [], "files": []})
        if existing_remote:
            _git(work, "checkout", "-q", "-b", "catalog/bump")
            if expect in ("recover", "close_ok", "refuse_unsigned", "replace", "refuse_moved", "refresh"):
                (work / "catalog" / "apm.yml").write_text(f"v1.5\n{second_pin}", encoding="utf-8")
                _git(work, "add", "--", "catalog/apm.yml")
                _git(work, "commit", "-q", "-m", "bot bump")
                tip_sha = _git(work, "rev-parse", "HEAD")
                verified = expect != "refuse_unsigned"
                compare_payload = json.dumps(
                    {
                        "ahead_by": 1,
                        "files": [{"filename": "catalog/apm.yml"}],
                        "commits": [
                            {
                                "sha": tip_sha,
                                "parents": [{"sha": "0" * 40}],
                                "author": {"type": "Bot", "login": "sync-app[bot]"},
                                "committer": {"login": "web-flow"},
                                "commit": {
                                    "verification": {
                                        "verified": verified,
                                        "reason": "valid" if verified else "unsigned",
                                    }
                                },
                            }
                        ],
                    }
                )
            elif expect in ("refuse_pr", "refuse_close", "refuse_replace"):
                (work / "catalog" / "apm.yml").write_text("v1.5\n", encoding="utf-8")
                _git(work, "add", "--", "catalog/apm.yml")
                _git(work, "commit", "-q", "-m", "bot bump")
                (work / "catalog" / "apm.yml").write_text("v1.6\n", encoding="utf-8")
                _git(work, "add", "--", "catalog/apm.yml")
                _git(work, "commit", "-q", "-m", "maintainer tweak")
                tip_sha = _git(work, "rev-parse", "HEAD")
                compare_payload = json.dumps(
                    {
                        "ahead_by": 2,
                        "files": [{"filename": "catalog/apm.yml"}],
                        "commits": [
                            {
                                "sha": "1" * 40,
                                "parents": [{"sha": "0" * 40}],
                                "author": {"type": "Bot", "login": "sync-app[bot]"},
                                "committer": {"login": "web-flow"},
                                "commit": {"verification": {"verified": True, "reason": "valid"}},
                            },
                            {
                                "sha": tip_sha,
                                "parents": [{"sha": "1" * 40}],
                                "author": {"type": "User", "login": "maintainer"},
                                "committer": {"login": "web-flow"},
                                "commit": {"verification": {"verified": True, "reason": "valid"}},
                            },
                        ],
                    }
                )
            else:
                (work / "human.txt").write_text("do not overwrite\n", encoding="utf-8")
                _git(work, "add", "--", "human.txt")
                _git(work, "commit", "-q", "-m", "human branch")
            _git(work, "push", "-q", "origin", "catalog/bump")
            existing_sha = _git(origin, "rev-parse", "refs/heads/catalog/bump")
            _git(work, "checkout", "-q", "main")
            _git(work, "branch", "-D", "catalog/bump")
            if expect in ("replace", "refuse_replace", "refuse_moved"):
                (work / "catalog" / "apm.yml").write_text("v1.7\n", encoding="utf-8")
                _git(work, "commit", "-q", "-m", "main moves the same pin", "--", "catalog/apm.yml")
                _git(work, "push", "-q", "origin", "main")
            if expect == "refresh":
                (work / "catalog" / "apm.yml").write_text("v1\n# other\nother-2\n", encoding="utf-8")
                _git(work, "commit", "-q", "-m", "main moves another pin", "--", "catalog/apm.yml")

        # The fixture manifest is not a real catalog, so stand in for its validation.
        (work / "scripts").mkdir()
        (work / "scripts" / "catalog_bump.py").write_text("", encoding="utf-8")
        group_text = "v1\n" if clean_manifest else "v2\n"
        if expect == "refresh":
            group_text += "# other\nother-2\n"
        (runner_tmp / "apm.yml").write_text(group_text, encoding="utf-8")
        (runner_tmp / "title").write_text("fix(catalog): bump pinned plugins\n", encoding="utf-8")
        (runner_tmp / "auto-merge").write_text(f"{auto_merge_val}\n", encoding="utf-8")
        (runner_tmp / "summary.md").write_text("summary\n", encoding="utf-8")
        (runner_tmp / "compare.json").write_text(compare_payload, encoding="utf-8")
        (runner_tmp / "prs.json").write_text(pr_json, encoding="utf-8")

        gh_stub = bin_dir / "gh"
        gh_log = tmp_path / "gh.log"
        gh_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import base64, json, subprocess, sys, tempfile\n"
            "from pathlib import Path\n"
            f"log_path = Path({str(gh_log)!r})\n"
            f"runner_tmp = Path({str(runner_tmp)!r})\n"
            f"origin = Path({str(origin)!r})\n"
            "args = sys.argv[1:]\n"
            "with log_path.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(' '.join(args) + '\\n')\n"
            "if args[:2] == ['pr', 'list']:\n"
            "    sys.stdout.write((runner_tmp / 'prs.json').read_text(encoding='utf-8'))\n"
            "elif args[:2] == ['pr', 'view']:\n"
            "    sys.stdout.write('false\\n' if 'autoMergeRequest' in args else 'OPEN\\n')\n"
            "elif args[:2] == ['api', 'graphql']:\n"
            "    req = json.loads(sys.stdin.read())\n"
            "    inp = req['variables']['input']\n"
            "    branch = inp['branch']['branchName']\n"
            "    expected = inp['expectedHeadOid']\n"
            "    ref_name = f'refs/heads/{branch}'\n"
            "    cur = subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', 'rev-parse', ref_name], cwd=origin, text=True).strip()\n"
            "    if cur != expected:\n"
            "        sys.stderr.write(f'expectedHeadOid mismatch: {cur} != {expected}\\n')\n"
            "        sys.exit(1)\n"
            "    with tempfile.TemporaryDirectory() as td:\n"
            "        clone = Path(td) / 'c'\n"
            "        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '-q', '-b', branch, str(origin), str(clone)], check=True)\n"
            "        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'config', 'user.name', 'sync-app[bot]'], cwd=clone, check=True)\n"
            "        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'config', 'user.email', '42+sync-app[bot]@users.noreply.github.com'], cwd=clone, check=True)\n"
            "        for add in inp['fileChanges']['additions']:\n"
            "            dest = clone / add['path']\n"
            "            dest.parent.mkdir(parents=True, exist_ok=True)\n"
            "            dest.write_bytes(base64.b64decode(add['contents']))\n"
            "            subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'add', '--', add['path']], cwd=clone, check=True)\n"
            "        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', inp['message']['headline']], cwd=clone, check=True)\n"
            "        new_oid = subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', 'rev-parse', 'HEAD'], cwd=clone, text=True).strip()\n"
            "        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'push', '-q', 'origin', ref_name], cwd=clone, check=True)\n"
            "    sys.stdout.write(new_oid + '\\n')\n"
            "elif args[:3] == ['api', '--method', 'POST'] and args[3].endswith('/git/refs'):\n"
            "    kv = {}\n"
            "    i = 4\n"
            "    while i < len(args):\n"
            "        if args[i] == '-f':\n"
            "            k, v = args[i + 1].split('=', 1)\n"
            "            kv[k] = v\n"
            "            i += 2\n"
            "        else:\n"
            "            i += 1\n"
            "    chk = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'show-ref', '--verify', '--quiet', kv['ref']], cwd=origin)\n"
            "    if chk.returncode == 0:\n"
            "        sys.stderr.write('Reference already exists\\n')\n"
            "        sys.exit(1)\n"
            "    subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'update-ref', kv['ref'], kv['sha']], cwd=origin, check=True)\n"
            "elif len(args) >= 2 and args[0] == 'api' and '/compare/' in args[1]:\n"
            "    sys.stdout.write((runner_tmp / 'compare.json').read_text(encoding='utf-8'))\n"
            # Somebody pushes right after the ownership check has read the branch.
            f"    if {expect == 'refuse_moved'}:\n"
            "        ref, git = 'refs/heads/catalog/bump', ['git', '-c', 'user.name=x', '-c', 'user.email=x@example.invalid']\n"
            "        new = subprocess.check_output([*git, 'commit-tree', '-p', ref, '-m', 'late push', ref + '^{tree}'], cwd=origin, text=True)\n"
            "        subprocess.run(['git', 'update-ref', ref, new.strip()], cwd=origin, check=True)\n",
            encoding="utf-8",
        )
        gh_stub.chmod(0o755)
        env = {
            **_git_env(),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "BUMP_BRANCH": "catalog/bump",
            "APP_SLUG": "sync-app",
            "REPO_FULL_NAME": "ray-manaloto/skills",
            "GROUP_DIR": str(runner_tmp),
        }
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", step_script],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        log_text = gh_log.read_text(encoding="utf-8") if gh_log.exists() else ""
        if expect in ("refuse", "refuse_pr", "refuse_close", "refuse_human_pr", "refuse_unsigned", "refuse_replace", "refuse_moved"):
            if proc.returncode == 0:
                raise AssertionError(f"{name}: expected non-zero exit, got 0")
            expected_msg = {
                "refuse": "Refusing to overwrite",
                "refuse_unsigned": "Refusing to overwrite",
                "refuse_pr": "Refusing to touch",
                "refuse_close": "Refusing to close",
                "refuse_replace": "Refusing to touch",
                "refuse_moved": "stale info",
                "refuse_human_pr": "non-bot or unexpected open PR(s) exist",
            }[expect]
            if expected_msg not in proc.stderr:
                raise AssertionError(f"{name}: expected {expected_msg!r} in stderr, got: {proc.stderr!r}")
            if "pr close" in log_text or "pr create" in log_text:
                raise AssertionError(f"{name}: unexpectedly closed or created a pull request")
            late = "^" if expect == "refuse_moved" else ""
            cur_sha = _git(origin, "rev-parse", f"refs/heads/catalog/bump{late}")
            if cur_sha != existing_sha:
                raise AssertionError(f"{name}: remote branch mutated ({existing_sha} -> {cur_sha})")
        elif expect == "refresh":
            if proc.returncode != 0:
                raise AssertionError(f"{name}: expected 0, got {proc.returncode}: {proc.stderr}")
            if "pr edit 7" not in log_text or "--add-label ready-for-agent" not in log_text or "pr create" in log_text:
                raise AssertionError(f"{name}: expected only an edit of PR 7: {log_text!r}")
            # The branch carries its own bump only, and still merges into the newer main.
            branch_text = _git(origin, "show", "refs/heads/catalog/bump:catalog/apm.yml")
            if branch_text != "v2\n# other\nother-1":
                raise AssertionError(f"{name}: unexpected branch content {branch_text!r}")
            _git(work, "fetch", "-q", "origin", "catalog/bump")
            _git(work, "checkout", "-q", "--", "catalog/apm.yml")
            _git(work, "merge", "-q", "--no-edit", "FETCH_HEAD")
            merged = (work / "catalog" / "apm.yml").read_text(encoding="utf-8")
            if merged != "v2\n# other\nother-2\n":
                raise AssertionError(f"{name}: unexpected merge result {merged!r}")
        elif expect == "replace":
            if proc.returncode != 0:
                raise AssertionError(f"{name}: expected 0, got {proc.returncode}: {proc.stderr}")
            has_pr = pr_json != "[]"
            if ("pr close 7 --comment" in log_text) != has_pr or "pr create" not in log_text or "pr edit" in log_text:
                raise AssertionError(f"{name}: expected a new pull request in place of the old one: {log_text!r}")
            if ("Replaces #7" in (runner_tmp / "body.md").read_text(encoding="utf-8")) != has_pr:
                raise AssertionError(f"{name}: the new text must name the old pull request")
            if "--label ready-for-agent" not in log_text:
                raise AssertionError(f"{name}: the new pull request has no label: {log_text!r}")
            # One commit on top of the current main, with nothing of the old branch.
            if _git(origin, "rev-parse", "catalog/bump^") != _git(work, "rev-parse", "main"):
                raise AssertionError(f"{name}: the new branch does not start at main")
            if _git(origin, "show", "refs/heads/catalog/bump:catalog/apm.yml") != "v2":
                raise AssertionError(f"{name}: unexpected content of the new branch")
        elif expect == "close_ok":
            if proc.returncode != 0:
                raise AssertionError(f"{name}: expected 0, got {proc.returncode}: {proc.stderr}")
            if "pr close 7 --comment" not in log_text or "--delete-branch" in log_text:
                raise AssertionError(f"{name}: unexpected gh close call: {log_text!r}")
            ls_out = _git(origin, "ls-remote", "--heads", str(origin), "refs/heads/catalog/bump")
            if ls_out != "":
                raise AssertionError(f"{name}: expected branch deleted, got {ls_out!r}")
        else:
            if proc.returncode != 0:
                raise AssertionError(f"{name}: expected 0, got {proc.returncode}: {proc.stderr}")
            if "pr create" not in log_text:
                raise AssertionError(f"{name}: expected pr create in log: {log_text!r}")
            new_sha = _git(origin, "rev-parse", "refs/heads/catalog/bump")
            if expect == "ok_auto" and f"--match-head-commit {new_sha}" not in log_text:
                raise AssertionError(f"{name}: missing --match-head-commit {new_sha}")
            if ("--label ready-for-agent" in log_text) == (auto_merge_val == "true"):
                raise AssertionError(f"{name}: wrong label for auto-merge={auto_merge_val}: {log_text!r}")
            if expect == "recover" and "Recovering orphaned bot-owned branch" not in proc.stdout:
                raise AssertionError(f"{name}: missing recovery message")
            if new_sha == existing_sha:
                raise AssertionError(f"{name}: expected remote branch to advance")


def main() -> int:
    step_script = _load_script()
    bot_pr = json.dumps(
        [
            {
                "number": 7,
                "isCrossRepository": False,
                "baseRefName": "main",
                "author": {"is_bot": True, "login": "sync-app[bot]"},
            }
        ]
    )
    human_pr = json.dumps(
        [
            {
                "number": 9,
                "isCrossRepository": False,
                "baseRefName": "main",
                "author": {"is_bot": False, "login": "maintainer"},
            }
        ]
    )
    cases = (
        ("fresh_branch", False, "[]", "ok", False, "false"),
        ("fresh_branch_auto_merge", False, "[]", "ok_auto", False, "true"),
        ("unowned_human_branch", True, "[]", "refuse", False, "false"),
        ("unsigned_spoofed_bot_branch_refused", True, "[]", "refuse_unsigned", False, "false"),
        ("human_open_pr_refused", True, human_pr, "refuse_human_pr", False, "false"),
        ("orphan_bot_branch_recovery", True, "[]", "recover", False, "false"),
        ("orphan_branch_that_conflicts_is_replaced", True, "[]", "replace", False, "false"),
        ("open_pr_that_conflicts_is_replaced", True, bot_pr, "replace", False, "false"),
        ("open_pr_that_conflicts_with_maintainer_commit", True, bot_pr, "refuse_replace", False, "false"),
        ("open_pr_that_conflicts_gets_a_late_push", True, bot_pr, "refuse_moved", False, "false"),
        ("refresh_after_main_moved_another_pin", True, bot_pr, "refresh", False, "false"),
        ("open_pr_with_maintainer_commit", True, bot_pr, "refuse_pr", False, "false"),
        ("unchanged_open_pr_with_maintainer_commit", True, bot_pr, "refuse_close", True, "false"),
        ("unchanged_bot_pr_closes_with_lease", True, bot_pr, "close_ok", True, "false"),
    )
    for case in cases:
        try:
            _run_case(step_script, *case)
        except (AssertionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
            print(f"error: catalog-bump.yml workflow check failed ({case[0]}): {exc}", file=sys.stderr)
            return 1
    print(f"ok: catalog-bump.yml workflow ownership checks passed ({len(cases)}/{len(cases)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""List upstream releases that are new, without any saved state.

For each watched repository it reads tags with `git ls-remote` (no token, and
it works where the GitHub API is restricted), keeps stable version tags, and
dates the newest ones with a depth-1 fetch of just that tag. A release is
"new in window" when it was tagged within --window hours before now, so a job
that runs every N hours with --window N (plus a few minutes of overlap) sees
each release once and needs no state file.

The watch list comes from dotfiles-v2's release-review-tools.json (--tools),
which also supplies last_reviewed, keywords and grep_paths, from the plugin's
tracked-repos.md checklist (--list, filtered with --area/--skip-area), and any
--repo. A checklist row watched for `commits` also lists the default-branch
commits made inside the window. --check-list only validates the checklist.

Usage:
    uv run release_watch.py --tools PATH/release-review-tools.json \
        --repo jdx/mise-action --repo risu729/hk-config --window 3.25
    uv run release_watch.py --list ../../../tracked-repos.md \
        --skip-area claude-code --skip-area codex --skip-area agy
    uv run release_watch.py --check-list ../../../tracked-repos.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

STABLE = re.compile(r"^(?P<prefix>[A-Za-z_-]*?)v?(?P<version>[0-9]+(?:\.[0-9]+)+)$")
DATED = 3  # how many of the newest releases per repo to date
MAX_COMMITS = 40

TRACKED_COLUMNS = ["repo", "area", "kind", "watch", "why", "added"]
AREAS = {
    "claude-code",
    "codex",
    "agy",
    "mise",
    "hk",
    "renovate",
    "cpp",
    "python",
    "general",
}
KINDS = {
    "tool",
    "framework",
    "plugin",
    "skill",
    "cli",
    "sdk",
    "action",
    "config",
    "example",
    "docs",
}
WATCH = {"releases", "commits", "both"}
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def vkey(value: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", value))


def git(*args: str, cwd: Path | None = None, timeout: int = 60) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:200])
    return out.stdout


def stable_tags(repo: str, reviewed: str | None = None) -> dict[str, str]:
    """Map version -> tag name for one release line of a public repository.

    Repositories can publish several lines under different prefixes (openai/codex
    has rust-v0.172.0 and unrelated tags). Keep the prefix that carries the last
    reviewed version (a plain `v` or bare line first), else a plain line, else
    the shortest prefix.
    """
    lines: dict[str, dict[str, str]] = {}
    for line in git(
        "ls-remote", "--tags", "--refs", f"https://github.com/{repo}"
    ).splitlines():
        tag = line.split("\t")[1].removeprefix("refs/tags/")
        match = STABLE.match(tag)
        if match:
            version = match.group("version")
            lines.setdefault(tag[: -len(version)], {})[version] = tag
    if not lines:
        return {}
    candidates = (
        [pre for pre, versions in lines.items() if reviewed in versions]
        if reviewed
        else []
    )
    pool = candidates or list(lines)
    plain = [pre for pre in pool if pre in ("", "v")]
    # A plain line wins; otherwise the shortest prefix (rust-v over
    # rust-v-alpha-build), then the line with the most releases.
    pick = (
        plain[0] if plain else min(pool, key=lambda pre: (len(pre), -len(lines[pre])))
    )
    return lines[pick]


def tag_date(repo: str, tag: str) -> str | None:
    with tempfile.TemporaryDirectory() as tmp:
        git("init", "-q", "--bare", tmp)
        git(
            "fetch", "-q", "--depth", "1", "--no-tags",
            f"https://github.com/{repo}", f"refs/tags/{tag}:refs/tags/{tag}",
            cwd=Path(tmp),
        )  # fmt: skip
        dates = git(
            "for-each-ref",
            "--format=%(taggerdate:iso-strict)|%(committerdate:iso-strict)|%(*committerdate:iso-strict)",
            f"refs/tags/{tag}",
            cwd=Path(tmp),
        ).strip()
    return next((d for d in dates.split("|") if d), None)


def load_tracked(path: Path) -> tuple[list[dict], list[str]]:
    """Rows of the tracked-repos.md table, and any problems with them.

    The table is the first Markdown table whose header starts with "Repo"; every
    row must have the six columns in TRACKED_COLUMNS with valid values.
    """
    rows: list[dict] = []
    errors: list[str] = []
    in_table = False
    seen: set[str] = set()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.startswith("|"):
            if in_table:
                break
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not in_table:
            if [c.lower() for c in cells] == TRACKED_COLUMNS:
                in_table = True
            continue
        if set("".join(cells)) <= set("-: "):
            continue
        if len(cells) != len(TRACKED_COLUMNS):
            errors.append(
                f"line {n}: {len(cells)} columns, want {len(TRACKED_COLUMNS)}"
            )
            continue
        row = dict(zip(TRACKED_COLUMNS, cells, strict=True))
        row["repo"] = row["repo"].strip("`")
        checks = [
            (REPO.match(row["repo"]), f"repo {row['repo']!r} is not owner/name"),
            (row["area"] in AREAS, f"area {row['area']!r} not in {sorted(AREAS)}"),
            (row["kind"] in KINDS, f"kind {row['kind']!r} not in {sorted(KINDS)}"),
            (row["watch"] in WATCH, f"watch {row['watch']!r} not in {sorted(WATCH)}"),
            (row["why"] and "http" not in row["why"], "why is empty or has a link"),
            (DATE.match(row["added"]), f"added {row['added']!r} is not YYYY-MM-DD"),
            (row["repo"].lower() not in seen, f"{row['repo']} is listed twice"),
        ]
        bad = [msg for ok, msg in checks if not ok]
        seen.add(row["repo"].lower())
        if bad:
            errors.extend(f"line {n}: {msg}" for msg in bad)
        else:
            rows.append(row)
    if not in_table:
        errors.append("no table with columns " + " | ".join(TRACKED_COLUMNS))
    return rows, errors


def recent_commits(repo: str, since: datetime) -> list[str]:
    """Default-branch commit subjects since `since`, newest first, with dates."""
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    with tempfile.TemporaryDirectory() as tmp:
        git("init", "-q", "--bare", tmp)
        try:
            git(
                "fetch", "-q", "--filter=tree:0", f"--shallow-since={stamp}",
                f"https://github.com/{repo}", "HEAD", cwd=Path(tmp), timeout=180,
            )  # fmt: skip
        except RuntimeError as exc:
            # git's answer when nothing was committed since `stamp`
            if "error processing shallow info" in str(
                exc
            ) or "no commits selected" in str(exc):
                return []
            raise
        out = git(
            "log", "--format=%cI %s", f"--since={stamp}", "FETCH_HEAD", cwd=Path(tmp)
        )
    return [line for line in out.splitlines() if line][:MAX_COMMITS]


def watch_commits(repo: str, now: datetime, window_h: float) -> dict:
    try:
        return {
            "repo": repo,
            "commits": recent_commits(repo, now - timedelta(hours=window_h)),
        }
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return {"repo": repo, "commits_error": str(exc)}


def watch(repo: str, last_reviewed: str | None, now: datetime, window_h: float) -> dict:
    entry: dict = {"repo": repo, "last_reviewed": last_reviewed}
    try:
        tags = stable_tags(repo, last_reviewed)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return entry | {"error": str(exc)}
    if not tags:
        return entry | {"error": "no stable version tags"}
    ordered = sorted(tags, key=vkey, reverse=True)
    entry["latest"] = ordered[0]
    if last_reviewed:
        entry["unreviewed"] = [v for v in ordered if vkey(v) > vkey(last_reviewed)][
            ::-1
        ]
    releases = []
    for version in ordered[:DATED]:
        try:
            when = tag_date(repo, tags[version])
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            when = None
        rel: dict = {"version": version, "tag": tags[version], "tagged_at": when}
        if when:
            age = (now - datetime.fromisoformat(when)).total_seconds() / 3600
            rel["age_hours"] = round(age, 1)
            rel["new_in_window"] = 0 <= age < window_h
        releases.append(rel)
    entry["recent"] = releases
    entry["new_in_window"] = [r["version"] for r in releases if r.get("new_in_window")]
    return entry


def markdown(results: list[dict], window_h: float) -> str:
    busy = [r for r in results if r.get("commits")]
    failed = [r for r in results if r.get("commits_error")]
    results = [r for r in results if "latest" in r or "error" in r]
    fresh = [r for r in results if r.get("new_in_window")]
    lines = [
        f"{len(fresh)} of {len(results)} watched repos released in the last {window_h:g} hours.",
        "",
        "| Repo | Latest | Tagged | New in window | Unreviewed |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        if "error" in r:
            lines.append(f"| {r['repo']} | - | - | - | error: {r['error']} |")
            continue
        top = r["recent"][0]
        tagged = top.get("tagged_at") or "?"
        age = f" ({top['age_hours']}h ago)" if "age_hours" in top else ""
        unreviewed = ", ".join(r.get("unreviewed", [])) or "-"
        lines.append(
            f"| {r['repo']} | {r['latest']} | {tagged}{age} | "
            f"{', '.join(r['new_in_window']) or '-'} | {unreviewed} |"
        )
    for r in busy:
        lines += ["", f"Commits in {r['repo']}:", *(f"- {c}" for c in r["commits"])]
    for r in failed:
        lines += [
            "",
            f"Commits in {r['repo']}: lookup failed ({r['commits_error'][:120]})",
        ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tools", type=Path, help="dotfiles-v2 release-review-tools.json")
    p.add_argument(
        "--repo", action="append", default=[], help="extra OWNER/REPO to watch"
    )
    p.add_argument(
        "--window", type=float, default=3.25, help="hours counted as new (default 3.25)"
    )
    p.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="ID",
        help="tool id from --tools to leave out (harness-watch covers claude-code and codex)",
    )
    p.add_argument("--list", type=Path, help="the plugin's tracked-repos.md checklist")
    p.add_argument(
        "--area", action="append", default=[], help="only checklist rows in this area"
    )
    p.add_argument(
        "--skip-area",
        action="append",
        default=[],
        help="leave out checklist rows in this area",
    )
    p.add_argument(
        "--check-list", type=Path, metavar="FILE", help="validate a checklist and exit"
    )
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    if args.check_list:
        rows, errors = load_tracked(args.check_list)
        for err in errors:
            print(f"{args.check_list}: {err}", file=sys.stderr)
        print(f"{len(rows)} valid rows, {len(errors)} problems")
        return 1 if errors else 0

    watched: dict[str, dict] = {}
    if args.tools:
        for tool in json.loads(args.tools.read_text(encoding="utf-8"))["tools"]:
            if tool.get("id") in args.skip:
                continue
            watched[tool["repo"]] = {
                "id": tool.get("id"),
                "last_reviewed": tool.get("last_reviewed"),
                "keywords": tool.get("keywords", []),
                "grep_paths": tool.get("grep_paths", []),
            }
    commit_repos: list[str] = []
    if args.list:
        rows, errors = load_tracked(args.list)
        if errors:
            p.error(f"{args.list}: " + "; ".join(errors))
        for row in rows:
            if (args.area and row["area"] not in args.area) or row[
                "area"
            ] in args.skip_area:
                continue
            if row["watch"] in ("releases", "both"):
                watched.setdefault(
                    row["repo"], {"last_reviewed": None, "area": row["area"]}
                )
            if row["watch"] in ("commits", "both"):
                commit_repos.append(row["repo"])
    for repo in args.repo:
        watched.setdefault(repo, {"last_reviewed": None})
    if not watched and not commit_repos:
        p.error("give --tools, --list or --repo")

    now = datetime.now(UTC)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda r: watch(r, watched[r].get("last_reviewed"), now, args.window),
                watched,
            )
        )
        commit_results = list(
            pool.map(lambda r: watch_commits(r, now, args.window), commit_repos)
        )
    for r in results:
        extra = watched[r["repo"]]
        for key in ("id", "area", "keywords", "grep_paths"):
            if extra.get(key):
                r[key] = extra[key]
    by_repo = {r["repo"]: r for r in results}
    for c in commit_results:
        if c["repo"] in by_repo:
            by_repo[c["repo"]].update(c)
        else:
            results.append(c)

    if args.json:
        print(
            json.dumps(
                {
                    "checked_at": now.isoformat(),
                    "window_hours": args.window,
                    "repos": results,
                },
                indent=2,
            )
        )
    else:
        print(markdown(results, args.window))
    return 0


if __name__ == "__main__":
    sys.exit(main())

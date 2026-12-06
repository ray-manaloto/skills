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

A row watched for `notes` is different: its licence lets us read the text of
its release entries and nothing else, so it is never cloned, fetched or listed
with git. The watcher reads its releases from the GitHub releases API only
(api.github.com, with GH_TOKEN or GITHUB_TOKEN when one is set), or failing that
its releases Atom feed on github.com, and returns the release-entry text; if
neither can be reached it reports an error and does not fall back to git. A notes row also wins over --tools or --repo for the
same repository.

--list can be given more than once (the plugin's checklist plus another one,
such as a shepherd's list); rows are merged by repo, the first list wins, and a
`notes` row anywhere wins over the others.

Usage:
    uv run release_watch.py --tools PATH/release-review-tools.json \
        --repo jdx/mise-action --repo risu729/hk-config --window 3.25
    uv run release_watch.py --list ../../../tracked-repos.md \
        --skip-area claude-code --skip-area codex --skip-area agy
    uv run release_watch.py --check-list ../../../tracked-repos.md
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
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
WATCH = {"releases", "commits", "both", "notes"}
HARNESS_AREAS = {"claude-code", "codex", "agy"}  # harness-watch's rows
NOTES_CHARS = (
    6000  # cap on each release entry's text, so a long entry can't flood a report
)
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
            (
                row["watch"] != "notes" or row["area"] not in HARNESS_AREAS,
                "a notes row needs a non-harness area (only upstream-radar reads it)",
            ),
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


def api_releases(repo: str, timeout: int = 30) -> list[dict]:
    """Published, non-draft releases from the GitHub releases API, newest first.

    Only the release entries are read: no git, no clone, no repository files.
    """
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases?per_page=20",
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "repo-loops-release-watch",
        },
    )
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    if not isinstance(data, list):
        raise TypeError("unexpected releases API answer")
    return [
        r
        for r in data
        if not r.get("draft") and not r.get("prerelease") and r.get("published_at")
    ]


ATOM = "{http://www.w3.org/2005/Atom}"


def feed_releases(repo: str, timeout: int = 30) -> list[dict]:
    """Release entries from github.com/OWNER/REPO/releases.atom, as api_releases
    shapes them. The feed holds the release entries and nothing else."""
    req = urllib.request.Request(
        f"https://github.com/{repo}/releases.atom",
        headers={"User-Agent": "repo-loops-release-watch"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        root = ET.fromstring(resp.read())
    out = []
    for entry in root.iter(f"{ATOM}entry"):
        link = entry.find(f"{ATOM}link")
        href = link.get("href", "") if link is not None else ""
        tag = href.rsplit("/releases/tag/", 1)[-1] if "/releases/tag/" in href else ""
        when = entry.findtext(f"{ATOM}updated") or ""
        if not tag or not when or not STABLE.match(tag):
            continue  # pre-releases and odd tags have no stable version
        body = html.unescape(
            re.sub(r"<[^>]+>", "", entry.findtext(f"{ATOM}content") or "")
        )
        out.append({"tag_name": tag, "published_at": when, "body": body})
    return out


def release_entries(repo: str) -> list[dict]:
    """The releases API, then the Atom feed. Both carry release entries only."""
    try:
        return api_releases(repo)
    except (
        urllib.error.URLError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
    ) as api_exc:
        try:
            return feed_releases(repo)
        except (urllib.error.URLError, OSError, ValueError, ET.ParseError) as feed_exc:
            raise RuntimeError(f"API: {api_exc}; feed: {feed_exc}") from feed_exc


def watch_notes(
    repo: str,
    last_reviewed: str | None,
    now: datetime,
    window_h: float,
    fetch=None,
) -> dict:
    """Like watch(), for a notes-only row: release entries from the API only."""
    entry: dict = {"repo": repo, "last_reviewed": last_reviewed, "notes_only": True}
    try:
        releases = (fetch or release_entries)(repo)
    except (urllib.error.URLError, OSError, RuntimeError, ValueError, TypeError) as exc:
        return entry | {
            "error": f"release notes unavailable ({str(exc)[:160]}); notes-only repo, no git fallback"
        }
    if not releases:
        return entry | {"error": "no published releases"}
    releases.sort(key=lambda r: r["published_at"], reverse=True)
    entry["latest"] = releases[0]["tag_name"]
    if last_reviewed:
        entry["unreviewed"] = [
            r["tag_name"]
            for r in reversed(releases)
            if vkey(r["tag_name"]) > vkey(last_reviewed)
        ]
    recent = []
    for r in releases[:DATED]:
        when = r["published_at"]
        age = (
            now - datetime.fromisoformat(when.replace("Z", "+00:00"))
        ).total_seconds() / 3600
        rel: dict = {
            "version": r["tag_name"],
            "tag": r["tag_name"],
            "tagged_at": when,
            "age_hours": round(age, 1),
            "new_in_window": 0 <= age < window_h,
        }
        if rel["new_in_window"] or rel["version"] in entry.get("unreviewed", []):
            body = (r.get("body") or "").strip()
            rel["notes"] = body[:NOTES_CHARS] + (
                " [cut]" if len(body) > NOTES_CHARS else ""
            )
        recent.append(rel)
    entry["recent"] = recent
    entry["new_in_window"] = [r["version"] for r in recent if r["new_in_window"]]
    return entry


def merge_lists(paths: list[Path]) -> tuple[list[dict], list[str]]:
    """Rows from one or more checklists, merged by repo.

    The first list that names a repo wins, except that a `notes` row anywhere
    wins, because it is the stricter limit.
    """
    merged: dict[str, dict] = {}
    errors: list[str] = []
    for path in paths:
        rows, errs = load_tracked(path)
        errors.extend(f"{path}: {e}" for e in errs)
        for row in rows:
            key = row["repo"].lower()
            if key not in merged or row["watch"] == "notes":
                merged[key] = row
    return list(merged.values()), errors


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
        name = f"{r['repo']} (notes only)" if r.get("notes_only") else r["repo"]
        lines.append(
            f"| {name} | {r['latest']} | {tagged}{age} | "
            f"{', '.join(r['new_in_window']) or '-'} | {unreviewed} |"
        )
    for r in results:
        for rel in r.get("recent", []):
            if rel.get("notes") and rel.get("new_in_window"):
                lines += [
                    "",
                    f"Release notes, {r['repo']} {rel['version']}:",
                    rel["notes"],
                ]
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
    p.add_argument(
        "--list",
        type=Path,
        action="append",
        default=[],
        help="a tracked-repos.md checklist; repeat to merge several",
    )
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
        "--check-list",
        type=Path,
        action="append",
        metavar="FILE",
        help="validate checklists (repeatable, checked together) and exit",
    )
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    if args.check_list:
        rows, errors = merge_lists(args.check_list)
        for err in errors:
            print(err, file=sys.stderr)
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
    notes_repos: list[str] = []
    notes_area: dict[str, str] = {}
    if args.list:
        rows, errors = merge_lists(args.list)
        if errors:
            p.error("; ".join(errors))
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
            if row["watch"] == "notes":
                notes_repos.append(row["repo"])
                notes_area[row["repo"].lower()] = row["area"]
    for repo in args.repo:
        watched.setdefault(repo, {"last_reviewed": None})
    # A notes-only repo is never read with git, even when --tools or --repo names it.
    notes_keys = {r.lower() for r in notes_repos}
    notes_extra = {key: {"area": area} for key, area in notes_area.items()}
    for repo in [r for r in watched if r.lower() in notes_keys]:
        notes_extra[repo.lower()] |= watched.pop(repo)
    commit_repos = [r for r in commit_repos if r.lower() not in notes_keys]
    if not watched and not commit_repos and not notes_repos:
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
        results += list(
            pool.map(
                lambda r: watch_notes(
                    r,
                    notes_extra.get(r.lower(), {}).get("last_reviewed"),
                    now,
                    args.window,
                ),
                notes_repos,
            )
        )
    for r in results:
        extra = watched.get(r["repo"]) or notes_extra.get(r["repo"].lower(), {})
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

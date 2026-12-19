# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Find version pins that differ across a fleet of repository checkouts.

Read-only. It scans text files in each checkout for the pins listed in KINDS,
groups them by kind and reports which repositories are behind the newest value
in the fleet and, with --latest, behind the newest upstream tag (read with
`git ls-remote`, which needs no token for public repositories).

Usage:
    uv run drift_scan.py DIR [DIR ...] [--latest [--window HOURS]] [--json]
    python3 -I drift_scan.py --root ~/dev/github/ray-manaloto [--latest]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "target",
    "build",
    "dist",
    "fixtures",
    "testdata",
    "test",
    "tests",
    "__pycache__",
    ".planning",
}
# Prose and derived files repeat pins without setting them: docs quote versions
# and lockfiles are regenerated from the manifests that the scan already reads.
SKIP_SUFFIXES = {".md", ".lock", ".txt", ".rst"}
MAX_BYTES = 512 * 1024
VERSION = r"[0-9]+(?:\.[0-9]+)+"


@dataclass(frozen=True)
class Kind:
    name: str
    label: str
    pattern: re.Pattern[str]
    upstream: str | None = None  # owner/repo whose tags are "latest"
    tag_prefix: str = ""  # prefix the pinned value lacks relative to the tag


KINDS = [
    Kind(
        "mise_min_version",
        "mise min_version",
        re.compile(rf'^\s*min_version\s*=\s*"({VERSION})"', re.MULTILINE),
        "jdx/mise",
        "v",
    ),
    Kind(
        "mise_image",
        "ghcr.io/jdx/mise image",
        re.compile(rf"ghcr\.io/jdx/mise:({VERSION})"),
        "jdx/mise",
        "v",
    ),
    Kind(
        "mise_action_mise",
        "mise version in mise-action",
        re.compile(
            rf"jdx/mise-action@[^\n]+(?:\n[ \t]+[A-Za-z_-]+:[^\n]*){{0,8}}?\n[ \t]+version:\s*['\"]?({VERSION})"
        ),
        "jdx/mise",
        "v",
    ),
    Kind(
        "mise_action_ref",
        "jdx/mise-action release",
        re.compile(rf"jdx/mise-action@(?:[0-9a-f]{{40}}[ \t]*#[ \t]*)?v({VERSION})"),
        "jdx/mise-action",
        "v",
    ),
    Kind(
        "hk_version",
        "hk version",
        re.compile(
            rf"hk/releases/download/v({VERSION})/"
            rf'|^\s*"?hk"?\s*=\s*"({VERSION})"'
            rf'|^\s*"?hk"?\s*=\s*\{{[^}}\n]*\bversion\s*=\s*"({VERSION})"',
            re.MULTILINE,
        ),
        "jdx/hk",
        "v",
    ),
    Kind(
        "renovate_config_preset",
        "renovate-config preset tag",
        re.compile(rf"ray-manaloto/renovate-config#v({VERSION})"),
        "ray-manaloto/renovate-config",
        "v",
    ),
    Kind(
        "hk_config_ref",
        "hk-config ref",
        re.compile(r"ray-manaloto/hk-config/(v[0-9.]+|[0-9a-f]{7,40})/"),
        "ray-manaloto/hk-config",
    ),
]


@dataclass
class Pin:
    repo: str
    kind: str
    value: str
    file: str
    line: int


def vkey(value: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", value))


def is_regex_source(line: str) -> bool:
    # Renovate manager definitions contain the pin pattern itself, not a pin.
    return "(?<" in line or "\\." in line or "{{" in line


def text_files(root: Path):
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts[:-1]):
            continue
        if not path.is_file() or path.is_symlink() or path.suffix in SKIP_SUFFIXES:
            continue
        try:
            if path.stat().st_size > MAX_BYTES:
                continue
            yield rel, path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue


def scan_repo(root: Path) -> list[Pin]:
    name = repo_name(root)
    pins: list[Pin] = []
    for rel, text in text_files(root):
        lines = text.splitlines()
        for kind in KINDS:
            for match in kind.pattern.finditer(text):
                value = next(g for g in match.groups() if g)
                line_no = text.count("\n", 0, match.start(match.lastindex or 0)) + 1
                if is_regex_source(lines[line_no - 1] if line_no <= len(lines) else ""):
                    continue
                pins.append(Pin(name, kind.name, value, rel.as_posix(), line_no))
    return pins


def repo_name(root: Path) -> str:
    try:
        url = subprocess.run(
            ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        url = ""
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", url)
    return match.group(1) if match else root.resolve().name


def upstream_tags(repo: str) -> dict[str, str]:
    """Map tag -> commit for a public GitHub repository, via git ls-remote."""
    out = subprocess.run(
        ["git", "ls-remote", "--tags", f"https://github.com/{repo}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"git ls-remote {repo} failed: {out.stderr.strip()[:200]}")
    tags: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in out.stdout.splitlines():
        sha, ref = line.split("\t")
        tag = ref.removeprefix("refs/tags/")
        if tag.endswith("^{}"):
            peeled[tag[:-3]] = sha
        else:
            tags[tag] = sha
    tags.update(peeled)  # annotated tags: use the commit, not the tag object
    return tags


def tag_date(repo: str, tag: str) -> str | None:
    """Date a tag with a depth-1 fetch of just that tag (no API, no token)."""
    with tempfile.TemporaryDirectory() as tmp:
        for args in (
            ["init", "-q", "--bare", tmp],
            ["-C", tmp, "fetch", "-q", "--depth", "1", "--no-tags",
             f"https://github.com/{repo}", f"refs/tags/{tag}:refs/tags/{tag}"],
        ):  # fmt: skip
            if subprocess.run(
                ["git", *args], capture_output=True, check=False, timeout=60
            ).returncode:
                return None
        out = subprocess.run(
            ["git", "-C", tmp, "for-each-ref",
             "--format=%(taggerdate:iso-strict)|%(committerdate:iso-strict)|%(*committerdate:iso-strict)",
             f"refs/tags/{tag}"],
            capture_output=True, text=True, check=False, timeout=30,
        ).stdout.strip()  # fmt: skip
    return next((d for d in out.split("|") if d), None)


def latest_release(tags: dict[str, str]) -> str | None:
    releases = [t for t in tags if re.fullmatch(rf"v?{VERSION}", t)]
    return max(releases, key=vkey) if releases else None


def analyse(
    pins: list[Pin],
    latest: dict[str, dict],
    window: float | None = None,
    stuck_hours: float = 24,
) -> list[dict]:
    report = []
    for kind in KINDS:
        found = [p for p in pins if p.kind == kind.name]
        if not found:
            continue
        values = {p.value for p in found}
        entry: dict = {
            "kind": kind.name,
            "label": kind.label,
            "values": sorted(values, key=vkey),
        }
        up = latest.get(kind.upstream or "")
        if kind.name == "hk_config_ref":
            by_sha = {sha: tag for tag, sha in (up or {}).get("tags", {}).items()}
            entry["resolved"] = {
                v: (
                    v
                    if v.startswith("v")
                    else next((t for s, t in by_sha.items() if s.startswith(v)), None)
                )
                for v in values
            }
        newest_fleet = max(values, key=vkey) if kind.name != "hk_config_ref" else None
        entry["fleet_newest"] = newest_fleet
        if up and up.get("latest"):
            entry["upstream_latest"] = up["latest"].removeprefix(kind.tag_prefix)
            if up.get("tagged_at"):
                entry["upstream_tagged_at"] = up["tagged_at"]
                entry["upstream_age_hours"] = up["age_hours"]
        target = entry.get("upstream_latest") or newest_fleet
        behind = []
        if kind.name == "hk_config_ref":
            latest_tag = (up or {}).get("latest")
            unresolved = []
            for p in found:
                resolved = entry["resolved"].get(p.value)
                if latest_tag and resolved is None and not p.value.startswith("v"):
                    # A commit with no tag of its own may be ahead of or behind
                    # the newest tag; only git history can tell, so say so.
                    unresolved.append(asdict(p) | {"target": latest_tag})
                elif latest_tag and resolved != latest_tag:
                    behind.append(
                        asdict(p) | {"resolved": resolved, "target": latest_tag}
                    )
            entry["untagged"] = unresolved
            entry["drifted"] = len(values) > 1
        else:
            for p in found:
                if target and vkey(p.value) < vkey(target):
                    behind.append(asdict(p) | {"target": target})
            entry["drifted"] = len(values) > 1
        # A repository that pins the same tool at two different values is
        # internally inconsistent even when it matches the fleet elsewhere.
        per_repo: dict[str, set[str]] = {}
        for p in found:
            per_repo.setdefault(p.repo, set()).add(p.value)
        entry["inconsistent_repos"] = sorted(
            r for r, v in per_repo.items() if len(v) > 1
        )
        entry["behind"] = behind
        # With --window, say whether this run should raise the pin: the upstream
        # release is new since the last run, or it just crossed the age at which
        # Renovate should have landed it. Each moment falls in exactly one
        # run's window, so a scheduled job needs no state to avoid repeats.
        age = entry.get("upstream_age_hours")
        if window is not None and behind and age is not None:
            if age < window:
                entry["alert"] = "new"
            elif stuck_hours <= age < stuck_hours + window:
                entry["alert"] = "stuck"
        report.append(entry)
    return report


def markdown(report: list[dict], repos: list[str]) -> str:
    out = [f"Scanned: {', '.join(repos)}", ""]
    out.append("| Pin | Fleet values | Upstream latest | Behind | Alert |")
    out.append("| --- | --- | --- | --- | --- |")
    for e in report:
        behind = sorted({f"{b['repo']} ({b['value']})" for b in e["behind"]})
        age = f" ({e['upstream_age_hours']}h old)" if "upstream_age_hours" in e else ""
        out.append(
            f"| {e['label']} | {', '.join(e['values'])} | {e.get('upstream_latest', '-')}{age} | "
            f"{'; '.join(behind) or 'none'} | {e.get('alert', '-')} |"
        )
    out.append("")
    for e in report:
        if not e["behind"] and not e["inconsistent_repos"] and not e.get("untagged"):
            continue
        out.append(f"### {e['label']}")
        for b in e["behind"]:
            extra = f", resolves to {b['resolved']}" if "resolved" in b else ""
            out.append(
                f"- {b['repo']} `{b['file']}:{b['line']}` = {b['value']}{extra} -> {b['target']}"
            )
        for u in e.get("untagged", []):
            out.append(
                f"- {u['repo']} `{u['file']}:{u['line']}` = untagged commit {u['value'][:12]};"
                f" newest tag is {u['target']}, compare with git log"
            )
        for r in e["inconsistent_repos"]:
            out.append(f"- {r} pins more than one value for this tool")
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dirs", nargs="*", type=Path, help="repository checkouts")
    parser.add_argument(
        "--root",
        type=Path,
        help="scan every git checkout directly under this directory",
    )
    parser.add_argument(
        "--latest",
        action="store_true",
        help="compare with upstream tags via git ls-remote",
    )
    parser.add_argument(
        "--window",
        type=float,
        help="hours since the previous scheduled run; marks pins to raise this run (needs --latest)",
    )
    parser.add_argument(
        "--stuck-hours",
        type=float,
        default=24,
        help="age after which an unlanded upstream release counts as stuck (default 24)",
    )
    parser.add_argument(
        "--json", action="store_true", help="print JSON instead of Markdown"
    )
    args = parser.parse_args(argv)

    dirs = list(args.dirs)
    if args.root:
        dirs += [d for d in sorted(args.root.iterdir()) if (d / ".git").exists()]
    if not dirs:
        parser.error("give repository directories or --root")

    pins: list[Pin] = []
    for d in dirs:
        pins += scan_repo(d)

    latest: dict[str, dict] = {}
    errors: list[str] = []
    if args.latest:
        for upstream in sorted({k.upstream for k in KINDS if k.upstream}):
            try:
                tags = upstream_tags(upstream)
                newest = latest_release(tags)
                latest[upstream] = {"latest": newest, "tags": tags}
                when = tag_date(upstream, newest) if newest else None
                if when:
                    age = (
                        datetime.now(UTC) - datetime.fromisoformat(when)
                    ).total_seconds() / 3600
                    latest[upstream] |= {"tagged_at": when, "age_hours": round(age, 1)}
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                errors.append(str(exc))

    if args.window is not None and not args.latest:
        parser.error("--window needs --latest")
    report = analyse(pins, latest, args.window, args.stuck_hours)
    repos = sorted({repo_name(d) for d in dirs})
    if args.json:
        print(
            json.dumps(
                {
                    "repos": repos,
                    "report": report,
                    "errors": errors,
                    "pins": [asdict(p) for p in pins],
                },
                indent=2,
            )
        )
    else:
        print(markdown(report, repos))
        for e in errors:
            print(f"warning: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

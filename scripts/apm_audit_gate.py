#!/usr/bin/env python3
"""Blocking gate that runs `apm audit --ci --no-policy -f json` and fails on any failing check.

In a consumer repo that already has both `apm.yml` and `apm.lock.yaml` at the root,
runs `apm audit --ci --no-policy -f json` directly in the repository root.

In this catalog repository (where `catalog/apm.yml` has no committed `apm.lock.yaml`),
creates an isolated temporary HOME with harness config env vars stripped, declares the
local `catalog/` path in `<tmp>/.apm/apm.yml`, runs `apm install -g`, and then runs
`apm audit --ci --no-policy -f json` in `<tmp>/.apm`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGETS = ("claude", "codex", "opencode", "antigravity")
STRIP_ENV_VARS = (
    "CLAUDE_CONFIG_DIR",
    "ANTIGRAVITY_GEMINI_DIR",
    "CODEX_HOME",
    "APM_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GIT_CONFIG_SYSTEM",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_WORK_TREE",
)


def _scrub_url_creds(text: str) -> str:
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)


def _sanitized_env(fake_home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV_VARS}
    env["HOME"] = str(fake_home)
    env["APM_HOME"] = str(fake_home / ".apm")
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _parse_and_check_audit(
    stdout: str, returncode: int
) -> tuple[bool, list[str], dict | None]:
    """Parse JSON report from `apm audit --ci -f json` and list every failed check."""
    text = stdout.strip()
    if not text:
        return False, [f"apm audit produced empty stdout (exit {returncode})"], None
    # `apm audit --ci -f json` may emit progress lines before and `[x] ...` summary lines after JSON.
    decoder = json.JSONDecoder()
    payload = None
    last_err: json.JSONDecodeError | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("{"):
            brace = offset + line.index("{")
            try:
                candidate, _ = decoder.raw_decode(text, brace)
            except json.JSONDecodeError as exc:
                last_err = exc
            else:
                if isinstance(candidate, dict):
                    payload = candidate
                    break
        offset += len(line)
    if payload is None:
        if last_err is not None:
            return False, [f"failed to parse apm audit JSON (exit {returncode}): {last_err}"], None
        return (
            False,
            [f"apm audit stdout contained no JSON object (exit {returncode}): {_scrub_url_creds(text[:300])}"],
            None,
        )

    failures: list[str] = []
    checks = payload.get("checks")
    if not isinstance(checks, list) or not checks:
        return False, ["apm audit JSON is missing a non-empty 'checks' list"], payload
    for check in checks:
        if not isinstance(check, dict):
            failures.append(f"malformed check entry: {check!r}")
            continue
        if check.get("passed") is not True:
            name = check.get("name", "<unknown>")
            msg = _scrub_url_creds(str(check.get("message", "failed")))
            failures.append(f"{name}: {msg}")

    if payload.get("passed") is not True and not failures:
        failures.append(f"overall audit reported passed={payload.get('passed')!r} (exit {returncode})")
    if returncode != 0 and not failures:
        failures.append(f"apm audit exited {returncode} without naming a failed check")

    return (not failures), failures, payload


def _strip_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value[0] in {'"', "'"}:
        quote = value[0]
        idx = 1
        while idx < len(value):
            ch = value[idx]
            if quote == '"' and ch == "\\":
                idx += 2
                continue
            if ch == quote:
                if quote == "'" and idx + 1 < len(value) and value[idx + 1] == "'":
                    idx += 2
                    continue
                tail = value[idx + 1 :]
                if not tail.strip() or tail.lstrip().startswith("#"):
                    return value[1:idx]
                break
            idx += 1
    parts = value.split(" #", 1)
    if len(parts) == 2:
        return parts[0].rstrip()
    parts = value.split("\t#", 1)
    return parts[0].rstrip() if len(parts) == 2 else value


def _rewrite_parent_deps_to_local(apm_text: str) -> str:
    """Rewrite `git: parent` mapping blocks under `dependencies.apm` to `path: ../<rel>`.

    Handles both key orders (`git:` first or `path:` first), quoted scalars, inline comments,
    leading `./`, and preserves extra fields (such as `targets:`).
    """
    lines = apm_text.splitlines(keepends=True)
    out: list[str] = []
    in_deps = False
    deps_indent = -1
    deps_child_indent: int | None = None
    in_apm = False
    apm_indent = -1
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped_full = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if not stripped_full or stripped_full.startswith("#"):
            out.append(line)
            i += 1
            continue
        if not in_deps:
            if indent == 0 and stripped_full == "dependencies:":
                in_deps = True
                deps_indent = indent
            out.append(line)
            i += 1
            continue
        if indent <= deps_indent:
            in_deps = False
            in_apm = False
            out.append(line)
            i += 1
            continue
        if not in_apm:
            if deps_child_indent is None:
                deps_child_indent = indent
            if indent == deps_child_indent and stripped_full == "apm:":
                in_apm = True
                apm_indent = indent
            out.append(line)
            i += 1
            continue
        if indent <= apm_indent:
            in_apm = False
            out.append(line)
            i += 1
            continue

        stripped = line.lstrip(" ")
        if not stripped.startswith("- "):
            out.append(line)
            i += 1
            continue
        item_indent = len(line) - len(stripped)
        block_lines = [line]
        j = i + 1
        while j < n:
            nxt = lines[j]
            nxt_stripped = nxt.strip()
            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
            if nxt_stripped and not nxt_stripped.startswith("#") and nxt_indent <= item_indent:
                break
            block_lines.append(nxt)
            j += 1

        kv_git_idx: int | None = None
        kv_path_idx: int | None = None
        git_val: str | None = None
        path_val: str | None = None
        for idx, bline in enumerate(block_lines):
            raw_indent = len(bline) - len(bline.lstrip(" "))
            body = bline.lstrip(" ")
            if idx == 0:
                body = body[2:].lstrip(" ")
            elif raw_indent != item_indent + 2:
                continue
            if not body.strip() or body.lstrip().startswith("#"):
                continue
            if ":" not in body:
                continue
            key, rest = body.split(":", 1)
            key = key.strip()
            if key == "git":
                kv_git_idx = idx
                git_val = _strip_yaml_scalar(rest)
            elif key == "path":
                kv_path_idx = idx
                path_val = _strip_yaml_scalar(rest)

        if git_val == "parent" and path_val is not None and kv_git_idx is not None and kv_path_idx is not None:
            if path_val.startswith("../"):
                local_rel = path_val
            else:
                local_rel = f"../{path_val.removeprefix('./')}"
            new_block: list[str] = []
            first_indent = " " * item_indent
            child_indent = " " * (item_indent + 2)
            emitted_first = False
            for idx, bline in enumerate(block_lines):
                if idx == kv_git_idx:
                    continue
                if idx == kv_path_idx:
                    prefix = f"{first_indent}- " if not emitted_first else child_indent
                    new_block.append(f"{prefix}path: {json.dumps(local_rel)}\n")
                    emitted_first = True
                    continue
                raw_body = bline.lstrip(" ")
                if idx == 0:
                    raw_body = raw_body[2:].lstrip(" ")
                if not raw_body.strip() or raw_body.lstrip().startswith("#"):
                    new_block.append(bline)
                    continue
                if not emitted_first:
                    new_block.append(f"{first_indent}- {raw_body}")
                    emitted_first = True
                else:
                    new_block.append(f"{child_indent}{raw_body}" if idx == 0 else bline)
            out.extend(new_block)
        else:
            out.extend(block_lines)
        i = j
    return "".join(out)


def _snapshot_catalog_repo(root: Path, catalog_dir: Path, dest: Path) -> Path:
    """Copy catalog/skills/plugins to a temp dir and rewrite `git: parent` for local apm audit."""
    dest.mkdir(parents=True, exist_ok=True)
    for rel in ("catalog", "skills", "plugins"):
        src = root / rel
        if src.is_dir():
            shutil.copytree(src, dest / rel, symlinks=True)
    if catalog_dir.resolve() != (root / "catalog").resolve():
        if (dest / "catalog").exists():
            shutil.rmtree(dest / "catalog")
        shutil.copytree(catalog_dir, dest / "catalog", symlinks=True)

    snap_manifest = dest / "catalog" / "apm.yml"
    if snap_manifest.is_symlink() or not snap_manifest.is_file():
        raise ValueError(f"refusing to rewrite non-regular or symlinked catalog manifest: {snap_manifest}")
    snap_manifest.write_text(
        _rewrite_parent_deps_to_local(snap_manifest.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    return dest / "catalog"


def run_gate(root: Path, catalog_dir: Path, targets: list[str]) -> int:
    apm_bin = shutil.which("apm")
    if not apm_bin:
        print("error: 'apm' not found on PATH", file=sys.stderr)
        return 1

    root_manifest = root / "apm.yml"
    root_lock = root / "apm.lock.yaml"
    if root_manifest.is_file() and root_lock.is_file():
        try:
            proc = subprocess.run(
                [apm_bin, "audit", "--ci", "--no-policy", "-f", "json"],
                cwd=root,
                check=False,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except subprocess.TimeoutExpired:
            print("error: apm audit timed out after 180s", file=sys.stderr)
            return 1
        ok, failures, data = _parse_and_check_audit(proc.stdout, proc.returncode)
        if not ok:
            for item in failures:
                print(f"error: apm audit check failed: {item}", file=sys.stderr)
            if proc.stderr.strip():
                print(_scrub_url_creds(proc.stderr.strip()[:2000]), file=sys.stderr)
            return 1
        summary = (data or {}).get("summary", {})
        print(f"ok: apm audit --ci passed ({summary.get('passed', '?')}/{summary.get('total', '?')} checks)")
        return 0

    if not (catalog_dir / "apm.yml").is_file():
        print(f"error: catalog manifest not found: {catalog_dir / 'apm.yml'}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="apm-audit-gate-") as tmp:
        tmp_path = Path(tmp)
        try:
            snap_catalog = _snapshot_catalog_repo(root, catalog_dir, tmp_path / "repo")
        except (OSError, ValueError) as exc:
            print(f"error: failed to prepare isolated catalog snapshot: {exc}", file=sys.stderr)
            return 1
        fake_home = tmp_path / "home"
        apm_home = fake_home / ".apm"
        apm_home.mkdir(parents=True)
        targets_yaml = ", ".join(targets)
        (apm_home / "apm.yml").write_text(
            "name: apm-audit-gate\n"
            "version: 0.1.0\n"
            f"targets: [{targets_yaml}]\n"
            "dependencies:\n"
            "  apm:\n"
            f"    - path: {json.dumps(str(snap_catalog))}\n",
            encoding="utf-8",
        )
        env = _sanitized_env(fake_home)
        try:
            install_proc = subprocess.run(
                [apm_bin, "install", "-g"],
                cwd=apm_home,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            print("error: isolated apm install -g timed out after 300s", file=sys.stderr)
            return 1
        if install_proc.returncode != 0:
            print(f"error: isolated apm install -g failed (exit {install_proc.returncode})", file=sys.stderr)
            detail = (install_proc.stderr or install_proc.stdout).strip()
            if detail:
                print(_scrub_url_creds(detail[:3000]), file=sys.stderr)
            return 1

        try:
            audit_proc = subprocess.run(
                [apm_bin, "audit", "--ci", "--no-policy", "-f", "json"],
                cwd=apm_home,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except subprocess.TimeoutExpired:
            print("error: apm audit timed out after 180s", file=sys.stderr)
            return 1
        ok, failures, data = _parse_and_check_audit(audit_proc.stdout, audit_proc.returncode)
        if not ok:
            for item in failures:
                print(f"error: apm audit check failed: {item}", file=sys.stderr)
            if audit_proc.stderr.strip():
                print(_scrub_url_creds(audit_proc.stderr.strip()[:2000]), file=sys.stderr)
            return 1
        summary = (data or {}).get("summary", {})
        print(f"ok: apm audit --ci passed ({summary.get('passed', '?')}/{summary.get('total', '?')} checks)")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--catalog-dir", type=Path, default=None)
    parser.add_argument("--targets", default=",".join(DEFAULT_TARGETS))
    args = parser.parse_args()
    catalog_dir = args.catalog_dir or (args.root / "catalog")
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    if not targets:
        print("error: --targets must name at least one harness", file=sys.stderr)
        return 1
    return run_gate(args.root, catalog_dir, targets)


if __name__ == "__main__":
    sys.exit(main())

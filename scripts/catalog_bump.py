#!/usr/bin/env python3
"""Bump pinned GitHub plugin commits in catalog/apm.yml with a fail-closed diff guard.

Commands:
  check   Validate catalog/apm.yml against catalog-sources.toml offline.
  update  Resolve each plugin's tracked branch or latest GitHub release tag,
          inspect upstream diffs for security-sensitive changes, optionally
          rewrite catalog/apm.yml, and run apm lock + apm outdated --format json
          strictly as an informational cross-check.

Standard library by default (uses PyYAML when installed and/or `apm` for YAML
validation). Upstream git fetches are anonymous over HTTPS; optional GH_TOKEN
or GITHUB_TOKEN is sent only to api.github.com for release lookups and is never
printed or logged.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fnmatch
import functools
import itertools
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import text_verdicts

ROOT = Path(__file__).resolve().parent.parent
APM_FILE = ROOT / "catalog" / "apm.yml"
CATALOG_SOURCES_FILE = ROOT / "catalog-sources.toml"

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
TAG_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
PIN_COMMENT_RE = re.compile(r"(?<=[0-9a-f]{40})[ \t]+#[^\n]*")
PLUGIN_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

SENSITIVE_DIRS = frozenset({"hooks", "scripts", "bin", "workflows", "monitors"})
SENSITIVE_FILENAMES = frozenset(
    {
        ".mcp.json",
        "mcp_config.json",
        "mcp.json",
        "hooks.json",
        "apm.yml",
        "apm.yaml",
        ".lsp.json",
        "lsp.json",
        "settings.json",
        "gemini-extension.json",
        # Agent client configs that can grant permissions, hooks or MCP servers
        # even when they sit in a docs/ or examples/ data directory.
        "settings.local.json",
        "opencode.json",
        "claude_desktop_config.json",
    }
)
SENSITIVE_MANIFEST_KEYS = frozenset(
    {"hooks", "mcpServers", "lspServers", "userConfig", "workflows"}
)
MANIFEST_PATH_REF_KEYS = frozenset(
    {"hooks", "mcpServers", "lspServers", "bin", "workflows", "monitors", "userConfig"}
)
HOOK_AND_CONFIG_REF_FILENAMES = frozenset(
    {
        "hooks.json",
        ".mcp.json",
        "mcp.json",
        "mcp_config.json",
        ".lsp.json",
        "lsp.json",
        "settings.json",
        "settings.local.json",
        "gemini-extension.json",
        "marketplace.json",
    }
)
# Marketplace manifests, relative to the plugin root, whose `plugins[].source`
# may name the plugin root itself as a declarative package marker.
MARKETPLACE_MANIFEST_PATHS = frozenset(
    {
        ".claude-plugin/marketplace.json",
        ".cursor-plugin/marketplace.json",
        ".agents/plugins/marketplace.json",
    }
)
PACKAGE_ROOT_MARKERS = frozenset({"./", "."})
FRONTMATTER_SCAN_DIRS = frozenset({"agents", "commands", "skills"})
ALLOWED_FRONTMATTER_KEYS = frozenset(
    {"name", "description", "license", "metadata", "compatibility"}
)
# Capability-bearing keys refused anywhere inside an allowed frontmatter value
# (for example `metadata.allowed-tools`), and at the top of an unchanged skill
# header. Compared lowercased without `-`, `_` or whitespace.
NESTED_CAPABILITY_KEYS = frozenset(
    {
        "allowedtools",
        "disallowedtools",
        "tools",
        "hooks",
        "mcp",
        "mcpservers",
        "lsp",
        "lspservers",
        "permissionmode",
        "permissions",
        "permission",
        "shell",
        "install",
        "userconfig",
        "workflows",
        "monitors",
    }
)
ALLOWED_YAML_SCALAR_TYPES = (
    str,
    int,
    float,
    bool,
    type(None),
    datetime.date,
    datetime.datetime,
)
SHELL_INJECTION_RE = re.compile(r"!`|^(?:[ \t>*+-]|\d+\.)*(?:`{3,}|~{3,})!", re.MULTILINE)
ALLOWED_EXTENSIONLESS_TEXT_FILES = frozenset({"license", "notice", "copying"})
ALLOWED_TOPLEVEL_LICENSE_TEXT_FILES = frozenset(
    {"license.txt", "notice.txt", "copying.txt"}
)
ALLOWED_DATA_DIRS = frozenset({"references", "reference", "docs", "doc", "examples"})
BLOCKED_DATA_FILENAMES = SENSITIVE_FILENAMES | frozenset(
    {
        "plugin.json",
        "marketplace.json",
        "package.json",
        "package-lock.json",
        "composer.json",
        "tsconfig.json",
        "deno.json",
        "jsr.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "aube-lock.yaml",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)
# Directories at the repository root that serve only the upstream repository, and
# the plain data files in them. apm copies them to the machine with the rest of a
# whole-repository plugin, but no harness loads them unless a manifest or a
# symlink leads there (see _repository_only_dirs_in_use).
REPOSITORY_ONLY_FILES = {
    ".changeset/": (".md",),
    ".github/traffic/": (".json", ".svg"),
    ".out-of-scope/": (".md",),
}
# Everything but digits, whitespace and ASCII signs.
COUNTER_WORD_RE = re.compile(r"[^0-9\s!-/:-@\[-`{-~]+")
# Nothing here judges what a text tells an agent to do, so changed text waits.
UNREAD_TEXT_REASON = "text that an agent can load changed and nobody has read it"


class ReaderMayLift(str):
    """A reason that the AI reader may lift, because it is shown everything behind it.

    The type decides, never the words: upstream chooses the file names in them.
    Every other reason means that something could not be shown or checked.
    """


class UnreadText(ReaderMayLift):
    """Nothing but changed text. The reader's request needs no note about it."""


class HeaderRemark(ReaderMayLift):
    """What the check of a text's header found. It depends on whether this machine has PyYAML.

    So nothing that a reader's request contains may depend on it: pc and GitHub must build the same requests.
    """


class RootReference(str):
    """A hook or manifest names the root of the repository, so it can use every file in it."""


# What is in such a folder can show an attack in order to detect or explain it.
INERT_FOLDER = r"(?:__tests__|tests?|test[-_]?data|specs?|fixtures?|examples?|samples?|docs?|documentation)"
INERT_FOLDER_RE = re.compile(INERT_FOLDER, re.IGNORECASE)
IN_INERT_FOLDER = rf"(?:(?<![\w.-]){INERT_FOLDER}[/\\]|[/\\]{INERT_FOLDER}(?![\w.-])|[\"'`]{INERT_FOLDER}[\"'`](?!\s*:))"
IN_INERT_FOLDER_RE = re.compile(IN_INERT_FOLDER, re.IGNORECASE)
# A line of a script that starts or loads something from such a folder.
STARTS_FROM_INERT_FOLDER_RE = re.compile(
    r"(?:(?:^|[\s;&|(\"'`=])(?:ba|z|da|k)?sh"
    r"|\b(?:source|exec\w*|eval|python[\d.]*|node|deno|bun|tsx|ruby|perl|php|npx|uvx|uv run|sudo|env|nohup|xargs)"
    r"|\b(?:import\w*|from|require\w*|runpy|run_path|subprocess|popen|system|spawn\w*|fork|dlopen|cdll)"
    r"|(?:^|[;&|({]|\bthen|\bdo)\s*\.)"
    rf"(?![\w-])[^#\n]{{0,120}}?{IN_INERT_FOLDER}"
    rf"|^\s*[\"']?(?:[$.~/][^\s\"']*)?(?<![\w-]){INERT_FOLDER}/[^\s\"']+[\"']?(?:\s*$|\s+[-\"'$&|>])"
    rf"|(?:\b(?:from|import|cd|pushd)|-m)\s+{INERT_FOLDER}(?![\w-])",
    re.IGNORECASE,
)
COMMENT_START_RE = re.compile(r"\s*(?:#(?!!)|//|/\*|\*(?:[\s/]|$)|--\s|<!--)")
# These fields of a header or a manifest only tell something. Nothing is started or loaded from them.
TOLD_NOT_LOADED = frozenset(
    {"name", "description", "when_to_use", "argument-hint", "homepage", "repository", "keywords", "tags", "category"}
)
WEB_ADDRESS_RE = re.compile(r"https?://[^\s;&|\"'`$()<>]+")

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # Git knows this one without having it
PROSE_EXTENSIONS = (".md", ".mdx", ".txt", ".rst")
COMPONENT_DIRS = frozenset({"commands", "agents", "output-styles"})
VERSIONED_MANIFESTS = frozenset({"plugin.json", "marketplace.json", "gemini-extension.json", "package.json"})
VERSION_NUMBER_RE = re.compile(r"v?\d[\w.+-]{0,60}")

REPOSITORY_ONLY_ROOTS = frozenset(d.split("/")[0] for d in REPOSITORY_ONLY_FILES)
REPOSITORY_ONLY_ROOT_RE = re.compile(
    "(?:" + "|".join(re.escape(r) for r in sorted(REPOSITORY_ONLY_ROOTS)) + r")(?![\w.-])"
)
CHANGESET_FRONTMATTER_RE = re.compile(
    r"""\A---\n(?:(["'])[^"'\s]+\1: (?:patch|minor|major)\n)+---\n"""
)
ALLOWED_DIFF_STATES = frozenset(
    {
        ("A", "000000", "100644"),
        ("M", "100644", "100644"),
        ("D", "100644", "000000"),
    }
)
SPECIAL_GIT_MODES = frozenset({"120000", "160000"})
SKILL_HEADER_RE = re.compile(rb"\A---[ \t]*\r?\n.*?^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z_][\w-]*):(?:\s*(.*))?$")
FORBIDDEN_FRONTMATTER_KEY_RE = re.compile(
    r"^[ \t]*(hooks|mcpservers|mcp_servers|mcp-servers|permissionmode)[ \t]*:",
    re.IGNORECASE,
)
PLUGIN_ROOT_VAR_RE = re.compile(
    r"\$(?:\{(?:CLAUDE_PLUGIN_ROOT|PLUGIN_ROOT|CLAUDE_SKILL_DIR|CLAUDE_PROJECT_DIR)\}"
    r"|(?:CLAUDE_PLUGIN_ROOT|PLUGIN_ROOT|CLAUDE_SKILL_DIR|CLAUDE_PROJECT_DIR)(?![A-Za-z0-9_]))/?"
)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$")
SHELL_PUNCT_STRIP = "<>;&|(),'\"`"


class CatalogError(Exception):
    """Raised when catalog validation or upstream resolution fails closed."""


@dataclass(frozen=True)
class PluginSource:
    name: str
    repo: str
    path: str
    track: str
    branch: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.repo, self.path)


@dataclass(frozen=True)
class ApmEntry:
    kind: str  # "shorthand" or "git"
    repo: str
    path: str
    ref: str
    ref_line_idx: int


@dataclass(frozen=True)
class DiffEntry:
    old_mode: str
    new_mode: str
    status: str
    path: str


@dataclass(frozen=True)
class BumpOutcome:
    source: PluginSource
    old_sha: str
    new_sha: str
    resolved_ref: str
    status: str  # "unchanged", "bumped", "ahead-of-tag", "ahead-of-branch", "broken-subpath"
    blocked_reasons: tuple[str, ...] = ()
    error: str | None = None
    reading: text_verdicts.Reading | None = None


def git(
    *args: str,
    cwd: Path | None = None,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LITERAL_PATHSPECS": "1",
    }
    return subprocess.run(
        ["git", "-c", "credential.helper=", *args],
        cwd=cwd,
        env=env,
        check=check,
        capture_output=True,
        text=text,
    )


def normalize_subpath(raw: str | None) -> str:
    if raw is None or raw == "":
        return ""
    value = raw.strip().strip("'\"")
    if value.startswith("/") or "\\" in value:
        raise CatalogError(f"invalid plugin subpath {raw!r}")
    parts = [p for p in value.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        raise CatalogError(f"invalid plugin subpath {raw!r}")
    return "/".join(parts)


def load_catalog_sources(path: Path = CATALOG_SOURCES_FILE) -> list[PluginSource]:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CatalogError(f"failed to load {path}: {exc}") from None
    raw_plugins = data.get("plugin")
    if not isinstance(raw_plugins, list) or not raw_plugins:
        raise CatalogError(f"{path} must contain at least one [[plugin]] entry")

    sources: list[PluginSource] = []
    seen_names: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    for entry in raw_plugins:
        if not isinstance(entry, dict):
            raise CatalogError("each [[plugin]] entry must be a table")
        name = entry.get("name")
        repo = entry.get("repo")
        track = entry.get("track")
        branch = entry.get("branch")
        subpath = normalize_subpath(entry.get("path"))

        if not isinstance(name, str) or not PLUGIN_NAME_RE.match(name):
            raise CatalogError(f"invalid plugin name {name!r}")
        if not isinstance(repo, str) or not REPO_RE.match(repo):
            raise CatalogError(f"plugin {name!r}: invalid repo {repo!r}")
        if track not in {"tag", "branch"}:
            raise CatalogError(f"plugin {name!r}: track must be 'tag' or 'branch', got {track!r}")
        if track == "branch":
            if not isinstance(branch, str) or not branch.strip():
                raise CatalogError(f"plugin {name!r}: track='branch' requires a non-empty branch")
            branch = branch.strip()
        elif branch is not None:
            raise CatalogError(f"plugin {name!r}: track='tag' must not set branch")

        source = PluginSource(name=name, repo=repo, path=subpath, track=track, branch=branch)
        if source.name in seen_names:
            raise CatalogError(f"duplicate plugin name {source.name!r}")
        if source.key in seen_keys:
            raise CatalogError(f"duplicate plugin repo/path {source.key!r}")
        seen_names.add(source.name)
        seen_keys.add(source.key)
        sources.append(source)
    return sources


def _strip_yaml_scalar(value: str) -> str:
    value = value.strip()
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
    # Drop inline YAML comment only when preceded by whitespace.
    match = re.search(r"\s+#", value)
    if match:
        value = value[: match.start()].rstrip()
    return value


def _parse_shorthand_entry(value: str, line_idx: int) -> ApmEntry | None:
    if value.startswith(("./", "../")):
        return None
    if "#" not in value:
        raise CatalogError(f"apm.yml line {line_idx + 1}: shorthand entry missing #sha: {value!r}")
    target, ref = value.rsplit("#", 1)
    if not SHA40_RE.match(ref):
        raise CatalogError(
            f"apm.yml line {line_idx + 1}: pin must be a full 40-hex commit SHA, got {ref!r}"
        )
    parts = target.split("/")
    if len(parts) < 2:
        raise CatalogError(f"apm.yml line {line_idx + 1}: invalid shorthand repo {target!r}")
    repo = f"{parts[0]}/{parts[1]}"
    if not REPO_RE.match(repo):
        raise CatalogError(f"apm.yml line {line_idx + 1}: invalid repo {repo!r}")
    subpath = normalize_subpath("/".join(parts[2:]))
    return ApmEntry(kind="shorthand", repo=repo, path=subpath, ref=ref, ref_line_idx=line_idx)


def _finalize_git_block(block: dict[str, tuple[str, int]], start_line: int) -> ApmEntry | None:
    if "git" not in block:
        if "path" in block:
            raw_path = block["path"][0]
            if raw_path.startswith(("./", "../")):
                return None
        raise CatalogError(f"apm.yml line {start_line + 1}: mapping entry has no 'git:' URL")
    git_url = block["git"][0]
    if git_url == "parent":
        return None
    match = GITHUB_URL_RE.match(git_url)
    if not match:
        raise CatalogError(f"apm.yml line {start_line + 1}: unsupported git URL {git_url!r}")
    repo = match.group(1)
    subpath = normalize_subpath(block["path"][0]) if "path" in block else ""
    if "ref" not in block:
        raise CatalogError(f"apm.yml line {start_line + 1}: git entry for {repo} missing 'ref:'")
    ref, ref_line_idx = block["ref"]
    if not SHA40_RE.match(ref):
        raise CatalogError(
            f"apm.yml line {ref_line_idx + 1}: pin must be a full 40-hex commit SHA, got {ref!r}"
        )
    return ApmEntry(kind="git", repo=repo, path=subpath, ref=ref, ref_line_idx=ref_line_idx)


def parse_apm_yml(text: str) -> list[ApmEntry]:
    """Extract remote GitHub entries from dependencies.apm in apm.yml."""
    lines = text.splitlines()
    in_deps = False
    deps_indent = -1
    deps_child_indent: int | None = None
    in_apm = False
    apm_indent = -1
    item_indent: int | None = None

    entries: list[ApmEntry] = []
    current_block: dict[str, tuple[str, int]] | None = None
    current_block_start = -1

    def flush_block() -> None:
        nonlocal current_block, current_block_start
        if current_block is not None:
            parsed = _finalize_git_block(current_block, current_block_start)
            if parsed is not None:
                entries.append(parsed)
            current_block = None
            current_block_start = -1

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if "\t" in line[:indent]:
            raise CatalogError(f"apm.yml line {idx + 1}: tab indentation is not supported")

        if not in_deps:
            if indent == 0 and stripped == "dependencies:":
                in_deps = True
                deps_indent = indent
            continue

        if indent <= deps_indent:
            flush_block()
            break

        if not in_apm:
            if deps_child_indent is None:
                deps_child_indent = indent
            if indent == deps_child_indent and stripped == "apm:":
                in_apm = True
                apm_indent = indent
            continue

        if indent <= apm_indent:
            flush_block()
            in_apm = False
            continue

        if item_indent is None and stripped.startswith("- "):
            item_indent = indent

        if item_indent is not None and indent == item_indent and stripped.startswith("- "):
            flush_block()
            rest = stripped[2:].strip()
            kv_match = re.match(r"^([A-Za-z_][\w-]*):(.*)$", rest)
            if kv_match:
                key = kv_match.group(1)
                val = _strip_yaml_scalar(kv_match.group(2))
                current_block = {key: (val, idx)}
                current_block_start = idx
            else:
                val = _strip_yaml_scalar(rest)
                parsed = _parse_shorthand_entry(val, idx)
                if parsed is not None:
                    entries.append(parsed)
            continue

        if current_block is not None and item_indent is not None and indent > item_indent:
            kv_match = re.match(r"^([A-Za-z_][\w-]*):(.*)$", stripped)
            if not kv_match:
                raise CatalogError(f"apm.yml line {idx + 1}: unsupported mapping line {stripped!r}")
            key = kv_match.group(1)
            val = _strip_yaml_scalar(kv_match.group(2))
            if key in current_block:
                raise CatalogError(f"apm.yml line {idx + 1}: duplicate key {key!r}")
            current_block[key] = (val, idx)
            continue

        raise CatalogError(f"apm.yml line {idx + 1}: unexpected line in dependencies.apm: {line!r}")

    flush_block()
    if not in_deps:
        raise CatalogError("apm.yml is missing top-level 'dependencies:' section")
    if not entries:
        raise CatalogError("apm.yml contains no remote dependencies.apm entries")
    return entries


def parse_local_catalog_skills(text: str) -> list[str]:
    """Return sorted unique skill names referenced as local `skills/<name>` entries in dependencies.apm."""
    lines = text.splitlines()
    in_deps = False
    deps_indent = -1
    deps_child_indent: int | None = None
    in_apm = False
    apm_indent = -1
    item_indent: int | None = None
    skills: set[str] = set()

    current_block: dict[str, str] | None = None

    def _record_local_path(raw_path: str, is_parent_git: bool) -> None:
        cleaned = raw_path.strip().strip("'\"")
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        elif not is_parent_git and cleaned.startswith("../"):
            cleaned = cleaned[3:]
        elif not is_parent_git:
            return
        if cleaned.startswith("/") or "\\" in cleaned:
            return
        parts = [p for p in cleaned.split("/") if p]
        if any(p in {".", ".."} for p in parts):
            return
        if len(parts) == 2 and parts[0] == "skills":
            skills.add(parts[1])

    def flush_block() -> None:
        nonlocal current_block
        if current_block is None:
            return
        git_val = current_block.get("git")
        path_val = current_block.get("path")
        if path_val is not None:
            if git_val == "parent":
                _record_local_path(path_val, is_parent_git=True)
            elif git_val is None and path_val.startswith(("./", "../")):
                _record_local_path(path_val, is_parent_git=False)
        current_block = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if "\t" in line[:indent]:
            raise CatalogError(f"apm.yml line {idx + 1}: tab indentation is not supported")

        if not in_deps:
            if indent == 0 and stripped == "dependencies:":
                in_deps = True
                deps_indent = indent
            continue

        if indent <= deps_indent:
            flush_block()
            break

        if not in_apm:
            if deps_child_indent is None:
                deps_child_indent = indent
            if indent == deps_child_indent and stripped == "apm:":
                in_apm = True
                apm_indent = indent
            continue

        if indent <= apm_indent:
            flush_block()
            in_apm = False
            continue

        if item_indent is None and stripped.startswith("- "):
            item_indent = indent

        if item_indent is not None and indent == item_indent and stripped.startswith("- "):
            flush_block()
            rest = stripped[2:].strip()
            kv_match = re.match(r"^([A-Za-z_][\w-]*):(.*)$", rest)
            if kv_match:
                key = kv_match.group(1)
                val = _strip_yaml_scalar(kv_match.group(2))
                current_block = {key: val}
            else:
                val = _strip_yaml_scalar(rest)
                if val.startswith(("./", "../")):
                    _record_local_path(val, is_parent_git=False)
            continue

        if current_block is not None and item_indent is not None and indent > item_indent:
            kv_match = re.match(r"^([A-Za-z_][\w-]*):(.*)$", stripped)
            if kv_match:
                key = kv_match.group(1)
                val = _strip_yaml_scalar(kv_match.group(2))
                current_block[key] = val
            continue

    flush_block()
    return sorted(skills)


def match_catalog_entries(
    sources: list[PluginSource],
    entries: list[ApmEntry],
) -> list[tuple[PluginSource, ApmEntry]]:
    """Require an exact 1-to-1 match between catalog-sources.toml and apm.yml."""
    entry_map: dict[tuple[str, str], ApmEntry] = {}
    for entry in entries:
        key = (entry.repo, entry.path)
        if key in entry_map:
            raise CatalogError(f"apm.yml contains duplicate entry for {key!r}")
        entry_map[key] = entry

    source_keys = {s.key for s in sources}
    entry_keys = set(entry_map)
    missing = sorted(source_keys - entry_keys)
    extra = sorted(entry_keys - source_keys)
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing in apm.yml: {missing}")
        if extra:
            details.append(f"untracked in catalog-sources.toml: {extra}")
        raise CatalogError("catalog mismatch: " + "; ".join(details))
    return [(source, entry_map[source.key]) for source in sources]


def check_pins_can_merge_separately(entries: list[ApmEntry]) -> None:
    """Require a line between two pins, so that pull requests for them do not conflict."""
    lines = sorted(e.ref_line_idx for e in entries)
    for previous, current in itertools.pairwise(lines):
        if current == previous + 1:
            raise CatalogError(
                f"apm.yml lines {previous + 1} and {current + 1}: pins on adjacent lines conflict "
                "when separate pull requests change them; put a '# name' comment between them"
            )


def rewrite_apm_yml_refs(
    text: str,
    updates: dict[int, tuple[str, str]],
    labels: dict[int, str] | None = None,
) -> str:
    """Replace the 40-hex commit SHA on each targeted line, and the tag in a comment after it."""
    if not updates:
        return text
    lines = text.splitlines(keepends=True)
    for line_idx, (old_sha, new_sha) in updates.items():
        if not SHA40_RE.match(old_sha) or not SHA40_RE.match(new_sha):
            raise CatalogError(f"refusing to write non-40-hex SHA: {old_sha!r} -> {new_sha!r}")
        line = lines[line_idx]
        count = line.count(old_sha)
        if count != 1:
            raise CatalogError(
                f"apm.yml line {line_idx + 1}: expected exactly 1 occurrence of {old_sha}, found {count}"
            )
        line = line.replace(old_sha, new_sha, 1)
        label = (labels or {}).get(line_idx, "")
        comment = f" # {label}" if TAG_LABEL_RE.match(label) else ""
        lines[line_idx] = PIN_COMMENT_RE.sub(comment, line)
    return "".join(lines)


def classify_commit_title(old_names: set[str], new_names: set[str], bumped_count: int) -> str:
    """Return a conventional commit title matching semantic-release rules."""
    removed = sorted(old_names - new_names)
    if removed:
        return f"feat(catalog)!: remove {', '.join(removed)}"
    added = sorted(new_names - old_names)
    if added:
        return f"feat(catalog): add {', '.join(added)}"
    if bumped_count > 0:
        return "fix(catalog): bump pinned plugins"
    return ""


def _github_latest_release_tag(repo: str) -> str:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ray-manaloto-skills-catalog-bump",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise CatalogError(
            f"{repo}: GitHub Releases API returned HTTP {exc.code} for releases/latest"
        ) from None
    except urllib.error.URLError as exc:
        raise CatalogError(f"{repo}: GitHub Releases API request failed: {exc.reason}") from None
    tag_name = payload.get("tag_name") if isinstance(payload, dict) else None
    if not isinstance(tag_name, str) or not tag_name.strip():
        raise CatalogError(f"{repo}: releases/latest response missing tag_name")
    return tag_name.strip()


def resolve_plugin_ref(source: PluginSource) -> tuple[str, str]:
    """Resolve a plugin's tracked branch or latest release tag to (sha40, ref_label)."""
    remote = f"https://github.com/{source.repo}.git"
    if source.track == "branch":
        assert source.branch is not None
        ref_spec = f"refs/heads/{source.branch}"
        out = git("ls-remote", remote, ref_spec).stdout.strip()
        lines = [line.split("\t") for line in out.splitlines() if line.strip()]
        if (
            len(lines) != 1
            or len(lines[0]) != 2
            or lines[0][1] != ref_spec
            or not SHA40_RE.match(lines[0][0])
        ):
            raise CatalogError(f"{source.name}: failed to resolve branch {ref_spec!r}")
        return lines[0][0], source.branch

    tag = _github_latest_release_tag(source.repo)
    tag_ref = f"refs/tags/{tag}"
    out = git("ls-remote", remote, tag_ref, f"{tag_ref}^{{}}").stdout.strip()
    pairs = [line.split("\t") for line in out.splitlines() if line.strip()]
    if not pairs:
        raise CatalogError(f"{source.name}: tag {tag!r} not found in {remote}")
    peeled = [sha for sha, ref in pairs if ref == f"{tag_ref}^{{}}"]
    direct = [sha for sha, ref in pairs if ref == tag_ref]
    sha = peeled[0] if peeled else (direct[0] if direct else "")
    if not SHA40_RE.match(sha):
        raise CatalogError(f"{source.name}: tag {tag!r} resolved to invalid SHA {sha!r}")
    return sha, tag


def _ensure_repo_commits(cache: dict[str, Path], work_dir: Path, repo: str, shas: set[str]) -> Path:
    repo_dir = cache.get(repo)
    if repo_dir is None:
        safe_name = repo.replace("/", "__")
        repo_dir = work_dir / safe_name
        repo_dir.mkdir(parents=True, exist_ok=True)
        git("init", "-q", str(repo_dir))
        git("remote", "add", "origin", f"https://github.com/{repo}.git", cwd=repo_dir)
        cache[repo] = repo_dir
    git("fetch", "-q", "--filter=blob:none", "origin", *sorted(shas), cwd=repo_dir)
    return repo_dir


def installed_folder_unchanged(repo_dir: Path, old_sha: str, new_sha: str, subpath: str) -> bool:
    """Return True if a plugin below the repository root has the same files at both commits.

    A folder with a symlink never counts as unchanged, because the target may have moved.
    """
    if not subpath:
        return False
    old, new = (
        git("ls-tree", "-r", "-z", sha, "--", subpath, cwd=repo_dir, text=False).stdout
        for sha in (old_sha, new_sha)
    )
    return bool(new) and old == new and all(m != "120000" for m, _type, _path in _parse_ls_tree_z(new))


def is_ancestor_commit(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    """Return True iff ancestor is reachable from descendant in repo_dir."""
    result = git("merge-base", "--is-ancestor", ancestor, descendant, cwd=repo_dir, check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise CatalogError(f"git merge-base failed (rc={result.returncode}): {result.stderr.strip()}")


def parse_diff_raw_z(data: bytes) -> list[DiffEntry]:
    """Parse output of `git diff --raw --no-renames -z`."""
    if not data:
        return []
    tokens = data.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        raise CatalogError("malformed git diff --raw -z output (odd token count)")
    entries: list[DiffEntry] = []
    for i in range(0, len(tokens), 2):
        meta = tokens[i].decode("utf-8", errors="replace")
        raw_path = tokens[i + 1]
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            raise CatalogError(f"non-UTF-8 path in diff: {raw_path!r}") from None
        if not meta.startswith(":"):
            raise CatalogError(f"malformed git diff metadata: {meta!r}")
        parts = meta[1:].split(" ")
        if len(parts) != 5:
            raise CatalogError(f"malformed git diff metadata fields: {meta!r}")
        old_mode, new_mode, _old_oid, _new_oid, status = parts
        entries.append(DiffEntry(old_mode=old_mode, new_mode=new_mode, status=status, path=path))
    return entries


def _read_git_blob(repo_dir: Path, commit: str, path: str) -> bytes:
    proc = git("show", f"{commit}:{path}", cwd=repo_dir, text=False)
    return proc.stdout


def _load_json_no_dupes(raw: bytes, path: str) -> object:
    def reject_dupes(pairs: list[tuple[str, object]]) -> dict:
        obj: dict = {}
        for key, value in pairs:
            if key in obj:
                raise CatalogError(f"{path}: duplicate JSON key {key!r}")
            obj[key] = value
        return obj

    return json.loads(raw.decode("utf-8"), object_pairs_hook=reject_dupes)


def _load_json_object_no_dupes(raw: bytes, path: str) -> dict:
    parsed = _load_json_no_dupes(raw, path)
    if not isinstance(parsed, dict):
        raise CatalogError(f"{path}: manifest root is not a JSON object")
    return parsed


def _check_manifest_change(
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    entry: DiffEntry,
) -> list[str]:
    def load_manifest(commit: str) -> dict:
        raw = _read_git_blob(repo_dir, commit, entry.path)
        return _load_json_object_no_dupes(raw, entry.path)

    try:
        old_obj = {} if entry.status == "A" else load_manifest(old_sha)
        new_obj = {} if entry.status == "D" else load_manifest(new_sha)
    except (CatalogError, subprocess.CalledProcessError, UnicodeDecodeError, ValueError) as exc:
        return [f"unreadable or invalid manifest {entry.path}: {exc}"]

    reasons: list[str] = []
    for key in sorted(SENSITIVE_MANIFEST_KEYS):
        if (key in old_obj) != (key in new_obj) or old_obj.get(key) != new_obj.get(key):
            reasons.append(f"manifest sensitive field {key!r} changed in {entry.path}")
    return reasons


def _load_yaml_no_dupes(text: str, path: str) -> object | None:
    """Parse YAML via PyYAML rejecting duplicates, anchors, aliases, explicit tags, and merges.

    Returns None when PyYAML is not installed.
    """
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return None

    class NoDupesSafeLoader(yaml.SafeLoader):
        def compose_node(self, parent: object, index: object) -> object:
            if self.check_event(yaml.AliasEvent):
                raise CatalogError(f"{path}: unsupported YAML alias")
            event = self.peek_event()
            anchor = getattr(event, "anchor", None)
            if anchor:
                raise CatalogError(f"{path}: unsupported YAML anchor {anchor!r}")
            tag = getattr(event, "tag", None)
            if tag is not None:
                raise CatalogError(f"{path}: unsupported YAML tag {tag!r}")
            return super().compose_node(parent, index)

    def construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
        mapping: dict = {}
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise CatalogError(f"{path}: unsupported YAML merge key '<<'")
            key = loader.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError as exc:
                raise CatalogError(f"{path}: unhashable YAML key: {exc}") from None
            if key == "<<":
                raise CatalogError(f"{path}: unsupported YAML merge key '<<'")
            if key in mapping:
                raise CatalogError(f"{path}: duplicate YAML key {key!r}")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    NoDupesSafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        construct_mapping,
    )
    try:
        return yaml.load(text, Loader=NoDupesSafeLoader)
    except yaml.YAMLError as exc:
        raise CatalogError(f"{path}: invalid YAML: {exc}") from None


MAX_REASONS_PER_PLUGIN = 50
MAX_REASON_CHARS = 500
MAX_SUMMARY_CHARS = 50_000


def _is_allowed_header_key(key: str, header_unchanged: bool) -> bool:
    """Return True for an allow-listed key, and in an unchanged header for any key not known to grant something."""
    if key.lower() in ALLOWED_FRONTMATTER_KEYS:
        return True
    return header_unchanged and re.sub(r"[-_\s]", "", key.lower()) not in NESTED_CAPABILITY_KEYS


def _validate_yaml_subset_syntax(
    lines: list[str], path: str, *, require_mapping: bool, header_unchanged: bool = False
) -> str | None:
    """Fail-closed syntax check for YAML frontmatter / reference YAML without PyYAML."""
    flow_stack: list[str] = []
    in_single = False
    in_double = False
    block_scalar_indent: int | None = None
    seen_top_keys: set[str] = set()
    closing_for = {"[": "]", "{": "}"}

    def scan_chars(segment: str) -> str | None:
        nonlocal in_single, in_double
        i = 0
        n = len(segment)
        while i < n:
            ch = segment[i]
            if in_single:
                if ch == "'":
                    if i + 1 < n and segment[i + 1] == "'":
                        i += 2
                        continue
                    in_single = False
                i += 1
                continue
            if in_double:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
                i += 1
                continue
            if ch == "#" and (i == 0 or segment[i - 1] in (" ", "\t")):
                return None
            at_scalar_start = i == 0 or segment[i - 1] in (" ", "\t", "[", "{", ",", ":")
            if flow_stack and at_scalar_start:
                if ch == "!":
                    return f"{path}: unsupported YAML anchor/alias/tag"
                if (
                    ch in ("&", "*")
                    and i + 1 < n
                    and not segment[i + 1].isspace()
                    and segment[i + 1] not in (",", "]", "}")
                ):
                    return f"{path}: unsupported YAML anchor/alias/tag"
            if ch == "'" and at_scalar_start:
                in_single = True
            elif ch == '"' and at_scalar_start:
                in_double = True
            elif ch in ("[", "{") and (flow_stack or i == 0):
                flow_stack.append(ch)
            elif ch in ("]", "}") and flow_stack:
                if closing_for[flow_stack[-1]] != ch:
                    return f"{path}: malformed YAML (mismatched {ch!r})"
                flow_stack.pop()
            i += 1
        return None

    for line in lines:
        if any(ch in line for ch in ("\r", "\x85", "\u2028", "\u2029")):
            return f"{path}: embedded line separator in YAML"
        if block_scalar_indent is not None:
            if not line.strip():
                continue
            indent = len(line) - len(line.lstrip(" "))
            if "\t" in line[:indent]:
                return f"{path}: tab indentation in YAML"
            if indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        if not in_single and not in_double and not flow_stack:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if "\t" in line[:indent]:
                return f"{path}: tab indentation in YAML"
            if require_mapping:
                fm_forbidden = FORBIDDEN_FRONTMATTER_KEY_RE.match(line)
                if fm_forbidden:
                    return f"{path}: YAML frontmatter contains forbidden key {fm_forbidden.group(1)!r}"
            if require_mapping and indent == 0:
                if stripped.startswith(("&", "*", "!", "<<:")):
                    return f"{path}: unsupported YAML directive/tag/merge in frontmatter"
                key_match = FRONTMATTER_KEY_RE.match(line)
                if not key_match:
                    return f"{path}: unparseable frontmatter line {line!r}"
                key = key_match.group(1)
                if key.lower() in seen_top_keys:
                    return f"{path}: duplicate YAML frontmatter key {key!r}"
                seen_top_keys.add(key.lower())
                if not _is_allowed_header_key(key, header_unchanged):
                    return f"{path}: YAML frontmatter key {key!r} is outside auto-merge allowlist"
                val = (key_match.group(2) or "").strip()
                if re.match(r"^[|>][+-]?\d*$", val):
                    block_scalar_indent = indent
                    continue
                if val.startswith(("&", "*", "!")):
                    return f"{path}: unsupported YAML anchor/alias/tag in frontmatter"
                err = scan_chars(val)
                if err:
                    return err
                if (
                    not in_single
                    and not in_double
                    and not flow_stack
                    and val
                    and not val.startswith(('"', "'"))
                    and re.search(r":(?:\s|$)", _strip_yaml_scalar(val))
                ):
                    return f"{path}: malformed YAML scalar containing unquoted colon in {key!r}"
                continue
            else:
                if stripped.startswith(("&", "*", "!", "<<:")):
                    return f"{path}: unsupported YAML directive/tag/merge"
                kv = FRONTMATTER_KEY_RE.match(stripped)
                if kv:
                    val = (kv.group(2) or "").strip()
                    if re.match(r"^[|>][+-]?\d*$", val):
                        block_scalar_indent = indent
                        continue
                    if val.startswith(("&", "*", "!")):
                        return f"{path}: unsupported YAML anchor/alias/tag"
                    err = scan_chars(val)
                    if err:
                        return err
                    if (
                        not in_single
                        and not in_double
                        and not flow_stack
                        and val
                        and not val.startswith(('"', "'"))
                        and re.search(r":(?:\s|$)", _strip_yaml_scalar(val))
                    ):
                        return f"{path}: malformed YAML scalar containing unquoted colon"
                elif stripped.startswith("- "):
                    item = stripped[2:].strip()
                    item_kv = FRONTMATTER_KEY_RE.match(item)
                    if item_kv:
                        val = (item_kv.group(2) or "").strip()
                        if re.match(r"^[|>][+-]?\d*$", val):
                            block_scalar_indent = indent
                            continue
                        if val.startswith(("&", "*", "!")):
                            return f"{path}: unsupported YAML anchor/alias/tag"
                        err = scan_chars(val)
                        if err:
                            return err
                    else:
                        if item.startswith(("&", "*", "!")):
                            return f"{path}: unsupported YAML anchor/alias/tag"
                        err = scan_chars(item)
                        if err:
                            return err
                else:
                    if stripped.startswith(("&", "*", "!")):
                        return f"{path}: unsupported YAML anchor/alias/tag"
                    err = scan_chars(stripped)
                    if err:
                        return err
        else:
            err = scan_chars(line)
            if err:
                return err

    if in_single or in_double:
        return f"{path}: malformed YAML (unterminated quoted string)"
    if flow_stack:
        return f"{path}: malformed YAML (unterminated flow collection {flow_stack[-1]!r})"
    return None


def _check_nested_frontmatter_value(
    value: object,
    trail: str,
    path: str,
    *,
    seen_containers: set[int] | None = None,
) -> str | None:
    """Fail closed on nested capability keys, cyclic/aliased containers, or exotic YAML types."""
    seen = seen_containers if seen_containers is not None else set()
    stack: list[tuple[object, str]] = [(value, trail)]
    while stack:
        current, where = stack.pop()
        cur_type = type(current)
        if cur_type in ALLOWED_YAML_SCALAR_TYPES:
            continue
        if cur_type is dict:
            obj_id = id(current)
            if obj_id in seen:
                return f"{path}: cyclic or aliased YAML container at {where!r}"
            seen.add(obj_id)
            for key, child in current.items():
                if type(key) is not str:
                    return (
                        f"{path}: unsupported YAML mapping key type "
                        f"{type(key).__name__!r} at {where!r}"
                    )
                child_where = f"{where}.{key}"
                if re.sub(r"[-_\s]", "", key.lower()) in NESTED_CAPABILITY_KEYS:
                    return f"{path}: nested YAML frontmatter key {child_where!r} is outside auto-merge allowlist"
                stack.append((child, child_where))
        elif cur_type is list:
            obj_id = id(current)
            if obj_id in seen:
                return f"{path}: cyclic or aliased YAML container at {where!r}"
            seen.add(obj_id)
            for idx, child in enumerate(current):
                stack.append((child, f"{where}[{idx}]"))
        else:
            return f"{path}: unsupported YAML value type {cur_type.__name__!r} at {where!r}"
    return None


def _check_frontmatter(
    text: str,
    path: str,
    *,
    require_frontmatter: bool,
    header_unchanged: bool = False,
) -> str | None:
    # Reject bare CR or YAML 1.1 line separators anywhere before splitting so
    # alternate parsers cannot split a line into a hidden frontmatter block.
    normalized = text.replace("\r\n", "\n")
    if any(ch in normalized for ch in ("\r", "\x85", "\u2028", "\u2029")):
        return f"{path}: embedded line separator in markdown"
    lines = normalized.split("\n")
    if lines:
        lines[0] = lines[0].removeprefix("\ufeff")
    if not lines:
        return f"{path}: missing YAML frontmatter" if require_frontmatter else None
    start_idx = 0
    if not require_frontmatter:
        while start_idx < len(lines) and not lines[start_idx].strip():
            start_idx += 1
        if start_idx >= len(lines):
            return None
        first_stripped = lines[start_idx].lstrip()
        if first_stripped.startswith("%"):
            return f"{path}: YAML directive before frontmatter"
        if first_stripped.startswith("---") and lines[start_idx].rstrip(" \t") != "---":
            return f"{path}: ambiguous frontmatter opening delimiter"
    if lines[start_idx].rstrip(" \t") != "---":
        if require_frontmatter:
            return f"{path}: missing YAML frontmatter"
        return None
    closing_idx: int | None = None
    for idx in range(start_idx + 1, len(lines)):
        line = lines[idx]
        if require_frontmatter and line.rstrip(" \t") == "...":
            # Claude Code reads on to the next `---`, so a tools list could follow here.
            return f"{path}: frontmatter delimiter '...' in SKILL.md"
        if line.rstrip(" \t") in ("---", "..."):
            closing_idx = idx
            break
        if line.strip() in ("---", "..."):
            return f"{path}: ambiguous indented frontmatter delimiter"
    if closing_idx is None:
        return f"{path}: unclosed YAML frontmatter"

    fm_lines = lines[start_idx + 1 : closing_idx]
    fm_text = "\n".join(fm_lines)
    # Run the strict syntax + allowlist check first (preserves forbidden-key messages).
    subset_err = _validate_yaml_subset_syntax(
        fm_lines, path, require_mapping=True, header_unchanged=header_unchanged
    )
    if subset_err:
        return subset_err
    # Require full YAML parsing (PyYAML) before approving auto-merge.
    try:
        parsed = _load_yaml_no_dupes(fm_text, path)
    except CatalogError as exc:
        return str(exc)
    if parsed is None:
        return f"{path}: full YAML parser (PyYAML) unavailable; cannot approve for auto-merge"
    if not isinstance(parsed, dict):
        return f"{path}: YAML frontmatter root is not a mapping"
    for key in parsed:
        if not isinstance(key, str) or not _is_allowed_header_key(key, header_unchanged):
            return f"{path}: YAML frontmatter key {key!r} is outside auto-merge allowlist"
    seen_containers: set[int] = {id(parsed)}
    for key, value in parsed.items():
        nested_err = _check_nested_frontmatter_value(
            value, key, path, seen_containers=seen_containers
        )
        if nested_err is not None:
            return nested_err
    if require_frontmatter:
        lowered = {k.lower(): v for k, v in parsed.items() if isinstance(k, str)}
        for req_key in ("name", "description"):
            val = lowered.get(req_key)
            if not isinstance(val, str) or not val.strip():
                return f"{path}: SKILL.md frontmatter requires non-empty string {req_key!r}"
    return None


def _check_plain_text_blob(
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    entry: DiffEntry,
    *,
    check_shell_injection: bool = False,
    validate_json: bool = False,
) -> list[str]:
    reasons: list[str] = []
    checks = []
    if entry.status != "A":
        checks.append(("old", old_sha))
    if entry.status != "D":
        checks.append(("new", new_sha))
    for label, commit in checks:
        try:
            raw = _read_git_blob(repo_dir, commit, entry.path)
        except (CatalogError, subprocess.CalledProcessError, OSError) as exc:
            reasons.append(f"{entry.path} ({label}): unreadable blob ({exc})")
            continue
        if b"\x00" in raw:
            reasons.append(f"{entry.path} ({label}): binary content (NUL byte) not allowed for auto-merge")
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            reasons.append(f"{entry.path} ({label}): non-UTF-8 content not allowed for auto-merge ({exc})")
            continue
        if check_shell_injection and SHELL_INJECTION_RE.search(text):
            reasons.append(f"{entry.path} ({label}): contains Claude shell injection syntax")
        if validate_json:
            try:
                _load_json_no_dupes(raw, f"{entry.path} ({label})")
            except (CatalogError, ValueError) as exc:
                reasons.append(f"{entry.path} ({label}): invalid JSON data ({exc})")
    return reasons


def _header(raw: bytes) -> bytes:
    """Return the header of a text, or all of the text if the header does not end."""
    text = raw.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not text.startswith(b"---"):
        return b""
    found = SKILL_HEADER_RE.match(text)
    return found[0] if found else text


def _has_same_header(repo_dir: Path, old_sha: str, new_sha: str, path: str) -> bool:
    """Return True if a file starts with the same header at both commits.

    Compares the exact bytes: to a parser, `1` can equal `true`, and other line
    endings can hide the header from another one.
    """
    old, new = (SKILL_HEADER_RE.match(_read_git_blob(repo_dir, sha, path)) for sha in (old_sha, new_sha))
    return bool(old and new) and old[0] == new[0]


def _check_markdown_frontmatter_change(
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    entry: DiffEntry,
    *,
    require_frontmatter: bool,
) -> list[str]:
    reasons: list[str] = []
    checks = []
    if entry.status != "A":
        checks.append(("old", old_sha))
    if entry.status != "D":
        checks.append(("new", new_sha))
    # A setting that this guard doesn't know is no reason to wait while a skill's header stays the same (D430-1).
    header_unchanged = (
        require_frontmatter and entry.status == "M" and _has_same_header(repo_dir, old_sha, new_sha, entry.path)
    )
    for label, commit in checks:
        try:
            text = _read_git_blob(repo_dir, commit, entry.path).decode("utf-8")
        except (CatalogError, subprocess.CalledProcessError, UnicodeDecodeError) as exc:
            reasons.append(f"{entry.path} ({label}): unreadable ({exc})")
            continue
        issue = _check_frontmatter(
            text,
            f"{entry.path} ({label})",
            require_frontmatter=require_frontmatter,
            header_unchanged=header_unchanged,
        )
        if issue:
            reasons.append(issue)
    return reasons


def _parse_ls_tree_z(data: bytes) -> list[tuple[str, str, str]]:
    """Parse `git ls-tree -z` into `(mode, obj_type, path)` tuples."""
    if not data:
        return []
    items: list[tuple[str, str, str]] = []
    for rec in data.split(b"\x00"):
        if not rec:
            continue
        meta_b, sep, path_b = rec.partition(b"\t")
        if not sep:
            raise CatalogError(f"malformed git ls-tree record: {rec!r}")
        meta = meta_b.decode("utf-8", errors="replace").split(" ")
        if len(meta) != 3:
            raise CatalogError(f"malformed git ls-tree metadata: {meta_b!r}")
        path = path_b.decode("utf-8")
        items.append((meta[0], meta[1], path))
    return items


def _same(path: str) -> str:
    """Fold what macOS disks ignore: case and the way accents are written."""
    return unicodedata.normalize("NFC", path).lower()


@functools.lru_cache(maxsize=4)
def _spellings(repo_dir: Path, commit: str) -> dict[str, set[str]]:
    """Return all files and folders of a commit by what macOS disks take for the same name."""
    found: dict[str, set[str]] = {}
    for _mode, _obj_type, path in _parse_ls_tree_z(git("ls-tree", "-r", "-z", commit, cwd=repo_dir, text=False).stdout):
        while path and path not in found.setdefault(_same(path), set()):
            found[_same(path)].add(path)
            path = posixpath.dirname(path)
    return found


def _as_spelled(repo_dir: Path, commit: str, path: str) -> set[str]:
    """Return a path and everything in the commit that a disk which ignores case takes for it."""
    return {path, *_spellings(repo_dir, commit).get(_same(path), ())}


def _is_within_subpath(path: str, subpath: str) -> bool:
    if not subpath:
        return True
    return path == subpath or path.startswith(f"{subpath}/")


def _check_path_ancestors(repo_dir: Path, commit: str, path: str, label: str) -> list[str]:
    if not path:
        return []
    parts = path.split("/")
    ancestors = {
        spelled for i in range(1, len(parts) + 1) for spelled in _as_spelled(repo_dir, commit, "/".join(parts[:i]))
    }
    proc = git("ls-tree", "-z", commit, "--", *sorted(ancestors), cwd=repo_dir, text=False)
    reasons: list[str] = []
    for mode, _obj_type, anc_path in _parse_ls_tree_z(proc.stdout):
        if mode == "120000":
            reasons.append(f"{label} or ancestor is a symlink at {commit[:7]}: {anc_path}")
    return reasons


def verify_subpath_exists(repo_dir: Path, commit: str, subpath: str) -> str | None:
    """Return an error string if `subpath` does not exist as a directory tree at `commit`."""
    if not subpath:
        return None
    proc = git("ls-tree", "-z", commit, "--", subpath, cwd=repo_dir, text=False)
    items = _parse_ls_tree_z(proc.stdout)
    if not items:
        return f"configured subpath {subpath!r} does not exist at {commit[:7]}"
    mode, obj_type, matched_path = items[0]
    if matched_path != subpath or mode != "040000" or obj_type != "tree":
        return (
            f"configured subpath {subpath!r} is not a directory at {commit[:7]} "
            f"({mode} {obj_type})"
        )
    return None


def _has_parent_traversal_after_segment(raw_target: str) -> bool:
    """Return True if target uses `..` after a non-`..` path segment (e.g. `alias/..`)."""
    seen_segment = False
    for seg in raw_target.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if seen_segment:
                return True
        else:
            seen_segment = True
    return False


def _collect_symlink_targets_and_check_ancestors(
    repo_dir: Path,
    commit: str,
    subpath: str,
) -> tuple[set[str], list[str]]:
    """Return `(external_targets, blocking_reasons)` for symlinks at `commit`."""
    external_targets: set[str] = set()
    reasons: list[str] = []

    if subpath:
        reasons.extend(_check_path_ancestors(repo_dir, commit, subpath, "subpath"))

    visited_roots: set[str] = set()
    pending_roots: list[str] = [subpath] if subpath else [""]
    while pending_roots:
        root = pending_roots.pop()
        if root in visited_roots:
            continue
        visited_roots.add(root)
        args = ["ls-tree", "-r", "-z", commit]
        if root:
            args.extend(["--", root])
        proc = git(*args, cwd=repo_dir, text=False)
        for mode, _obj_type, link_path in _parse_ls_tree_z(proc.stdout):
            if mode != "120000":
                continue
            try:
                raw_target = _read_git_blob(repo_dir, commit, link_path).decode("utf-8")
            except (CatalogError, subprocess.CalledProcessError, UnicodeDecodeError) as exc:
                reasons.append(f"unreadable symlink target at {commit[:7]} {link_path}: {exc}")
                continue
            if not raw_target or raw_target.startswith("/"):
                reasons.append(
                    f"absolute or empty symlink target at {commit[:7]} {link_path}: {raw_target!r}"
                )
                continue
            if _has_parent_traversal_after_segment(raw_target):
                reasons.append(
                    f"ambiguous symlink traversal after path segment at {commit[:7]} "
                    f"{link_path} -> {raw_target!r}"
                )
                continue
            base_dir = posixpath.dirname(link_path)
            resolved = posixpath.normpath(
                posixpath.join(base_dir, raw_target) if base_dir else raw_target
            )
            if resolved == ".." or resolved.startswith(("../", "/")):
                reasons.append(
                    f"symlink escapes repository root at {commit[:7]} {link_path} -> {raw_target!r}"
                )
                continue
            if resolved == ".":
                resolved = ""
            if subpath and not _is_within_subpath(resolved, subpath):
                if not resolved:
                    reasons.append(
                        f"symlink points to repository root at {commit[:7]} {link_path}"
                    )
                    continue
                reasons.extend(
                    _check_path_ancestors(repo_dir, commit, resolved, "external symlink target")
                )
                for spelled in _as_spelled(repo_dir, commit, resolved) - external_targets:
                    external_targets.add(spelled)
                    if spelled not in visited_roots:
                        pending_roots.append(spelled)
    return external_targets, reasons


def _iter_strings(obj: object) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        out: list[str] = []
        for item in obj:
            out.extend(_iter_strings(item))
        return out
    if isinstance(obj, dict):
        out = []
        for val in obj.values():
            out.extend(_iter_strings(val))
        return out
    return []


def _tokenize_shell_recursive(value: str, depth: int = 0) -> list[str]:
    if depth >= 4:
        return [value]
    try:
        raw_tokens = shlex.split(value)
    except ValueError:
        raw_tokens = value.split()
    tokens: list[str] = []
    for tok in raw_tokens:
        if any(ws in tok for ws in (" ", "\t")) and tok != value:
            tokens.extend(_tokenize_shell_recursive(tok, depth + 1))
        else:
            tokens.append(tok)
    return tokens


def _extract_candidate_paths(value: str, base_dirs: list[str]) -> tuple[set[str], list[str]]:
    candidates: set[str] = set()
    reasons: list[str] = []
    for raw_token in _tokenize_shell_recursive(value):
        cleaned_tok = raw_token.strip(SHELL_PUNCT_STRIP)
        if not cleaned_tok or cleaned_tok.startswith(("http://", "https://")):
            continue
        if cleaned_tok.startswith("-") and "=" in cleaned_tok:
            flag_val = cleaned_tok.split("=", 1)[1].strip(SHELL_PUNCT_STRIP)
            env_match = ENV_ASSIGN_RE.match(flag_val)
            token = env_match.group(1).strip(SHELL_PUNCT_STRIP) if env_match else flag_val
        else:
            env_match = ENV_ASSIGN_RE.match(cleaned_tok)
            token = env_match.group(1).strip(SHELL_PUNCT_STRIP) if env_match else cleaned_tok
        if not token or token.startswith(("-", "http://", "https://")):
            continue
        has_root_var = bool(PLUGIN_ROOT_VAR_RE.search(token))
        cleaned = PLUGIN_ROOT_VAR_RE.sub("", token).lstrip("/")
        if cleaned.startswith(":("):
            reasons.append(f"manifest path reference contains git pathspec magic: {token!r}")
            continue
        if not has_root_var and "/" not in token and not token.startswith("."):
            continue
        if not has_root_var and token.startswith("/"):
            continue
        if not cleaned:
            continue
        for base in base_dirs:
            resolved = posixpath.normpath(posixpath.join(base, cleaned) if base else cleaned)
            if resolved == ".." or resolved.startswith(("../", "/")):
                reasons.append(f"manifest path reference escapes repository root: {token!r}")
                continue
            if resolved == ".":
                reasons.append(RootReference(f"manifest path reference points to repository root: {token!r}"))
                continue
            if resolved.startswith(":("):
                reasons.append(f"manifest path reference contains git pathspec magic: {token!r}")
                continue
            candidates.add(resolved)
    return candidates, reasons


def _is_package_root_marker(value: object) -> bool:
    return isinstance(value, str) and value in PACKAGE_ROOT_MARKERS


def _strip_package_root_markers(config_obj: object, rel_path: str) -> object:
    """Drop declarative package-root `source` markers from a recognized marketplace.

    Only `plugins[].source == "./"` (or `"."`) and the Codex form
    `plugins[].source == {"source": "local", "path": "./"}` count, and only in a
    marketplace manifest at a recognized location relative to the plugin root
    without `metadata.pluginRoot`. Such a marker names the plugin root, which the
    diff always covers (the whole diff for a whole repository, the subpath
    otherwise). Every other string, including any other root reference, stays
    for the path scanner.
    """
    if rel_path not in MARKETPLACE_MANIFEST_PATHS or not isinstance(config_obj, dict):
        return config_obj
    metadata = config_obj.get("metadata")
    if metadata is not None and (not isinstance(metadata, dict) or "pluginRoot" in metadata):
        return config_obj
    plugins = config_obj.get("plugins")
    if not isinstance(plugins, list):
        return config_obj
    stripped: list[object] = []
    for entry in plugins:
        if isinstance(entry, dict):
            source = entry.get("source")
            is_marker = _is_package_root_marker(source) or (
                isinstance(source, dict)
                and set(source) == {"source", "path"}
                and source.get("source") == "local"
                and _is_package_root_marker(source.get("path"))
            )
            if is_marker:
                entry = {k: v for k, v in entry.items() if k != "source"}
        stripped.append(entry)
    return {**config_obj, "plugins": stripped}


def _collect_manifest_referenced_paths(
    repo_dir: Path,
    commit: str,
    subpath: str,
) -> tuple[set[str], list[str]]:
    """Collect repo-relative paths named by manifests, hook configs, and MCP/LSP configs."""
    referenced: set[str] = set()
    reasons: list[str] = []
    args = ["ls-tree", "-r", "-z", commit]
    if subpath:
        args.extend(["--", subpath])
    proc = git(*args, cwd=repo_dir, text=False)
    blobs: dict[str, tuple[str, str]] = {}
    for mode, obj_type, path in _parse_ls_tree_z(proc.stdout):
        lower_base = posixpath.basename(path).lower()
        parts_lower = {p.lower() for p in path.split("/")[:-1]}
        is_special_config = (
            lower_base == "plugin.json"
            or lower_base in HOOK_AND_CONFIG_REF_FILENAMES
            or lower_base.endswith(".mcp.json")
            or (lower_base.endswith(".json") and "hooks" in parts_lower)
        )
        if mode == "120000" and is_special_config:
            reasons.append(f"symlinked manifest/hook/config file at {commit[:7]}: {path}")
            continue
        if obj_type == "blob" and mode != "120000":
            blobs[path] = (mode, obj_type)

    def _record_candidates(raw_values: list[str], base_dirs: list[str]) -> list[str]:
        found_json: list[str] = []
        for text in raw_values:
            cands, cand_reasons = _extract_candidate_paths(text, base_dirs)
            cands = {spelled for cand in cands for spelled in _as_spelled(repo_dir, commit, cand)}
            for cand in cands:
                reasons.extend(
                    _check_path_ancestors(repo_dir, commit, cand, "manifest-referenced path")
                )
                if cand.lower().endswith(".json"):
                    found_json.append(cand)
            referenced.update(cands)
            reasons.extend(cand_reasons)
        return found_json

    pending_config_jsons: list[str] = []
    visited_config_jsons: set[str] = set()

    for path in sorted(blobs):
        lower_base = posixpath.basename(path).lower()
        parts_lower = {p.lower() for p in path.split("/")[:-1]}
        is_plugin_manifest = lower_base == "plugin.json"
        is_hook_or_config = (
            lower_base in HOOK_AND_CONFIG_REF_FILENAMES
            or lower_base.endswith(".mcp.json")
            or (lower_base.endswith(".json") and "hooks" in parts_lower)
        )
        if not is_plugin_manifest and not is_hook_or_config:
            continue
        if is_hook_or_config:
            visited_config_jsons.add(path)
        try:
            raw = _read_git_blob(repo_dir, commit, path)
            config_obj = _load_json_no_dupes(raw, path)
        except (CatalogError, subprocess.CalledProcessError, UnicodeDecodeError, ValueError) as exc:
            reasons.append(f"unreadable or invalid config {path} at {commit[:7]}: {exc}")
            continue
        config_dir = posixpath.dirname(path)
        base_dirs = list(dict.fromkeys([subpath, config_dir]))
        if is_plugin_manifest:
            if not isinstance(config_obj, dict):
                reasons.append(f"unreadable or invalid manifest {path} at {commit[:7]}: root is not a JSON object")
                continue
            for key in sorted(MANIFEST_PATH_REF_KEYS):
                if key not in config_obj:
                    continue
                found_jsons = _record_candidates(_iter_strings(config_obj[key]), base_dirs)
                for jpath in found_jsons:
                    if jpath not in visited_config_jsons:
                        pending_config_jsons.append(jpath)
        else:
            if subpath:
                sub_prefix = f"{subpath.rstrip('/')}/"
                rel_path = path[len(sub_prefix) :] if path.startswith(sub_prefix) else ""
            else:
                rel_path = path
            scanned_obj = _strip_package_root_markers(config_obj, rel_path)
            found_jsons = _record_candidates(_iter_strings(scanned_obj), base_dirs)
            for jpath in found_jsons:
                if jpath not in visited_config_jsons:
                    pending_config_jsons.append(jpath)

    # Follow JSON hook/MCP/LSP configs referenced by manifests or other configs
    while pending_config_jsons:
        jpath = pending_config_jsons.pop()
        if jpath in visited_config_jsons:
            continue
        visited_config_jsons.add(jpath)
        if jpath in blobs:
            info = blobs[jpath]
        else:
            check_proc = git("ls-tree", "-z", commit, "--", jpath, cwd=repo_dir, text=False)
            items = _parse_ls_tree_z(check_proc.stdout)
            if not items:
                continue
            if items[0][0] == "120000":
                reasons.append(f"symlinked referenced config file at {commit[:7]}: {jpath}")
                continue
            if items[0][1] != "blob":
                continue
            info = (items[0][0], items[0][1])
        del info
        try:
            raw = _read_git_blob(repo_dir, commit, jpath)
            config_obj = _load_json_no_dupes(raw, jpath)
        except (CatalogError, subprocess.CalledProcessError, UnicodeDecodeError, ValueError) as exc:
            reasons.append(f"unreadable or invalid referenced config {jpath} at {commit[:7]}: {exc}")
            continue
        config_dir = posixpath.dirname(jpath)
        base_dirs = list(dict.fromkeys([subpath, config_dir]))
        for next_json in _record_candidates(_iter_strings(config_obj), base_dirs):
            if next_json not in visited_config_jsons:
                pending_config_jsons.append(next_json)

    return referenced, reasons


def _is_repository_only(rel_path: str) -> bool:
    """Return True for a plain data file in a directory that serves only the repository."""
    base = posixpath.basename(rel_path).lower()
    return (
        any(
            rel_path.startswith(directory) and base.endswith(suffixes)
            for directory, suffixes in REPOSITORY_ONLY_FILES.items()
        )
        and base != "skill.md"
        and base not in BLOCKED_DATA_FILENAMES
        and not base.endswith(".mcp.json")
        and not ({p.lower() for p in rel_path.split("/")[:-1]} & SENSITIVE_DIRS)
    )


def _names_repository_only_dir(path: str) -> bool:
    """Return True if a path or glob, relative to the root, is or contains such a directory."""
    first = posixpath.normpath(path).lower().split("/")[0]
    return first in {".", ".."} or any(fnmatch.fnmatch(r, first) for r in REPOSITORY_ONLY_ROOTS)


def _strings_except_source(obj: object) -> list[str]:
    """Every string in a manifest, without the `source` that names the package root."""
    if isinstance(obj, dict):
        return [
            s
            for key, value in obj.items()
            if not (key == "source" and _is_package_root_marker(value))
            for s in (key, *_strings_except_source(value))
        ]
    if isinstance(obj, list):
        return [s for value in obj for s in _strings_except_source(value)]
    return [obj] if isinstance(obj, str) else []


def _repository_only_dirs_in_use(repo_dir: Path, commit: str) -> bool:
    """Return True if a symlink or a JSON, TOML or YAML file could lead a harness into these directories.

    Paths compare without case, because macOS disks usually ignore it. Anything
    unreadable counts as in use. Scripts are not searched: an approved script that
    reads data from these directories is not noticed.
    """
    proc = git("ls-tree", "-r", "-z", commit, cwd=repo_dir, text=False)
    for mode, _obj_type, path in _parse_ls_tree_z(proc.stdout):
        lowered = path.lower()
        if posixpath.basename(path) == "package-lock.json" and mode != "120000":
            continue  # npm only, and its root package is named ""
        if mode == "120000":
            target = _read_git_blob(repo_dir, commit, path).decode("utf-8", "replace")
            if target.startswith("/") or _names_repository_only_dir(
                posixpath.join(posixpath.dirname(path), target)
            ):
                return True
        elif lowered.endswith((".json", ".toml", ".yaml", ".yml")) and not path.startswith(
            tuple(f"{r}/" for r in REPOSITORY_ONLY_ROOTS)
        ):
            raw = _read_git_blob(repo_dir, commit, path)
            try:
                strings = (
                    _strings_except_source(_load_json_no_dupes(raw, path))
                    if lowered.endswith(".json")
                    else [raw.decode("utf-8")]
                )
            except (CatalogError, ValueError):
                return True
            for value in strings:
                bare = PLUGIN_ROOT_VAR_RE.sub("", value).strip().lower()
                if REPOSITORY_ONLY_ROOT_RE.search(bare):
                    return True
                if lowered.endswith(".json") and "\n" not in bare and _names_repository_only_dir(bare):
                    return True
    return False


def _is_inert_repository_file(repo_dir: Path, old_sha: str, new_sha: str, entry: DiffEntry) -> bool:
    """Return True unless a Markdown file carries frontmatter or syntax that a harness acts on.

    A JSON file must be JSON, so that it cannot hold a plain text.
    """
    if entry.path.lower().endswith(".json"):
        return not _check_plain_text_blob(repo_dir, old_sha, new_sha, entry, validate_json=True)
    if not entry.path.lower().endswith(".md"):
        return True
    if _check_plain_text_blob(repo_dir, old_sha, new_sha, entry, check_shell_injection=True):
        return False
    if entry.status == "D":
        return True
    raw = _read_git_blob(repo_dir, new_sha, entry.path)
    text = raw.decode("utf-8")
    return bool(CHANGESET_FRONTMATTER_RE.match(text)) or not (
        _header(raw) or _check_frontmatter(text, entry.path, require_frontmatter=False)
    )


def evaluate_diff_entries(
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    subpath: str,
    entries: list[DiffEntry],
    *,
    external_targets: set[str] | None = None,
    manifest_ref_paths: set[str] | None = None,
    skip_repository_only: bool = False,
) -> list[str]:
    """Return blocking reasons unless every diff entry is positively allow-listed.

    Allow-listed text blocks too, because a skill can point to any of it. These
    reasons come last, so that a shortened list still shows the others.
    """
    hidden: list[str] = []
    reasons: list[str] = []
    unread: list[str] = []
    counters: list[str] = []
    prefix = f"{subpath}/" if subpath else ""
    ext_targets = external_targets or set()
    ref_paths = manifest_ref_paths or set()
    for entry in entries:
        entry_reasons: list[str] = []
        is_special_mode = entry.old_mode in SPECIAL_GIT_MODES or entry.new_mode in SPECIAL_GIT_MODES
        if is_special_mode:
            # What a symlink or a submodule leads to is not in the diff, so no reader sees it.
            hidden.append(f"special git mode ({entry.old_mode}->{entry.new_mode}) in {entry.path}")

        matched_ext = next(
            (t for t in sorted(ext_targets) if _is_within_subpath(_same(entry.path), _same(t))),
            None,
        )
        if matched_ext is not None:
            entry_reasons.append(f"external symlink target {matched_ext!r} modified: {entry.path}")

        matched_ref = next(
            (r for r in sorted(ref_paths) if _is_within_subpath(_same(entry.path), _same(r))),
            None,
        )
        if matched_ref is not None:
            entry_reasons.append(f"manifest-referenced path {matched_ref!r} modified: {entry.path}")

        rel_path = entry.path
        in_subpath = True
        if prefix:
            if rel_path == subpath:
                entry_reasons.append(f"plugin subpath replaced by non-directory entry: {entry.path}")
                in_subpath = False
            elif not rel_path.startswith(prefix):
                if not entry_reasons and not is_special_mode:
                    continue
                in_subpath = False
            else:
                rel_path = rel_path[len(prefix) :]

        if not in_subpath:
            reasons.extend(entry_reasons)
            continue

        if (
            skip_repository_only
            and not is_special_mode
            and not entry_reasons
            and (entry.status, entry.old_mode, entry.new_mode) in ALLOWED_DIFF_STATES
            and _is_repository_only(rel_path)
            and _is_inert_repository_file(repo_dir, old_sha, new_sha, entry)
        ):
            is_text = rel_path.lower().endswith(".md") or _gains_words(repo_dir, old_sha, new_sha, entry)
            (unread if is_text else counters).append(entry.path)
            continue

        is_exec_new = entry.new_mode == "100755"
        if is_exec_new:
            entry_reasons.append(f"executable file mode (100755) touched: {entry.path}")

        if (
            not is_special_mode
            and not is_exec_new
            and (entry.status, entry.old_mode, entry.new_mode) not in ALLOWED_DIFF_STATES
        ):
            entry_reasons.append(
                f"non-standard diff status/mode ({entry.status} {entry.old_mode}->{entry.new_mode}) in {entry.path}"
            )

        parts = rel_path.split("/")
        lowered_parts = {p.lower() for p in parts}
        hit_dirs = sorted(lowered_parts & SENSITIVE_DIRS)
        if hit_dirs:
            entry_reasons.append(f"sensitive directory {hit_dirs} touched: {entry.path}")

        basename = parts[-1]
        lower_base = basename.lower()
        if lower_base in SENSITIVE_FILENAMES or lower_base.endswith(".mcp.json"):
            entry_reasons.append(f"sensitive MCP/hooks/config file touched: {entry.path}")

        if lower_base == "plugin.json":
            entry_reasons.extend(_check_manifest_change(repo_dir, old_sha, new_sha, entry))

        if lower_base == "skill.md":
            entry_reasons.extend(
                HeaderRemark(remark)
                for remark in _check_markdown_frontmatter_change(
                    repo_dir, old_sha, new_sha, entry, require_frontmatter=True
                )
            )
        elif lower_base.endswith(".md"):
            entry_reasons.extend(
                HeaderRemark(remark)
                for remark in _check_markdown_frontmatter_change(
                    repo_dir, old_sha, new_sha, entry, require_frontmatter=False
                )
            )

        # Positive allow-list: only inert docs/skill text and unreferenced reference data.
        has_hidden_segment = any(p.startswith(".") for p in parts)
        allowlisted = False
        if not has_hidden_segment and not is_special_mode and not is_exec_new and (
            entry.status,
            entry.old_mode,
            entry.new_mode,
        ) in ALLOWED_DIFF_STATES:
            parent_dirs_lower = {p.lower() for p in parts[:-1]}
            if lower_base.endswith(".md"):
                allowlisted = True
                entry_reasons.extend(
                    _check_plain_text_blob(
                        repo_dir, old_sha, new_sha, entry, check_shell_injection=True
                    )
                )
            elif (
                (len(parts) == 1 and lower_base in (ALLOWED_EXTENSIONLESS_TEXT_FILES | ALLOWED_TOPLEVEL_LICENSE_TEXT_FILES))
                or (
                    lower_base.endswith(".txt")
                    and bool(parent_dirs_lower & ALLOWED_DATA_DIRS)
                    and lower_base != "cmakelists.txt"
                    and "requirements" not in lower_base
                    and "constraints" not in lower_base
                )
            ):
                allowlisted = True
                entry_reasons.extend(_check_plain_text_blob(repo_dir, old_sha, new_sha, entry))
            elif (
                lower_base.endswith(".json")
                and lower_base not in BLOCKED_DATA_FILENAMES
                and bool(parent_dirs_lower & ALLOWED_DATA_DIRS)
            ):
                allowlisted = True
                entry_reasons.extend(
                    _check_plain_text_blob(
                        repo_dir,
                        old_sha,
                        new_sha,
                        entry,
                        validate_json=True,
                    )
                )

        if allowlisted:
            unread.append(entry.path)
        else:
            if lower_base == "plugin.json":
                if not any("manifest sensitive field" in r for r in entry_reasons):
                    entry_reasons.append(
                        f"manifest file changed (outside docs/skill text allowlist): {entry.path}"
                    )
            elif all(isinstance(r, HeaderRemark) for r in entry_reasons) and not is_special_mode:
                entry_reasons.append(
                    f"file outside docs/skill text auto-merge allowlist: {entry.path}"
                )

        reasons.extend(entry_reasons)
    if unread:
        # A changed text can point to a counter file, so whoever reads the text needs to see that too.
        unread.extend(counters)
    linked: list[str] = []
    if unread or reasons:
        ordinary = [e.path for e in entries if not {e.old_mode, e.new_mode} & SPECIAL_GIT_MODES and e.status != "D"]
        linked = _names_through_symlinks(repo_dir, new_sha, ordinary)
    return [
        *hidden,
        *linked,
        *(reason if isinstance(reason, ReaderMayLift) else ReaderMayLift(reason) for reason in reasons),
        *(UnreadText(f"{UNREAD_TEXT_REASON}: {path}") for path in unread),
    ]


def _gains_words(repo_dir: Path, old_sha: str, new_sha: str, entry: DiffEntry) -> bool:
    """Return True unless only digits, ASCII signs and words that were there before changed in a counter file."""
    if entry.status == "D":
        return False
    try:
        old = "" if entry.status == "A" else _read_git_blob(repo_dir, old_sha, entry.path).decode("utf-8")
        new = _read_git_blob(repo_dir, new_sha, entry.path).decode("utf-8")
    except ValueError:
        return True
    return not set(COUNTER_WORD_RE.findall(new)) <= set(COUNTER_WORD_RE.findall(old))


def _names_through_symlinks(repo_dir: Path, commit: str, paths: list[str]) -> list[str]:
    """Return reasons for changed files that a symlink can turn into a script, a hook or a skill.

    The checks go by a file's own name, so the reader is told every other one.
    """

    links = []
    for mode, _obj_type, link in _parse_ls_tree_z(git("ls-tree", "-r", "-z", commit, cwd=repo_dir, text=False).stdout):
        if mode == "120000":
            target = _read_git_blob(repo_dir, commit, link).decode("utf-8", "surrogateescape")
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(link), target))
            links.append((_same(link), "" if resolved == "." else _same(resolved)))
    if any(_is_within_subpath(target, link) for _link, target in links for link, _target in links):
        # Where a chain of links ends is not worked out, so no reader can be told.
        return [f"a symlink leads to another one, so how this file is loaded was not checked: {path}" for path in paths]
    reasons: list[str] = []
    for path in paths:
        for link, target in links:
            if not _is_within_subpath(_same(path), target):
                continue
            shown = posixpath.join(link, _same(path)[len(target) :].lstrip("/")).rstrip("/")
            reasons.append(ReaderMayLift(f"a symlink leads to a changed file, so {path} is also loaded as {shown}"))
    return reasons


@dataclass(frozen=True)
class PluginDiff:
    """Everything that changed in what a plugin installs or uses."""

    entries: list[DiffEntry]
    external_targets: set[str]
    manifest_ref_paths: set[str]
    unchecked: list[str]
    plugin_files: list[str]  # all that the plugin has after the change


def read_plugin_diff(repo_dir: Path, old_sha: str, new_sha: str, subpath: str) -> PluginDiff:
    """Diff old_sha..new_sha (scoped to subpath + external symlink/manifest targets)."""
    external_targets: set[str] = set()
    manifest_ref_paths: set[str] = set()
    pre_reasons: list[str] = []
    subpath_err = verify_subpath_exists(repo_dir, new_sha, subpath)
    if subpath_err is not None:
        pre_reasons.append(subpath_err)
    files: dict[str, list[str]] = {}
    for commit in (old_sha, new_sha):
        ext, ext_reasons = _collect_symlink_targets_and_check_ancestors(repo_dir, commit, subpath)
        external_targets.update(ext)
        pre_reasons.extend(ext_reasons)
        refs, ref_reasons = _collect_manifest_referenced_paths(repo_dir, commit, subpath)
        manifest_ref_paths.update(refs)
        # In a whole repository the reader sees everything below the root.
        pre_reasons.extend(
            ReaderMayLift(reason) if isinstance(reason, RootReference) and not subpath else reason for reason in ref_reasons
        )
        listed = git("ls-tree", "-r", "-z", commit, cwd=repo_dir, text=False).stdout
        files[commit] = [path for _mode, _obj_type, path in _parse_ls_tree_z(listed)]

    scope = [old_sha, new_sha]
    if subpath:
        outside = [_same(path) for path in external_targets | manifest_ref_paths]
        for commit, paths in files.items():
            files[commit] = [
                path for path in paths
                if _is_within_subpath(path, subpath) or any(_is_within_subpath(_same(path), used) for used in outside)
            ]
        named = {subpath, *external_targets, *manifest_ref_paths}
        # Only what those do not cover already. A plugin can have more files than a command line takes.
        others = {
            path for paths in files.values() for path in paths
            if not any(_is_within_subpath(path, covered) for covered in named)
        }
        scope.extend(["--", *sorted(named | others)])
    entries = parse_diff_raw_z(git("diff", "--raw", "--no-renames", "-z", *scope, cwd=repo_dir, text=False).stdout)
    # The clone has no file contents yet. This fetches those of all changed files at once, not one by one later.
    git("diff", "--numstat", "--no-renames", *scope, cwd=repo_dir, text=False)
    return PluginDiff(entries, external_targets, manifest_ref_paths, pre_reasons, files[new_sha])


def _only_version_changed(repo_dir: Path, old_sha: str, new_sha: str, entry: DiffEntry) -> bool:
    """Return True if nothing but plain version numbers changed in a manifest."""
    if (entry.status, entry.old_mode, entry.new_mode) != ("M", "100644", "100644"):
        return False
    if posixpath.basename(entry.path).lower() not in VERSIONED_MANIFESTS:
        return False

    def without_version(obj: object) -> object:
        if not isinstance(obj, dict) or not isinstance(obj.get("version"), str) or not VERSION_NUMBER_RE.fullmatch(obj["version"]):
            return obj
        return {**obj, "version": ""}

    texts = []
    for commit in (old_sha, new_sha):
        try:
            obj = without_version(_load_json_no_dupes(_read_git_blob(repo_dir, commit, entry.path), entry.path))
        except (CatalogError, ValueError, RecursionError):
            return False
        if isinstance(obj, dict):
            if "metadata" in obj:
                obj["metadata"] = without_version(obj["metadata"])
            if isinstance(obj.get("plugins"), list):
                obj["plugins"] = [without_version(plugin) for plugin in obj["plugins"]]
        texts.append(json.dumps(obj))
    return texts[0] == texts[1]


def _evaluate(repo_dir: Path, old_sha: str, new_sha: str, subpath: str, diff: PluginDiff, entries: list[DiffEntry]) -> list[str]:
    return evaluate_diff_entries(
        repo_dir,
        old_sha,
        new_sha,
        subpath,
        entries,
        external_targets=diff.external_targets,
        manifest_ref_paths=diff.manifest_ref_paths,
        skip_repository_only=(
            not subpath
            and any(_is_repository_only(e.path) for e in entries)
            and not _repository_only_dirs_in_use(repo_dir, new_sha)
        ),
    )


def can_start_old_files(repo_dir: Path, old_sha: str, new_sha: str, subpath: str, diff: PluginDiff) -> bool:
    """Return whether this change may start or load a file that did not change itself.

    Which one is not worked out, because every wrong guess would hide a file from the reader. Only a change of plain
    prose cannot, and a new version number.
    """
    entries = [entry for entry in diff.entries if not _only_version_changed(repo_dir, old_sha, new_sha, entry)]
    reasons = _evaluate(repo_dir, old_sha, new_sha, subpath, diff, entries)
    if not all(isinstance(reason, (UnreadText, HeaderRemark)) for reason in reasons):
        return True
    for entry in entries:
        rel_path = entry.path[len(subpath) :].lstrip("/")
        name = posixpath.basename(rel_path).lower()
        if not subpath and _is_repository_only(rel_path):
            continue  # Checked above: no harness is led there.
        if not name.endswith(PROSE_EXTENSIONS) and name not in ALLOWED_EXTENSIONLESS_TEXT_FILES:
            return True
        # A new skill, command, agent or output style can come with old files that nothing used before.
        if entry.status == "A" and (name == "skill.md" or COMPONENT_DIRS & set(_same(rel_path).split("/")[:-1])):
            return True
        # A header can name hooks, tools and other files.
        old, new = (
            b"" if entry.status == gone else _header(_read_git_blob(repo_dir, commit, entry.path))
            for commit, gone in ((old_sha, "A"), (new_sha, "D"))
        )
        if old != new and entry.status != "D":  # Without its header, a text can lose a limit.
            return True
    return False


def _loads_what_it_names(rel_path: str) -> bool:
    """Return whether a harness starts or loads what this file names."""
    *folders, base = _same(rel_path).split("/")
    return (
        base in HOOK_AND_CONFIG_REF_FILENAMES | {"plugin.json", "marketplace.json", "gemini-extension.json"}
        or base.endswith(".mcp.json")
        or (base.endswith(".json") and "hooks" in folders)
    )


def _loaded_texts(obj: object) -> list[str]:
    """Return all texts of a JSON file but those that only tell something."""
    if isinstance(obj, dict):
        told = {
            key for key, value in obj.items()
            if key in TOLD_NOT_LOADED
            and (isinstance(value, str) or isinstance(value, list) and all(isinstance(item, str) for item in value))
        }
        return [text for key, value in obj.items() if key not in told for text in _loaded_texts(value)]
    if isinstance(obj, list):
        return [text for value in obj for text in _loaded_texts(value)]
    return [obj] if isinstance(obj, str) else []


def _names_inert_folder(path: str, raw: bytes, is_config: bool) -> list[str]:
    """Return what in a file starts or loads something from a folder for tests, examples or documentation."""
    # The search for the word alone is quick, and most lines do not have it.
    lines = [line for line in raw.decode("utf-8", "replace").splitlines() if INERT_FOLDER_RE.search(line)]
    if is_config:
        with contextlib.suppress(CatalogError, ValueError, RecursionError):
            # JSON can write any letter as a code, so its texts count and not its lines.
            texts = [WEB_ADDRESS_RE.sub("", text) for text in _loaded_texts(_load_json_no_dupes(raw, path))]
            return [text for text in texts if IN_INERT_FOLDER_RE.search(text) or INERT_FOLDER_RE.fullmatch(text.strip())]
        return [line for line in lines if IN_INERT_FOLDER_RE.search(line)]
    name = posixpath.basename(path).lower()
    if not name.endswith(PROSE_EXTENSIONS) and name not in ALLOWED_EXTENSIONLESS_TEXT_FILES:
        return [line for line in lines if not COMMENT_START_RE.match(line) and STARTS_FROM_INERT_FOLDER_RE.search(line)]
    found, field = [], ""
    for line in _header(raw).decode("utf-8", "replace").splitlines():
        if line[:1].strip() and ":" in line:
            field = line.split(":")[0].strip("\"' ").lower()
        if field not in TOLD_NOT_LOADED and IN_INERT_FOLDER_RE.search(line):
            found.append(line)
    return found


def starts_from_inert_folder(repo_dir: Path, old_sha: str, new_sha: str, subpath: str, diff: PluginDiff) -> list[str]:
    """Return a reason for each change that starts a file from a folder for tests, examples or documentation (D462).

    A person looks at it, always. Only plain ways to start a file are found here. The reader is told to look for all
    others, and its "unclear" makes the plugin wait just the same. The repository's own CI starts nothing on a user's
    machine, so it is left out.
    """
    reasons = []
    used = [_same(path) for path in diff.manifest_ref_paths]
    for entry in diff.entries:
        rel_path = entry.path[len(subpath) :].lstrip("/")
        if entry.status == "D" or entry.new_mode not in {"100644", "100755"}:
            continue
        if not subpath and (_is_repository_only(rel_path) or rel_path.startswith(".github/workflows/")):
            continue
        if any(map(INERT_FOLDER_RE.fullmatch, rel_path.split("/")[:-1])):
            if any(_is_within_subpath(_same(entry.path), path) for path in used):
                reasons.append(f"a manifest, hook or server setting uses a file for tests, examples or documentation: {entry.path}")
            continue
        is_config = _loads_what_it_names(rel_path) or (
            entry.path.lower().endswith(".json") and any(_is_within_subpath(_same(entry.path), path) for path in used)
        )
        old = b"" if entry.status == "A" else _read_git_blob(repo_dir, old_sha, entry.path)
        known = set(_names_inert_folder(entry.path, old, is_config))
        for text in _names_inert_folder(entry.path, _read_git_blob(repo_dir, new_sha, entry.path), is_config):
            if text not in known:
                shown = text_verdicts.quoted(text.strip())
                reasons.append(f"{entry.path} now starts something from a folder for tests, examples or documentation: {shown}")
                break
    return reasons


def inspect_plugin_diff(
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    subpath: str,
) -> list[str]:
    """Return every reason why this change must not merge unread."""
    try:
        diff = read_plugin_diff(repo_dir, old_sha, new_sha, subpath)
        diff_reasons = _evaluate(repo_dir, old_sha, new_sha, subpath, diff, diff.entries)
        inert = starts_from_inert_folder(repo_dir, old_sha, new_sha, subpath, diff) if diff_reasons else []
        return [*diff.unchecked, *inert, *diff_reasons]
    # Upstream JSON that is nested deeply enough raises RecursionError.
    except (CatalogError, subprocess.CalledProcessError, OSError, ValueError, RecursionError) as exc:
        return [f"diff guard failed closed: {exc}"]


def _crosscheck_manifest_text(apm_text: str) -> str:
    """Drop same-repo entries (`git: parent`, `./`, `../`) for standalone apm lock."""
    lines = apm_text.splitlines(keepends=True)
    out: list[str] = []
    in_deps = False
    deps_indent = -1
    deps_child_indent: int | None = None
    in_apm = False
    apm_indent = -1
    item_indent: int | None = None
    item_buf: list[str] = []

    def is_same_repo_item(buf: list[str]) -> bool:
        if not buf:
            return False
        first = buf[0].strip()[2:].strip()
        kv = re.match(r"^([A-Za-z_][\w-]*):(.*)$", first)
        if not kv:
            scalar = _strip_yaml_scalar(first)
            return scalar.startswith(("./", "../"))
        fields: dict[str, str] = {kv.group(1): _strip_yaml_scalar(kv.group(2))}
        for extra_line in buf[1:]:
            extra = extra_line.strip()
            if not extra or extra.startswith("#"):
                continue
            extra_kv = re.match(r"^([A-Za-z_][\w-]*):(.*)$", extra)
            if extra_kv:
                fields[extra_kv.group(1)] = _strip_yaml_scalar(extra_kv.group(2))
        if fields.get("git") == "parent":
            return True
        return "git" not in fields and fields.get("path", "").startswith(("./", "../"))

    def flush_item() -> None:
        nonlocal item_buf
        if item_buf and not is_same_repo_item(item_buf):
            out.extend(item_buf)
        item_buf = []

    for line in lines:
        stripped = line.strip()
        if not in_deps:
            out.append(line)
            if stripped == "dependencies:" and len(line) - len(line.lstrip(" ")) == 0:
                in_deps = True
                deps_indent = 0
            continue
        if not stripped or stripped.startswith("#"):
            if item_buf:
                item_buf.append(line)
            else:
                out.append(line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= deps_indent:
            flush_item()
            in_deps = False
            in_apm = False
            out.append(line)
            continue
        if not in_apm:
            if deps_child_indent is None:
                deps_child_indent = indent
            if indent == deps_child_indent and stripped == "apm:":
                in_apm = True
                apm_indent = indent
            out.append(line)
            continue
        if indent <= apm_indent:
            flush_item()
            in_apm = False
            out.append(line)
            continue
        if item_indent is None and stripped.startswith("- "):
            item_indent = indent
        if item_indent is not None and indent == item_indent and stripped.startswith("- "):
            flush_item()
            item_buf = [line]
            continue
        if item_buf:
            item_buf.append(line)
        else:
            out.append(line)
    flush_item()
    return "".join(out)


def _resolve_apm_bin() -> str | None:
    mise_bin = shutil.which("mise")
    if mise_bin:
        try:
            proc = subprocess.run(
                [mise_bin, "-C", str(ROOT), "which", "apm"],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            resolved = proc.stdout.strip()
            if proc.returncode == 0 and resolved:
                return resolved
        except (subprocess.TimeoutExpired, OSError):
            pass
    return shutil.which("apm")


def validate_apm_yaml(apm_text: str) -> None:
    """Validate `apm.yml` syntax and root structure with PyYAML (no dupes) and/or `apm targets --json`."""
    validated = False
    parsed = _load_yaml_no_dupes(apm_text, "apm.yml")
    if parsed is not None:
        if not isinstance(parsed, dict):
            raise CatalogError("invalid YAML in apm.yml: root document must be a mapping")
        validated = True

    apm_bin = _resolve_apm_bin()
    if apm_bin:
        with tempfile.TemporaryDirectory(prefix="catalog-apm-yaml-") as tmp:
            tmp_root = Path(tmp)
            tmp_home = tmp_root / "home"
            tmp_home.mkdir()
            (tmp_root / "apm.yml").write_text(apm_text, encoding="utf-8")
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"GH_TOKEN", "GITHUB_TOKEN"}
            }
            env.update(
                {
                    "HOME": str(tmp_home),
                    "XDG_CONFIG_HOME": str(tmp_home / ".config"),
                    "CLAUDE_CONFIG_DIR": str(tmp_home / ".claude"),
                    "NO_COLOR": "1",
                }
            )
            try:
                proc = subprocess.run(
                    [apm_bin, "targets", "--json"],
                    cwd=tmp_root,
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                raise CatalogError(f"failed to validate apm.yml via apm: {exc}") from None
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()[:1000]
                raise CatalogError(f"invalid YAML or schema in apm.yml:\n{detail}")
            try:
                targets_data = json.loads(proc.stdout)
            except ValueError as exc:
                raise CatalogError(f"apm targets --json returned invalid JSON: {exc}") from None
            if not isinstance(targets_data, list):
                raise CatalogError("apm targets --json returned unexpected non-list JSON")
            validated = True

    if not validated:
        raise CatalogError(
            "cannot validate YAML syntax: neither PyYAML nor 'apm' is available"
        )


def run_apm_crosscheck(apm_text: str) -> str:
    """Run `apm lock` + `apm outdated --format json` in an isolated temp dir."""
    apm_bin = _resolve_apm_bin()
    if not apm_bin:
        return "skipped (`apm` binary not found on PATH)"

    with tempfile.TemporaryDirectory(prefix="catalog-apm-xcheck-") as tmp:
        tmp_root = Path(tmp)
        tmp_home = tmp_root / "home"
        tmp_home.mkdir()
        proj = tmp_root / "catalog"
        proj.mkdir()
        (proj / "apm.yml").write_text(_crosscheck_manifest_text(apm_text), encoding="utf-8")

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"GH_TOKEN", "GITHUB_TOKEN"}
        }
        env.update(
            {
                "HOME": str(tmp_home),
                "XDG_CONFIG_HOME": str(tmp_home / ".config"),
                "CLAUDE_CONFIG_DIR": str(tmp_home / ".claude"),
                "NO_COLOR": "1",
            }
        )
        try:
            lock_proc = subprocess.run(
                [apm_bin, "lock"],
                cwd=proj,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=300,
            )
            if lock_proc.returncode != 0:
                detail = (lock_proc.stderr or lock_proc.stdout).strip()[:1000]
                return f"`apm lock` exited {lock_proc.returncode}:\n\n```\n{detail}\n```"

            outdated_proc = subprocess.run(
                [apm_bin, "outdated", "--format", "json"],
                cwd=proj,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return f"cross-check failed (informational only): {exc}"
        output = (outdated_proc.stdout or outdated_proc.stderr).strip()
        if len(output) > 4000:
            output = output[:4000] + "\n... (truncated)"
        return (
            f"`apm lock` exited 0; `apm outdated --format json` exited {outdated_proc.returncode}:\n\n"
            f"```json\n{output}\n```"
        )


def format_summary(
    outcomes: list[BumpOutcome],
    auto_merge: bool,
    apm_crosscheck: str | None,
) -> str:
    def inert(text: str | None) -> str:
        return text_verdicts.quoted(text or "", MAX_REASON_CHARS)

    lines = ["## Upstream catalog pin check", ""]
    for outcome in outcomes:
        s = outcome.source
        ref = outcome.resolved_ref.replace("`", "'")
        if outcome.status == "broken-subpath":
            lines.append(
                f"- **{s.name}** (`{s.repo}`, `{s.track}:{ref}`): "
                f"keeping `{outcome.old_sha[:7]}` — **broken upstream subpath** (healthy plugins still bump; auto-merge disabled for this PR): "
                f"{inert(outcome.error)}"
            )
        elif outcome.error:
            lines.append(f"- **{s.name}** (`{s.repo}`): ERROR — {inert(outcome.error)}")
        elif outcome.status == "unchanged":
            lines.append(
                f"- **{s.name}** (`{s.repo}`, `{s.track}:{ref}`): "
                f"`{outcome.old_sha[:7]}` (unchanged)"
            )
        elif outcome.status == "ahead-of-tag":
            lines.append(
                f"- **{s.name}** (`{s.repo}`, `tag:{ref}`): "
                f"keeping `{outcome.old_sha[:7]}` — ahead of latest tag "
                f"`{ref}` (`{outcome.new_sha[:7]}`); no downgrade"
            )
        elif outcome.status == "ahead-of-branch":
            lines.append(
                f"- **{s.name}** (`{s.repo}`, `branch:{ref}`): "
                f"keeping `{outcome.old_sha[:7]}` — ahead of branch "
                f"`{ref}` (`{outcome.new_sha[:7]}`); no downgrade"
            )
        else:
            compare = f"https://github.com/{s.repo}/compare/{outcome.old_sha}...{outcome.new_sha}"
            tag_info = f"`{s.track}:{ref}`"
            lines.append(
                f"- **{s.name}** (`{s.repo}`, {tag_info}): "
                f"[`{outcome.old_sha[:7]}...{outcome.new_sha[:7]}`]({compare})"
            )
            reading = outcome.reading
            if reading and reading.cleared:
                lines.append(f"  - The AI reader ({reading.by}) read every changed file and found nothing harmful.")
                if reading.notes:
                    lines.append("  - Odd, but harmless:")
                    lines += [f"    - {note}" for note in reading.notes[:MAX_REASONS_PER_PLUGIN]]
                    if len(reading.notes) > MAX_REASONS_PER_PLUGIN:
                        lines.append(f"    - ... and {len(reading.notes) - MAX_REASONS_PER_PLUGIN} more")
            if outcome.blocked_reasons:
                if reading and reading.harmful:
                    lines.append("  - **The AI reader found something harmful. The owner decides:**")
                else:
                    lines.append("  - **Not cleared by the AI reader. The lead looks at it:**")
                shown = outcome.blocked_reasons[:MAX_REASONS_PER_PLUGIN]
                # The reader's own reasons already quote what comes from outside.
                own = set(reading.reasons) if reading else set()
                for reason in shown:
                    lines.append(f"    - {reason if reason in own else inert(reason)}")
                omitted = len(outcome.blocked_reasons) - len(shown)
                if omitted > 0:
                    lines.append(
                        f"    - ... and {omitted} more reason(s) omitted (inspect full diff)"
                    )

    bumped = [o for o in outcomes if o.status == "bumped"]
    if bumped and not auto_merge:
        lines += [
            "",
            (
                "**Needs review:** auto-merge is off because neither the fail-closed diff guard "
                "nor the AI reader cleared every change, or because of an error."
            ),
        ]
    elif bumped and auto_merge:
        lines += [
            "",
            "All changes passed the fail-closed diff guard or the AI reader; auto-merge allowed.",
        ]

    if apm_crosscheck is not None:
        lines += [
            "",
            "## APM cross-check (informational only)",
            "",
            apm_crosscheck,
        ]
    body = "\n".join(lines) + "\n"
    if len(body) > MAX_SUMMARY_CHARS:
        notice = "\n\n... (summary truncated to stay within GitHub PR body limits; inspect workflow logs and compare links)\n"
        body = body[: MAX_SUMMARY_CHARS - len(notice)].rpartition("\n")[0].rstrip() + notice
    return body


def parse_local_catalog_deps(text: str) -> list[tuple[bool, str]]:
    """Return `(is_parent_git, raw_path)` for local same-repo dependencies in dependencies.apm."""
    lines = text.splitlines()
    in_deps = False
    deps_indent = -1
    deps_child_indent: int | None = None
    in_apm = False
    apm_indent = -1
    item_indent: int | None = None
    deps: list[tuple[bool, str]] = []
    current_block: dict[str, str] | None = None

    def flush_block() -> None:
        nonlocal current_block
        if current_block is None:
            return
        git_val = current_block.get("git")
        path_val = current_block.get("path")
        if git_val == "parent":
            if not path_val:
                raise CatalogError("apm.yml: 'git: parent' entry is missing 'path:'")
            deps.append((True, path_val))
        elif git_val is None and path_val is not None and path_val.startswith(("./", "../")):
            deps.append((False, path_val))
        current_block = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if "\t" in line[:indent]:
            raise CatalogError(f"apm.yml line {idx + 1}: tab indentation is not supported")
        if not in_deps:
            if indent == 0 and stripped == "dependencies:":
                in_deps = True
                deps_indent = indent
            continue
        if indent <= deps_indent:
            flush_block()
            break
        if not in_apm:
            if deps_child_indent is None:
                deps_child_indent = indent
            if indent == deps_child_indent and stripped == "apm:":
                in_apm = True
                apm_indent = indent
            continue
        if indent <= apm_indent:
            flush_block()
            in_apm = False
            continue
        if item_indent is None and stripped.startswith("- "):
            item_indent = indent
        if item_indent is not None and indent == item_indent and stripped.startswith("- "):
            flush_block()
            rest = stripped[2:].strip()
            kv_match = re.match(r"^([A-Za-z_][\w-]*):(.*)$", rest)
            if kv_match:
                current_block = {kv_match.group(1): _strip_yaml_scalar(kv_match.group(2))}
            else:
                val = _strip_yaml_scalar(rest)
                if val.startswith(("./", "../")):
                    deps.append((False, val))
            continue
        if current_block is not None and item_indent is not None and indent > item_indent:
            kv_match = re.match(r"^([A-Za-z_][\w-]*):(.*)$", stripped)
            if kv_match:
                current_block[kv_match.group(1)] = _strip_yaml_scalar(kv_match.group(2))
            continue
    flush_block()
    return deps


def validate_local_catalog_deps(apm_file: Path, apm_text: str) -> None:
    """Verify every same-repository catalog dependency exists as a non-symlink directory inside repo root."""
    apm_dir = apm_file.resolve().parent
    repo_root = apm_dir.parent if apm_dir.name == "catalog" else apm_dir
    for is_parent_git, raw_path in parse_local_catalog_deps(apm_text):
        cleaned = raw_path.strip()
        if cleaned.startswith("/") or "\\" in cleaned:
            raise CatalogError(f"invalid local catalog dependency path {raw_path!r}")
        if _has_parent_traversal_after_segment(cleaned):
            raise CatalogError(
                f"local catalog dependency uses ambiguous '..' traversal after path segment: {raw_path!r}"
            )
        base = repo_root if is_parent_git else apm_dir
        cur = base
        for part in cleaned.split("/"):
            if not part or part == ".":
                continue
            cur = cur / part
            if part == "..":
                try:
                    cur.resolve().relative_to(repo_root)
                except ValueError:
                    raise CatalogError(
                        f"local catalog dependency escapes repository root: {raw_path!r}"
                    ) from None
                continue
            if cur.is_symlink():
                raise CatalogError(
                    f"local catalog dependency traverses symlink: {raw_path!r} ({cur.name})"
                )
        resolved = cur.resolve()
        try:
            resolved.relative_to(repo_root)
        except ValueError:
            raise CatalogError(f"local catalog dependency escapes repository root: {raw_path!r}") from None
        if not resolved.exists():
            raise CatalogError(f"local catalog dependency does not exist: {raw_path!r}")
        if not resolved.is_dir():
            raise CatalogError(f"local catalog dependency is not a directory: {raw_path!r}")
        if cur.is_symlink():
            raise CatalogError(f"local catalog dependency must not be a symlink: {raw_path!r}")


def consult_reader(
    source: PluginSource,
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    blocked: list[str],
    texts_dir: Path | None,
    verdicts_dir: Path | None,
) -> tuple[list[str], text_verdicts.Reading | None]:
    """Return the reasons that still block after the AI reader, and what it said.

    It is shown every changed file, and the whole plugin if the change can start or load anything. A bump with a reason
    that it may not lift waits anyway, so it never sees that one.
    """
    if not blocked or not (texts_dir or verdicts_dir):
        return blocked, None
    if not all(isinstance(reason, ReaderMayLift) for reason in blocked):
        return blocked, None
    notes = [reason for reason in blocked if not isinstance(reason, (UnreadText, HeaderRemark))]
    try:
        diff = read_plugin_diff(repo_dir, old_sha, new_sha, source.path)
        files = [(e.path, e.status, e.old_mode, e.new_mode) for e in diff.entries]
        plugin_files = diff.plugin_files if can_start_old_files(repo_dir, old_sha, new_sha, source.path, diff) else []
        # The clone has no file contents, and Git would fetch them one by one.
        for i in range(0, len(plugin_files), 500):
            git("diff", "--numstat", EMPTY_TREE, new_sha, "--", *plugin_files[i : i + 500], cwd=repo_dir, text=False)
        requests = text_verdicts.build_requests(
            source.name, source.repo, repo_dir, old_sha, new_sha, files, notes, plugin_files
        )
    except (CatalogError, OSError, ValueError, RecursionError, subprocess.CalledProcessError) as exc:
        why = text_verdicts.quoted(str(exc)) if type(exc) is ValueError else type(exc).__name__
        return [f"AI reader: no verdict, the change cannot be shown to it: {why}", *blocked], None
    if texts_dir:
        texts_dir.mkdir(parents=True, exist_ok=True)
        for number, request in enumerate(requests, 1):
            kind = "files." if "kind" in request else ""
            target = texts_dir / f"{source.name}.{kind}{number}.json"
            target.write_text(json.dumps(request), encoding="utf-8")
    if not verdicts_dir:
        return blocked, None
    reading = text_verdicts.apply_verdicts(requests, verdicts_dir)
    return ([] if reading.cleared else [*reading.reasons, *blocked]), reading


def cmd_check(apm_file: Path, sources_file: Path) -> None:
    sources = load_catalog_sources(sources_file)
    apm_text = apm_file.read_text(encoding="utf-8")
    validate_apm_yaml(apm_text)
    entries = parse_apm_yml(apm_text)
    matched = match_catalog_entries(sources, entries)
    check_pins_can_merge_separately(entries)
    validate_local_catalog_deps(apm_file, apm_text)
    print(f"ok: {len(matched)} catalog plugins verified")


def cmd_local_skills(apm_file: Path) -> None:
    apm_text = apm_file.read_text(encoding="utf-8")
    for skill in parse_local_catalog_skills(apm_text):
        print(skill)


def cmd_pin(apm_file: Path, sources_file: Path, name: str, old_sha: str, new_sha: str) -> None:
    """Move one pin from exactly `old_sha` to exactly `new_sha`, the two commits that somebody compared."""
    original_text = apm_file.read_text(encoding="utf-8")
    matched = match_catalog_entries(load_catalog_sources(sources_file), parse_apm_yml(original_text))
    found = [(source, entry) for source, entry in matched if source.name == name]
    if not found:
        raise CatalogError(f"no plugin {name!r} in {sources_file}")
    source, entry = found[0]
    if entry.ref != old_sha:
        raise CatalogError(f"{name} is pinned to {entry.ref}, so a comparison that starts at {old_sha} does not cover it")
    if old_sha == new_sha or not SHA40_RE.match(new_sha):
        raise CatalogError(f"{name}: not another full commit SHA: {new_sha!r}")
    latest, label = resolve_plugin_ref(source)
    with tempfile.TemporaryDirectory(prefix="catalog-bump-git-") as tmp:
        repo_dir = _ensure_repo_commits({}, Path(tmp), source.repo, {old_sha, new_sha, latest})
        if git("cat-file", "-t", new_sha, cwd=repo_dir).stdout.strip() != "commit":
            raise CatalogError(f"{name}: {new_sha} is not a commit, perhaps an annotated tag")
        if not is_ancestor_commit(repo_dir, old_sha, new_sha):
            raise CatalogError(f"{name}: {new_sha} is not a descendant of the current pin")
        if not is_ancestor_commit(repo_dir, new_sha, latest):
            raise CatalogError(f"{name}: {new_sha} is not part of the tracked {source.track} {label}")
        subpath_err = verify_subpath_exists(repo_dir, new_sha, source.path)
        if subpath_err is not None:
            raise CatalogError(f"{name}: {subpath_err}")
    labels = {entry.ref_line_idx: label} if source.track == "tag" and new_sha == latest else {}
    updated = rewrite_apm_yml_refs(original_text, {entry.ref_line_idx: (old_sha, new_sha)}, labels)
    apm_file.write_text(updated, encoding="utf-8")
    print(f"ok: {name} pinned, https://github.com/{source.repo}/compare/{old_sha}...{new_sha}")


def write_groups(
    groups_dir: Path,
    original_text: str,
    updates: dict[int, tuple[str, str]],
    outcomes: list[BumpOutcome],
    line_by_name: dict[str, int],
    labels: dict[int, str],
    crosscheck: str | None,
) -> None:
    """Write one directory per pull request: `auto`, and `review-<plugin>` for every plugin.

    `auto` holds every bump that passed the diff guard. A bump that the guard
    blocked goes into the group of its own plugin. A group without a bump keeps
    the original catalog, which tells the publisher to close a stale pull request.
    A plugin that could not be looked up holds back nothing else. Nobody knows
    whether its pull request is stale, so its group, or an empty `auto`, is left out.
    """
    failed = {o.source.name for o in outcomes if o.error and o.status == "unchanged"}

    def write(name: str, title: str, members: list[BumpOutcome], auto: bool, note: str | None) -> None:
        group = groups_dir / name
        group.mkdir(parents=True)
        lines = [line_by_name[o.source.name] for o in members if o.status == "bumped"]
        text = rewrite_apm_yml_refs(original_text, {i: updates[i] for i in lines}, labels)
        (group / "apm.yml").write_text(text, encoding="utf-8")
        (group / "title").write_text(f"{title}\n", encoding="utf-8")
        (group / "auto-merge").write_text("true\n" if auto else "false\n", encoding="utf-8")
        (group / "summary.md").write_text(format_summary(members, auto, note), encoding="utf-8")

    passed = [o for o in outcomes if o.status == "bumped" and not o.blocked_reasons]
    if passed or not failed:
        write("auto", "fix(catalog): bump pinned plugins", passed, bool(passed), crosscheck)
    for outcome in outcomes:
        name = outcome.source.name
        if name in failed:
            continue
        members = [outcome] if outcome.status == "bumped" and outcome.blocked_reasons else []
        write(f"review-{name}", f"fix(catalog): bump {name}", members, False, crosscheck)


def cmd_update(
    apm_file: Path,
    sources_file: Path,
    dry_run: bool,
    summary_path: Path | None,
    auto_merge_flag: Path | None,
    title_file: Path | None,
    skip_apm_crosscheck: bool,
    base_sources_file: Path | None = None,
    groups_dir: Path | None = None,
    texts_dir: Path | None = None,
    verdicts_dir: Path | None = None,
) -> int:
    sources = load_catalog_sources(sources_file)
    old_names: set[str] | None = None
    if base_sources_file is not None:
        old_names = {s.name for s in load_catalog_sources(base_sources_file)}
    original_text = apm_file.read_text(encoding="utf-8")
    entries = parse_apm_yml(original_text)
    matched = match_catalog_entries(sources, entries)

    outcomes: list[BumpOutcome] = []
    updates: dict[int, tuple[str, str]] = {}
    labels: dict[int, str] = {}  # the tag of each updated pin
    any_error = False
    any_blocked = False

    with tempfile.TemporaryDirectory(prefix="catalog-bump-git-") as tmp:
        work_dir = Path(tmp)
        repo_cache: dict[str, Path] = {}
        for source, entry in matched:
            try:
                resolved_sha, ref_label = resolve_plugin_ref(source)
            except (CatalogError, subprocess.CalledProcessError, OSError, ValueError) as exc:
                any_error = True
                any_blocked = True
                outcomes.append(
                    BumpOutcome(
                        source=source,
                        old_sha=entry.ref,
                        new_sha=entry.ref,
                        resolved_ref=source.branch or "latest",
                        status="unchanged",
                        error=str(exc),
                    )
                )
                continue

            if resolved_sha == entry.ref:
                outcomes.append(
                    BumpOutcome(
                        source=source,
                        old_sha=entry.ref,
                        new_sha=resolved_sha,
                        resolved_ref=ref_label,
                        status="unchanged",
                    )
                )
                continue

            try:
                repo_dir = _ensure_repo_commits(
                    repo_cache, work_dir, source.repo, {entry.ref, resolved_sha}
                )
                is_downgrade = is_ancestor_commit(repo_dir, resolved_sha, entry.ref)
                if is_downgrade:
                    outcomes.append(
                        BumpOutcome(
                            source=source,
                            old_sha=entry.ref,
                            new_sha=resolved_sha,
                            resolved_ref=ref_label,
                            status="ahead-of-tag" if source.track == "tag" else "ahead-of-branch",
                        )
                    )
                    continue
                subpath_err = verify_subpath_exists(repo_dir, resolved_sha, source.path)
                if subpath_err is not None:
                    any_blocked = True
                    outcomes.append(
                        BumpOutcome(
                            source=source,
                            old_sha=entry.ref,
                            new_sha=entry.ref,
                            resolved_ref=ref_label,
                            status="broken-subpath",
                            blocked_reasons=(subpath_err,),
                            error=subpath_err,
                        )
                    )
                    continue
                if installed_folder_unchanged(repo_dir, entry.ref, resolved_sha, source.path):
                    # Moving the pin would cut a release that changes nothing on a machine.
                    outcomes.append(
                        BumpOutcome(
                            source=source,
                            old_sha=entry.ref,
                            new_sha=entry.ref,
                            resolved_ref=ref_label,
                            status="unchanged",
                        )
                    )
                    continue
                extra_blocks: list[str] = []
                if not is_ancestor_commit(repo_dir, entry.ref, resolved_sha):
                    kind = "diverged release or backport" if source.track == "tag" else "rewritten branch history"
                    # The diff compares both versions in full, whatever lies between them.
                    extra_blocks.append(
                        ReaderMayLift(
                            f"{source.track} {ref_label} ({resolved_sha[:7]}) is not a descendant of "
                            f"current pin {entry.ref[:7]} ({kind})"
                        )
                    )
                blocked = [
                    *extra_blocks,
                    *inspect_plugin_diff(repo_dir, entry.ref, resolved_sha, source.path),
                ]
                blocked, reading = consult_reader(
                    source, repo_dir, entry.ref, resolved_sha, blocked, texts_dir, verdicts_dir
                )
            except (CatalogError, subprocess.CalledProcessError, OSError, ValueError, RecursionError) as exc:
                any_error = True
                any_blocked = True
                outcomes.append(
                    BumpOutcome(
                        source=source,
                        old_sha=entry.ref,
                        new_sha=entry.ref,
                        resolved_ref=ref_label,
                        status="unchanged",
                        error=f"failed to fetch or verify upstream commits: {exc}",
                    )
                )
                continue

            if blocked:
                any_blocked = True
            updates[entry.ref_line_idx] = (entry.ref, resolved_sha)
            if source.track == "tag":
                labels[entry.ref_line_idx] = ref_label
            outcomes.append(
                BumpOutcome(
                    source=source,
                    old_sha=entry.ref,
                    new_sha=resolved_sha,
                    resolved_ref=ref_label,
                    status="bumped",
                    blocked_reasons=tuple(blocked),
                    reading=reading,
                )
            )

    updated_text = rewrite_apm_yml_refs(original_text, updates, labels)
    if not dry_run and updates and not any_error:
        apm_file.write_text(updated_text, encoding="utf-8")

    bumped_count = sum(1 for o in outcomes if o.status == "bumped")
    auto_merge = bumped_count > 0 and not any_blocked and not any_error
    names = {s.name for s in sources}
    if old_names is not None:
        title = classify_commit_title(old_names, names, bumped_count)
    else:
        title = "fix(catalog): bump pinned plugins" if bumped_count > 0 else ""

    crosscheck = None if (skip_apm_crosscheck or any_error) else run_apm_crosscheck(updated_text)
    if groups_dir:
        line_by_name = {source.name: entry.ref_line_idx for source, entry in matched}
        write_groups(groups_dir, original_text, updates, outcomes, line_by_name, labels, crosscheck)
    if summary_path:
        summary_path.write_text(format_summary(outcomes, auto_merge, crosscheck), encoding="utf-8")
    if auto_merge_flag:
        auto_merge_flag.write_text("true\n" if auto_merge else "false\n", encoding="utf-8")
    if title_file:
        title_file.write_text(f"{title}\n" if title else "", encoding="utf-8")

    broken_subpaths = [o for o in outcomes if o.status == "broken-subpath"]
    step_summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
    if broken_subpaths and step_summary_env:
        step_lines = ["", "### Broken catalog subpaths", ""]
        for outcome in broken_subpaths:
            sanitized = re.sub(r"(https?://)[^/@\s]+@", r"\1***@", outcome.error or "")
            step_lines.append(f"- `{outcome.source.name}` (`{outcome.source.repo}`): {sanitized}")
        with Path(step_summary_env).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(step_lines) + "\n")

    if any_error:
        for outcome in outcomes:
            if outcome.error:
                sanitized = re.sub(r"(https?://)[^/@\s]+@", r"\1***@", outcome.error)
                print(
                    f"error: {outcome.source.name} ({outcome.source.repo}): {sanitized}",
                    file=sys.stderr,
                )
        print("error: one or more upstream plugin lookups failed", file=sys.stderr)
        return 1
    if broken_subpaths:
        for outcome in broken_subpaths:
            sanitized = re.sub(r"(https?://)[^/@\s]+@", r"\1***@", outcome.error or "")
            print(
                f"error: {outcome.source.name} ({outcome.source.repo}): {sanitized}",
                file=sys.stderr,
            )
        print("error: one or more pinned catalog subpaths are missing upstream", file=sys.stderr)
        print(f"ok: checked {len(matched)} plugins, bumped {bumped_count}, auto-merge={str(auto_merge).lower()}")
        return 2
    print(f"ok: checked {len(matched)} plugins, bumped {bumped_count}, auto-merge={str(auto_merge).lower()}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check")
    check.add_argument("--apm-file", type=Path, default=APM_FILE)
    check.add_argument("--sources-file", type=Path, default=CATALOG_SOURCES_FILE)

    local_skills = sub.add_parser("local-skills")
    local_skills.add_argument("--apm-file", type=Path, default=APM_FILE)

    pin = sub.add_parser("pin", help="move one pin to exactly the commit that a person or their reader has compared")
    pin.add_argument("name")
    pin.add_argument("old_sha", help="must be the current pin")
    pin.add_argument("new_sha")
    pin.add_argument("--apm-file", type=Path, default=APM_FILE)
    pin.add_argument("--sources-file", type=Path, default=CATALOG_SOURCES_FILE)

    update = sub.add_parser("update")
    update.add_argument("--apm-file", type=Path, default=APM_FILE)
    update.add_argument("--sources-file", type=Path, default=CATALOG_SOURCES_FILE)
    update.add_argument("--dry-run", action="store_true")
    update.add_argument("--summary", type=Path)
    update.add_argument("--auto-merge-flag", type=Path)
    update.add_argument("--title-file", type=Path)
    update.add_argument("--base-sources", type=Path)
    update.add_argument(
        "--groups-dir",
        type=Path,
        help="write one directory per pull request here: auto, and review-<plugin> per plugin",
    )
    update.add_argument(
        "--texts-dir", type=Path, help="write the requests for the AI reader here, one or more per plugin that needs it"
    )
    update.add_argument(
        "--verdicts-dir", type=Path, help="let a bump through where the verdicts of the AI reader here clear all of it"
    )
    update.add_argument("--skip-apm-crosscheck", action="store_true")

    args = parser.parse_args()
    try:
        if args.command == "check":
            cmd_check(args.apm_file, args.sources_file)
            return 0
        if args.command == "local-skills":
            cmd_local_skills(args.apm_file)
            return 0
        if args.command == "pin":
            cmd_pin(args.apm_file, args.sources_file, args.name, args.old_sha, args.new_sha)
            return 0
        return cmd_update(
            apm_file=args.apm_file,
            sources_file=args.sources_file,
            dry_run=args.dry_run,
            summary_path=args.summary,
            auto_merge_flag=args.auto_merge_flag,
            title_file=args.title_file,
            skip_apm_crosscheck=args.skip_apm_crosscheck,
            base_sources_file=args.base_sources,
            groups_dir=args.groups_dir,
            texts_dir=args.texts_dir,
            verdicts_dir=args.verdicts_dir,
        )
    except (CatalogError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None)
        print(f"error: {exc}" + (f"\n{detail}" if detail else ""), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Validate `.releaserc.json` release scope rules and conventional commit classification.

Moved to an hk/doctor gate per verification-altitude rules because it checks the
repository's real `.releaserc.json` configuration.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASERC = ROOT / ".releaserc.json"
ALLOWED_SCOPES = frozenset({"catalog", "skills", "fleet-agents"})
EXPECTED_NEG_GLOB = "!(catalog|skills|fleet-agents)"


def check_releaserc(path: Path = RELEASERC) -> list[str]:
    errors: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"failed to parse {path.name}: {exc}"]
    if not isinstance(data, dict):
        return [f"{path.name} root must be a JSON object"]
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        return [f"{path.name} must contain a 'plugins' array"]

    analyzer_cfg = None
    for item in plugins:
        if isinstance(item, list) and len(item) == 2 and item[0] == "@semantic-release/commit-analyzer":
            analyzer_cfg = item[1]
            break
    if not isinstance(analyzer_cfg, dict):
        return [f"{path.name} is missing @semantic-release/commit-analyzer configuration"]

    parser_opts = analyzer_cfg.get("parserOpts")
    if not isinstance(parser_opts, dict) or not parser_opts.get("breakingHeaderPattern"):
        errors.append("commit-analyzer parserOpts must define breakingHeaderPattern")

    rules = analyzer_cfg.get("releaseRules")
    if not isinstance(rules, list) or not rules:
        errors.append("commit-analyzer must define non-empty releaseRules")
        return errors

    has_neg_glob = False
    has_null_scope = False
    covered: set[tuple[str, str]] = set()
    for rule in rules:
        if not isinstance(rule, dict):
            errors.append(f"releaseRule must be an object: {rule!r}")
            continue
        scope = rule.get("scope")
        release = rule.get("release")
        if release is False:
            if scope == EXPECTED_NEG_GLOB and "type" not in rule:
                has_neg_glob = True
            elif scope is None and "scope" in rule and "type" not in rule:
                has_null_scope = True
            else:
                # `{type: ..., release: false}` outranks positive rules in commit-analyzer.
                errors.append(f"unexpected release=false rule (may shadow scoped rules): {rule!r}")
            continue
        if scope not in ALLOWED_SCOPES:
            errors.append(f"releaseRule authorizes disallowed scope {scope!r}: {rule!r}")
            continue
        if rule.get("breaking") is True and release == "major":
            covered.add((scope, "breaking"))
        elif rule.get("type") == "feat" and release == "minor":
            covered.add((scope, "feat"))
        elif rule.get("type") in {"fix", "perf"} and release == "patch":
            covered.add((scope, rule["type"]))
        else:
            errors.append(f"unexpected releaseRule mapping: {rule!r}")

    for scope in sorted(ALLOWED_SCOPES):
        for kind in ("breaking", "feat", "fix", "perf"):
            if (scope, kind) not in covered:
                errors.append(f"missing releaseRule for scope={scope!r} kind={kind!r}")

    if not has_neg_glob:
        errors.append(f"missing negative-glob rule {{scope: {EXPECTED_NEG_GLOB!r}, release: false}}")
    if not has_null_scope:
        errors.append("missing unscoped block rule {scope: null, release: false}")
    return errors


def main() -> int:
    errors = check_releaserc()
    if errors:
        for err in errors:
            print(f"error: .releaserc.json: {err}", file=sys.stderr)
        return 1
    print("ok: .releaserc.json scopes and releaseRules verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())

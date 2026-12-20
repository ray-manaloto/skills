"""Pure-logic unit tests for gate script helpers (synthetic inputs only, zero network)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import apm_audit_gate as aag
import check_releaserc as cr


class ApmAuditGateHelperTests(unittest.TestCase):
    def test_parse_clean_json(self) -> None:
        raw = json.dumps(
            {
                "schema_version": 1,
                "passed": True,
                "checks": [
                    {"name": "lockfile-exists", "passed": True, "message": "ok"},
                    {"name": "drift", "passed": True, "message": "no drift"},
                ],
                "summary": {"total": 2, "passed": 2, "failed": 0},
            }
        )
        ok, failures, payload = aag._parse_and_check_audit(raw, 0)
        self.assertTrue(ok)
        self.assertEqual(failures, [])
        self.assertEqual(payload["summary"]["passed"], 2)

    def test_parse_leading_and_trailing_text_with_failures(self) -> None:
        raw = (
            "[>] Replaying install...\n"
            + json.dumps(
                {
                    "schema_version": 1,
                    "passed": False,
                    "checks": [
                        {"name": "lockfile-exists", "passed": True, "message": "ok"},
                        {"name": "content-integrity", "passed": False, "message": "hidden unicode"},
                    ],
                }
            )
            + "\n[x] content-integrity: hidden unicode\n[x] 1 of 2 check(s) failed\n"
        )
        ok, failures, payload = aag._parse_and_check_audit(raw, 1)
        self.assertFalse(ok)
        self.assertEqual(failures, ["content-integrity: hidden unicode"])
        self.assertIsInstance(payload, dict)

    def test_parse_malformed_json_and_nonzero_exit(self) -> None:
        ok, failures, _ = aag._parse_and_check_audit("{not valid json", 1)
        self.assertFalse(ok)
        self.assertIn("failed to parse", failures[0])

        clean = json.dumps({"passed": True, "checks": [{"name": "a", "passed": True, "message": "ok"}]})
        ok, failures, _ = aag._parse_and_check_audit(clean, 2)
        self.assertFalse(ok)
        self.assertIn("exited 2", failures[0])

    def test_rewrite_parent_deps_both_orders_quotes_comments_and_targets(self) -> None:
        text = (
            "dependencies:\n"
            "  apm:\n"
            "    - git: parent # same repo\n"
            "      path: skills/codeql\n"
            "      targets: [claude]\n"
            "    - path: \"skills/shipkit\"\n"
            "      git: 'parent'\n"
            "    - owner/remote#" + ("a" * 40) + "\n"
        )
        out = aag._rewrite_parent_deps_to_local(text)
        self.assertIn("    - path: ../skills/codeql\n      targets: [claude]\n", out)
        self.assertIn("    - path: ../skills/shipkit\n", out)
        self.assertNotIn("git: parent", out)
        self.assertNotIn("git: 'parent'", out)
        self.assertIn("owner/remote#", out)


class CheckReleasercHelperTests(unittest.TestCase):
    def _write_and_check(self, payload: object) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ".releaserc.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            return cr.check_releaserc(p)

    def _valid_config(self) -> dict:
        rules = []
        for scope in ("catalog", "skills", "fleet-agents"):
            rules.extend(
                [
                    {"breaking": True, "scope": scope, "release": "major"},
                    {"type": "feat", "scope": scope, "release": "minor"},
                    {"type": "fix", "scope": scope, "release": "patch"},
                    {"type": "perf", "scope": scope, "release": "patch"},
                ]
            )
        rules.extend(
            [
                {"scope": "!(catalog|skills|fleet-agents)", "release": False},
                {"scope": None, "release": False},
            ]
        )
        return {
            "plugins": [
                [
                    "@semantic-release/commit-analyzer",
                    {
                        "parserOpts": {"breakingHeaderPattern": "^(\\w*)(?:\\((.*)\\))?!: (.*)$"},
                        "releaseRules": rules,
                    },
                ]
            ]
        }

    def test_valid_rules_pass(self) -> None:
        self.assertEqual(self._write_and_check(self._valid_config()), [])

    def test_missing_negative_glob_fails(self) -> None:
        cfg = self._valid_config()
        rules = cfg["plugins"][0][1]["releaseRules"]
        cfg["plugins"][0][1]["releaseRules"] = [r for r in rules if r.get("scope") != "!(catalog|skills|fleet-agents)"]
        errors = self._write_and_check(cfg)
        self.assertTrue(any("negative-glob" in e for e in errors), errors)

    def test_shadowing_type_release_false_fails(self) -> None:
        cfg = self._valid_config()
        cfg["plugins"][0][1]["releaseRules"].append({"type": "fix", "release": False})
        errors = self._write_and_check(cfg)
        self.assertTrue(any("shadow" in e for e in errors), errors)

    def test_disallowed_scope_fails(self) -> None:
        cfg = self._valid_config()
        cfg["plugins"][0][1]["releaseRules"].append({"type": "feat", "scope": "docs", "release": "minor"})
        errors = self._write_and_check(cfg)
        self.assertTrue(any("disallowed scope" in e for e in errors), errors)

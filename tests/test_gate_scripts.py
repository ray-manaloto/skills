"""Pure-logic unit tests for gate script helpers (synthetic inputs only, zero network)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import apm_audit_gate as aag
import check_releaserc as cr


class ApmAuditGateHelperTests(unittest.TestCase):
    def test_sanitized_env_isolates_apm_git_and_xdg(self) -> None:
        fake_home = Path("/tmp/fake-apm-home")
        polluted = {
            **os.environ,
            "APM_HOME": "/real/apm",
            "CLAUDE_CONFIG_DIR": "/real/claude",
            "ANTIGRAVITY_GEMINI_DIR": "/real/agy",
            "CODEX_HOME": "/real/codex",
            "XDG_CONFIG_HOME": "/real/xdg-cfg",
            "XDG_DATA_HOME": "/real/xdg-data",
            "XDG_CACHE_HOME": "/real/xdg-cache",
            "XDG_STATE_HOME": "/real/xdg-state",
            "GIT_CONFIG_SYSTEM": "/real/gitconfig",
            "GIT_DIR": "/real/.git",
            "GH_TOKEN": "not-" + "a-real-token",
            "GITHUB_TOKEN": "not-" + "a-real-token",
        }
        with mock.patch.dict(os.environ, polluted, clear=True):
            env = aag._sanitized_env(fake_home)
        self.assertEqual(env["HOME"], str(fake_home))
        self.assertEqual(env["APM_HOME"], str(fake_home / ".apm"))
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        for key in (
            "CLAUDE_CONFIG_DIR",
            "ANTIGRAVITY_GEMINI_DIR",
            "CODEX_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "GIT_CONFIG_SYSTEM",
            "GIT_DIR",
            "GH_TOKEN",
            "GITHUB_TOKEN",
        ):
            self.assertNotIn(key, env)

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

    def test_parse_leading_brace_and_trailing_text_with_scrubbed_failure(self) -> None:
        fake_cred = "user" + ":" + "secret"
        raw = (
            "[>] Replaying {cache-only}...\n"
            + json.dumps(
                {
                    "schema_version": 1,
                    "passed": False,
                    "checks": [
                        {"name": "lockfile-exists", "passed": True, "message": "ok"},
                        {
                            "name": "content-integrity",
                            "passed": False,
                            "message": f"bad url https://{fake_cred}@example.invalid/repo.git",
                        },
                    ],
                }
            )
            + "\n[x] content-integrity: failed\n[x] 1 of 2 check(s) failed\n"
        )
        ok, failures, payload = aag._parse_and_check_audit(raw, 1)
        self.assertFalse(ok)
        self.assertEqual(failures, ["content-integrity: bad url https://***@example.invalid/repo.git"])
        self.assertNotIn(fake_cred, failures[0])
        self.assertIsInstance(payload, dict)

    def test_parse_rejects_empty_checks_malformed_json_and_nonzero_exit(self) -> None:
        empty = json.dumps({"passed": True, "checks": [], "summary": {"total": 0, "passed": 0, "failed": 0}})
        ok, failures, _ = aag._parse_and_check_audit(empty, 0)
        self.assertFalse(ok)
        self.assertIn("non-empty 'checks'", failures[0])

        ok, failures, _ = aag._parse_and_check_audit("{not valid json", 1)
        self.assertFalse(ok)
        self.assertIn("failed to parse", failures[0])

        clean = json.dumps({"passed": True, "checks": [{"name": "a", "passed": True, "message": "ok"}]})
        ok, failures, _ = aag._parse_and_check_audit(clean, 2)
        self.assertFalse(ok)
        self.assertIn("exited 2", failures[0])

    def test_rewrite_parent_deps_scoped_orders_quotes_comments_dot_slash_and_targets(self) -> None:
        text = (
            "dependencies:\n"
            "  apm:\n"
            "    - git: parent # same repo\n"
            "      path: skills/codeql\n"
            "      targets: [claude]\n"
            "    - path: \"./skills/shipkit\"\n"
            "      git: 'parent'\n"
            "    - owner/remote#" + ("a" * 40) + "\n"
            "  mcp:\n"
            "    - git: parent\n"
            "      path: skills/not-apm\n"
        )
        out = aag._rewrite_parent_deps_to_local(text)
        self.assertIn('    - path: "../skills/codeql"\n      targets: [claude]\n', out)
        self.assertIn('    - path: "../skills/shipkit"\n', out)
        self.assertIn("owner/remote#", out)
        # Non-apm section and nested keys deeper than item_indent + 2 must be left untouched.
        self.assertIn("  mcp:\n    - git: parent\n      path: skills/not-apm\n", out)

    def test_snapshot_rejects_symlinked_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "repo"
            cat = root / "catalog"
            cat.mkdir(parents=True)
            outside = tmp_path / "outside.yml"
            outside.write_text("sentinel: untouched\n", encoding="utf-8")
            (cat / "apm.yml").symlink_to(outside)
            with self.assertRaises(ValueError):
                aag._snapshot_catalog_repo(root, cat, tmp_path / "snap")
            self.assertEqual(outside.read_text(encoding="utf-8"), "sentinel: untouched\n")

    def test_gate_home_has_no_symlink_in_its_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp).resolve() / "real"
            real.mkdir()
            link = real.parent / "link"
            link.symlink_to(real)
            stopped = subprocess.CompletedProcess([], 1, "", "stop here")
            with (
                mock.patch.object(tempfile, "tempdir", str(link)),
                mock.patch.object(aag.shutil, "which", return_value="apm"),
                mock.patch.object(aag.subprocess, "run", return_value=stopped) as run,
                mock.patch("sys.stderr"),
            ):
                self.assertEqual(aag.run_gate(ROOT, ROOT / "catalog-live", ["claude"]), 1)
            self.assertTrue(run.call_args.kwargs["env"]["HOME"].startswith(f"{real}/"))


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

    def test_extra_predicates_and_shadowing_rules_fail(self) -> None:
        cfg = self._valid_config()
        for rule in cfg["plugins"][0][1]["releaseRules"]:
            if rule.get("scope") is None:
                rule["breaking"] = True
            elif rule.get("scope") == "catalog" and rule.get("type") == "feat":
                rule["subject"] = "never"
        cfg["plugins"][0][1]["releaseRules"].append({"type": "fix", "release": False})
        errors = self._write_and_check(cfg)
        self.assertTrue(any("weak" in e or "shadow" in e for e in errors), errors)
        self.assertTrue(any("unexpected releaseRule mapping" in e for e in errors), errors)

    def test_disallowed_scope_fails(self) -> None:
        cfg = self._valid_config()
        cfg["plugins"][0][1]["releaseRules"].append({"type": "feat", "scope": "docs", "release": "minor"})
        errors = self._write_and_check(cfg)
        self.assertTrue(any("disallowed scope" in e for e in errors), errors)

    def test_extends_preset_duplicate_bare_and_bad_pattern_fail(self) -> None:
        cfg = self._valid_config()
        cfg["extends"] = "semantic-release-monorepo"
        self.assertTrue(any("extends" in e for e in self._write_and_check(cfg)))

        cfg = self._valid_config()
        cfg["plugins"][0][1]["preset"] = "conventionalcommits"
        self.assertTrue(any("preset" in e for e in self._write_and_check(cfg)))

        cfg = self._valid_config()
        cfg["plugins"][0][1]["parserOpts"]["breakingHeaderPattern"] = "bad-pattern"
        self.assertTrue(any("parserOpts" in e for e in self._write_and_check(cfg)))

        cfg = self._valid_config()
        cfg["plugins"][0][1]["parserOpts"]["noteKeywords"] = ["CUSTOM"]
        self.assertTrue(any("parserOpts" in e for e in self._write_and_check(cfg)))

        cfg = self._valid_config()
        cfg["preset"] = "conventionalcommits"
        self.assertTrue(any("top-level key" in e for e in self._write_and_check(cfg)))

        cfg = self._valid_config()
        cfg["plugins"].append("@semantic-release/commit-analyzer")
        self.assertTrue(any("exactly one" in e for e in self._write_and_check(cfg)))

        cfg = self._valid_config()
        cfg["plugins"] = ["@semantic-release/commit-analyzer"]
        self.assertTrue(any("tuple" in e for e in self._write_and_check(cfg)))

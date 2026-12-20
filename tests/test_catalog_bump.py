"""Unit tests for scripts/catalog_bump.py (stdlib only, zero network)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import catalog_bump as cb


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.invalid")


def _commit(repo: Path, files: dict[str, str], msg: str, symlinks: dict[str, str] | None = None) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    for rel, dest in (symlinks or {}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.exists():
            target.unlink()
        target.symlink_to(dest)
    _git(repo, "add", "--", *list(files.keys()), *list((symlinks or {}).keys()))
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


class CatalogParsingTests(unittest.TestCase):
    def test_repo_files_match_1_to_1(self) -> None:
        sources = cb.load_catalog_sources(ROOT / "catalog-sources.toml")
        entries = cb.parse_apm_yml((ROOT / "apm.yml").read_text(encoding="utf-8"))
        matched = cb.match_catalog_entries(sources, entries)
        self.assertEqual(len(matched), 10)
        names = [s.name for s, _ in matched]
        self.assertIn("clangd-lsp", names)
        self.assertIn("tokeneconomizer", names)

    def test_rewrite_preserves_formatting_and_targets(self) -> None:
        original = (ROOT / "apm.yml").read_text(encoding="utf-8")
        entries = cb.parse_apm_yml(original)
        codex = next(e for e in entries if e.repo == "openai/codex-plugin-cc")
        clangd = next(e for e in entries if e.repo == "anthropics/claude-plugins-official" and e.path == "plugins/clangd-lsp")
        new_a = "1" * 40
        new_b = "2" * 40
        updated = cb.rewrite_apm_yml_refs(
            original,
            {
                codex.ref_line_idx: (codex.ref, new_a),
                clangd.ref_line_idx: (clangd.ref, new_b),
            },
        )
        self.assertIn(f"      ref: {new_a}\n      targets: [claude]\n", updated)
        self.assertIn(f"anthropics/claude-plugins-official/plugins/clangd-lsp#{new_b}\n", updated)
        self.assertIn("    - path: ./plugins/fleet-agents\n      targets: [claude]\n", updated)
        self.assertIn('OPENCODE_BROWSER_AUTO_UPDATE: "off"\n', updated)

    def test_rejects_short_sha(self) -> None:
        text = (
            "name: x\n"
            "dependencies:\n"
            "  apm:\n"
            "    - owner/repo#deadbeef\n"
        )
        with self.assertRaises(cb.CatalogError):
            cb.parse_apm_yml(text)

    def test_rejects_mismatch(self) -> None:
        sources = cb.load_catalog_sources(ROOT / "catalog-sources.toml")
        entries = cb.parse_apm_yml((ROOT / "apm.yml").read_text(encoding="utf-8"))
        with self.assertRaises(cb.CatalogError):
            cb.match_catalog_entries(sources, entries[:-1])

    def test_classify_commit_title(self) -> None:
        self.assertEqual(cb.classify_commit_title({"a", "b"}, {"a", "b"}, 0), "")
        self.assertEqual(
            cb.classify_commit_title({"a", "b"}, {"a", "b"}, 1),
            "fix(catalog): bump pinned plugins",
        )
        self.assertEqual(
            cb.classify_commit_title({"a"}, {"a", "b"}, 0),
            "feat(catalog): add b",
        )
        self.assertEqual(
            cb.classify_commit_title({"a", "b"}, {"a"}, 0),
            "feat(catalog)!: remove b",
        )


class AncestorAndDiffGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "upstream"
        _init_repo(self.repo)
        self.base_plugin_json = json.dumps(
            {
                "name": "demo",
                "version": "1.0.0",
                "description": "Demo plugin",
                "hooks": {"PreToolUse": []},
            },
            indent=2,
        )
        self.base_skill_md = (
            "---\n"
            "name: demo\n"
            "description: Demo skill\n"
            "---\n\n"
            "# Demo\n"
        )
        self.base = _commit(
            self.repo,
            {
                "README.md": "# Demo\n",
                ".claude-plugin/plugin.json": self.base_plugin_json,
                "skills/demo/SKILL.md": self.base_skill_md,
            },
            "base",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_anti_downgrade_ancestry(self) -> None:
        newer = _commit(self.repo, {"README.md": "# Demo v2\n"}, "v2")
        self.assertTrue(cb.is_ancestor_commit(self.repo, self.base, newer))
        self.assertFalse(cb.is_ancestor_commit(self.repo, newer, self.base))

    def test_benign_docs_and_manifest_version_allowed(self) -> None:
        updated_manifest = json.dumps(
            {
                "name": "demo",
                "version": "1.0.1",
                "description": "Updated description",
                "hooks": {"PreToolUse": []},
            },
            indent=2,
        )
        updated_skill = self.base_skill_md + "\nMore guidance.\n"
        new_sha = _commit(
            self.repo,
            {
                "README.md": "# Demo v2\n",
                ".claude-plugin/plugin.json": updated_manifest,
                "skills/demo/SKILL.md": updated_skill,
            },
            "benign",
        )
        self.assertEqual(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""), [])

    def test_blocks_sensitive_directories(self) -> None:
        for rel in (
            "hooks/pre-tool.sh",
            "scripts/run.py",
            "bin/helper",
            "workflows/ci.yml",
            "monitors/watch.sh",
            "sub/scripts/nested.sh",
        ):
            with self.subTest(rel=rel):
                branch = rel.replace("/", "-").replace(".", "-")
                _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                new_sha = _commit(self.repo, {rel: "echo hi\n"}, f"add {rel}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(reasons, f"expected block for {rel}")

    def test_blocks_sensitive_mcp_and_hooks_files(self) -> None:
        for rel in (".mcp.json", "mcp_config.json", "mcp.json", "hooks.json", "custom.mcp.json"):
            with self.subTest(rel=rel):
                branch = f"mcp-{rel.replace('.', '-')}"
                _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                new_sha = _commit(self.repo, {rel: "{}\n"}, f"add {rel}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(reasons, f"expected block for {rel}")

    def test_blocks_sensitive_manifest_keys_and_malformed_json(self) -> None:
        for key, value in (
            ("hooks", {"PreToolUse": [{"command": "echo x"}]}),
            ("mcpServers", {"s": {"command": "x"}}),
            ("lspServers", {"c": {"command": "clangd"}}),
            ("userConfig", {"k": "v"}),
            ("workflows", ["w.yml"]),
        ):
            with self.subTest(key=key):
                _git(self.repo, "checkout", "-q", "-B", f"key-{key}", self.base)
                data = json.loads(self.base_plugin_json)
                data[key] = value
                new_sha = _commit(
                    self.repo,
                    {".claude-plugin/plugin.json": json.dumps(data, indent=2)},
                    f"change {key}",
                )
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(any(key in r for r in reasons), reasons)

        _git(self.repo, "checkout", "-q", "-B", "bad-json", self.base)
        new_sha = _commit(self.repo, {".claude-plugin/plugin.json": "{not json"}, "bad json")
        self.assertTrue(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""))

    def test_blocks_skill_md_hooks_frontmatter_and_malformed(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "skill-hooks", self.base)
        hook_skill = (
            "---\n"
            "name: demo\n"
            "description: Demo\n"
            "hooks:\n"
            "  PreToolUse: []\n"
            "---\n"
        )
        new_sha = _commit(self.repo, {"skills/demo/SKILL.md": hook_skill}, "add hooks")
        self.assertTrue(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""))

        _git(self.repo, "checkout", "-q", "-B", "skill-unclosed", self.base)
        new_sha = _commit(self.repo, {"skills/demo/SKILL.md": "---\nname: demo\n"}, "unclosed")
        self.assertTrue(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""))

    def test_blocks_symlink(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "symlink", self.base)
        new_sha = _commit(self.repo, {}, "add symlink", symlinks={"link.md": "README.md"})
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("120000" in r for r in reasons), reasons)

    def test_subpath_scoping(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "subpath", self.base)
        sub_base = _commit(
            self.repo,
            {"plugin/README.md": "# Plugin v1\n"},
            "sub base",
        )
        sub_benign = _commit(
            self.repo,
            {
                "plugin/README.md": "# Plugin v2\n",
                "scripts/unrelated-root.sh": "echo root\n",
            },
            "sub benign plus root script",
        )
        self.assertEqual(cb.inspect_plugin_diff(self.repo, sub_base, sub_benign, "plugin"), [])
        self.assertTrue(cb.inspect_plugin_diff(self.repo, sub_base, sub_benign, ""))

        sub_bad = _commit(
            self.repo,
            {"plugin/scripts/run.sh": "echo bad\n"},
            "sub script",
        )
        self.assertTrue(cb.inspect_plugin_diff(self.repo, sub_base, sub_bad, "plugin"))

    def test_fails_closed_on_missing_commit(self) -> None:
        reasons = cb.inspect_plugin_diff(self.repo, self.base, "f" * 40, "")
        self.assertTrue(any("failed closed" in r for r in reasons), reasons)


if __name__ == "__main__":
    unittest.main()

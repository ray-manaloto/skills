"""Unit tests for scripts/catalog_bump.py (stdlib only, zero network)."""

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


def _commit_index_blob(repo: Path, parent: str, rel_path: str, content: str, msg: str, mode: str = "100644") -> str:
    """Create a commit adding/updating a blob directly via the git index (case-safe)."""
    with tempfile.TemporaryDirectory() as tmp_idx:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp_idx) / "index")}
        subprocess.run(
            ["git", "read-tree", parent],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=repo,
            input=content,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-index", "--add", "--cacheinfo", f"{mode},{oid},{rel_path}"],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        tree = subprocess.run(
            ["git", "write-tree"],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return subprocess.run(
            ["git", "commit-tree", tree, "-p", parent, "-m", msg],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()


class CatalogParsingTests(unittest.TestCase):
    def test_repo_files_match_1_to_1(self) -> None:
        sources = cb.load_catalog_sources(ROOT / "catalog-sources.toml")
        entries = cb.parse_apm_yml((ROOT / "catalog" / "apm.yml").read_text(encoding="utf-8"))
        matched = cb.match_catalog_entries(sources, entries)
        self.assertEqual(len(matched), 10)
        by_name = {s.name: s for s, _ in matched}
        self.assertIn("clangd-lsp", by_name)
        self.assertEqual((by_name["tokeneconomizer"].track, by_name["tokeneconomizer"].branch), ("branch", "main"))

    def test_crosscheck_strips_same_repo_deps(self) -> None:
        text = (ROOT / "catalog" / "apm.yml").read_text(encoding="utf-8")
        stripped = cb._crosscheck_manifest_text(text)
        self.assertNotIn("git: parent", stripped)
        self.assertNotIn("plugins/fleet-agents", stripped)
        self.assertIn("openai/codex-plugin-cc", stripped)
        self.assertIn("OPENCODE_BROWSER_AUTO_UPDATE", stripped)

        reordered = (
            "name: demo\n"
            "dependencies:\n"
            "  apm:\n"
            "    - path: skills/codeql\n"
            "      git: parent\n"
            "    - targets: [claude]\n"
            "      path: ../plugins/fleet-agents\n"
            "    - './local-skill'\n"
            "    - \"../sibling-skill\"\n"
            f"    - owner/remote#{'a' * 40}\n"
        )
        reordered_out = cb._crosscheck_manifest_text(reordered)
        self.assertNotIn("skills/codeql", reordered_out)
        self.assertNotIn("plugins/fleet-agents", reordered_out)
        self.assertNotIn("local-skill", reordered_out)
        self.assertNotIn("sibling-skill", reordered_out)
        self.assertIn("owner/remote#", reordered_out)

    def test_rewrite_preserves_formatting_and_targets(self) -> None:
        original = (ROOT / "catalog" / "apm.yml").read_text(encoding="utf-8")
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
        self.assertIn("    - git: parent\n      path: skills/codeql\n", updated)
        self.assertIn("    - git: parent\n      path: skills/shipkit\n", updated)
        self.assertIn("    - path: ../plugins/fleet-agents\n      targets: [claude]\n", updated)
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
        entries = cb.parse_apm_yml((ROOT / "catalog" / "apm.yml").read_text(encoding="utf-8"))
        with self.assertRaises(cb.CatalogError):
            cb.match_catalog_entries(sources, entries[:-1])

    def test_ignores_nested_apm_key_under_mcp(self) -> None:
        text = (
            "name: x\n"
            "dependencies:\n"
            "  mcp:\n"
            "    - name: demo\n"
            "      apm:\n"
            "        - ignored/repo#123\n"
            "  apm:\n"
            f"    - owner/repo#{'a' * 40}\n"
        )
        entries = cb.parse_apm_yml(text)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].repo, "owner/repo")

    def test_parse_diff_raw_z_rejects_malformed(self) -> None:
        with self.assertRaises(cb.CatalogError):
            cb.parse_diff_raw_z(b":100644 100644 abc def M\x00")
        with self.assertRaises(cb.CatalogError):
            cb.parse_diff_raw_z(b"badmeta\x00file.md\x00")

    def test_resolve_plugin_ref_peels_annotated_tag(self) -> None:
        sha_tag = "1" * 40
        sha_commit = "2" * 40
        source = cb.PluginSource(name="demo", repo="owner/demo", path="", track="tag")
        with (
            mock.patch.object(cb, "_github_latest_release_tag", return_value="v1.0.0"),
            mock.patch.object(
                cb,
                "git",
                return_value=subprocess.CompletedProcess(
                    ["git"],
                    0,
                    stdout=f"{sha_tag}\trefs/tags/v1.0.0\n{sha_commit}\trefs/tags/v1.0.0^{{}}\n",
                    stderr="",
                ),
            ),
        ):
            sha, label = cb.resolve_plugin_ref(source)
        self.assertEqual((sha, label), (sha_commit, "v1.0.0"))

    def test_resolve_plugin_ref_rejects_mismatched_branch_ref(self) -> None:
        sha = "3" * 40
        source = cb.PluginSource(name="demo", repo="owner/demo", path="", track="branch", branch="main")
        with (
            mock.patch.object(
                cb,
                "git",
                return_value=subprocess.CompletedProcess(
                    ["git"],
                    0,
                    stdout=f"{sha}\trefs/heads/other/main\n",
                    stderr="",
                ),
            ),
            self.assertRaises(cb.CatalogError),
        ):
            cb.resolve_plugin_ref(source)

    def test_run_apm_crosscheck_strips_tokens_and_catches_timeout(self) -> None:
        seen_envs: list[dict[str, str]] = []

        def fake_run(*args, **kwargs):
            seen_envs.append(dict(kwargs.get("env", {})))
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=300)

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok-a", "GITHUB_TOKEN": "tok-b"}),
            mock.patch.object(cb, "_resolve_apm_bin", return_value="/usr/bin/apm"),
            mock.patch.object(cb.subprocess, "run", side_effect=fake_run),
        ):
            msg = cb.run_apm_crosscheck("name: test\n")
        self.assertIn("cross-check failed", msg)
        self.assertEqual(len(seen_envs), 1)
        self.assertNotIn("GH_TOKEN", seen_envs[0])
        self.assertNotIn("GITHUB_TOKEN", seen_envs[0])

    def test_cmd_update_fetch_failure_leaves_apm_yml_unchanged(self) -> None:
        old_a = "a" * 40
        new_a = "b" * 40
        old_b = "c" * 40
        new_b = "d" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            original = (
                "name: demo\n"
                "dependencies:\n"
                "  apm:\n"
                f"    - owner/good#{old_a}\n"
                f"    - owner/bad#{old_b}\n"
            )
            apm_file.write_text(original, encoding="utf-8")
            sources_file.write_text(
                '[[plugin]]\nname = "good"\nrepo = "owner/good"\ntrack = "tag"\n\n'
                '[[plugin]]\nname = "bad"\nrepo = "owner/bad"\ntrack = "tag"\n',
                encoding="utf-8",
            )

            def fake_resolve(source):
                if source.name == "good":
                    return (new_a, "v2.0.0")
                return (new_b, "v2.0.0")

            def fake_ensure(_cache, _work, repo, _shas):
                if repo == "owner/good":
                    return tmp_path
                raise subprocess.CalledProcessError(128, ["git", "fetch"], stderr="boom")

            with (
                mock.patch.object(cb, "resolve_plugin_ref", side_effect=fake_resolve),
                mock.patch.object(cb, "_ensure_repo_commits", side_effect=fake_ensure),
                mock.patch.object(cb, "is_ancestor_commit", side_effect=[False, True]),
                mock.patch.object(cb, "inspect_plugin_diff", return_value=[]),
                mock.patch.object(cb, "run_apm_crosscheck") as mock_xcheck,
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=False,
                    summary_path=None,
                    auto_merge_flag=None,
                    title_file=None,
                    skip_apm_crosscheck=False,
                )
            self.assertEqual(rc, 1)
            self.assertEqual(apm_file.read_text(encoding="utf-8"), original)
            mock_xcheck.assert_not_called()

    def test_cmd_update_diverged_tag_blocks_auto_merge(self) -> None:
        old_sha = "a" * 40
        new_sha = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            am_file = tmp_path / "am"
            summary_file = tmp_path / "summary.md"
            apm_file.write_text(
                f"name: demo\ndependencies:\n  apm:\n    - owner/demo#{old_sha}\n",
                encoding="utf-8",
            )
            sources_file.write_text(
                '[[plugin]]\nname = "demo"\nrepo = "owner/demo"\ntrack = "tag"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(new_sha, "v1.2.9")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=tmp_path),
                mock.patch.object(cb, "is_ancestor_commit", return_value=False),
                mock.patch.object(cb, "inspect_plugin_diff", return_value=[]),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=True,
                    summary_path=summary_file,
                    auto_merge_flag=am_file,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(am_file.read_text(encoding="utf-8").strip(), "false")
            self.assertIn("not a descendant", summary_file.read_text(encoding="utf-8"))

    def test_cmd_update_branch_downgrade_skipped(self) -> None:
        old_sha = "a" * 40
        new_sha = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            summary_file = tmp_path / "summary.md"
            original = f"name: demo\ndependencies:\n  apm:\n    - owner/demo#{old_sha}\n"
            apm_file.write_text(original, encoding="utf-8")
            sources_file.write_text(
                '[[plugin]]\nname = "demo"\nrepo = "owner/demo"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(new_sha, "main")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=tmp_path),
                mock.patch.object(cb, "is_ancestor_commit", return_value=True),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=False,
                    summary_path=summary_file,
                    auto_merge_flag=None,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(apm_file.read_text(encoding="utf-8"), original)
            self.assertIn("ahead of branch", summary_file.read_text(encoding="utf-8"))

    def test_cmd_update_diverged_branch_blocks_auto_merge(self) -> None:
        old_sha = "a" * 40
        new_sha = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            am_file = tmp_path / "am"
            summary_file = tmp_path / "summary.md"
            apm_file.write_text(
                f"name: demo\ndependencies:\n  apm:\n    - owner/demo#{old_sha}\n",
                encoding="utf-8",
            )
            sources_file.write_text(
                '[[plugin]]\nname = "demo"\nrepo = "owner/demo"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(new_sha, "main")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=tmp_path),
                mock.patch.object(cb, "is_ancestor_commit", return_value=False),
                mock.patch.object(cb, "inspect_plugin_diff", return_value=[]),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=True,
                    summary_path=summary_file,
                    auto_merge_flag=am_file,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(am_file.read_text(encoding="utf-8").strip(), "false")
            self.assertIn("rewritten branch history", summary_file.read_text(encoding="utf-8"))

    def test_cmd_update_base_sources_classifies_added_plugin(self) -> None:
        old_sha = "a" * 40
        new_sha = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            base_sources = tmp_path / "base-sources.toml"
            sources_file = tmp_path / "catalog-sources.toml"
            title_file = tmp_path / "title"
            apm_file.write_text(
                f"name: demo\ndependencies:\n  apm:\n    - owner/a#{old_sha}\n    - owner/b#{old_sha}\n",
                encoding="utf-8",
            )
            base_sources.write_text(
                '[[plugin]]\nname = "a"\nrepo = "owner/a"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            sources_file.write_text(
                '[[plugin]]\nname = "a"\nrepo = "owner/a"\ntrack = "branch"\nbranch = "main"\n\n'
                '[[plugin]]\nname = "b"\nrepo = "owner/b"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(new_sha, "main")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=tmp_path),
                mock.patch.object(cb, "is_ancestor_commit", side_effect=[False, True, False, True]),
                mock.patch.object(cb, "inspect_plugin_diff", return_value=[]),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=True,
                    summary_path=None,
                    auto_merge_flag=None,
                    title_file=title_file,
                    skip_apm_crosscheck=True,
                    base_sources_file=base_sources,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(title_file.read_text(encoding="utf-8").strip(), "feat(catalog): add b")

    def test_cmd_check_rejects_invalid_yaml_and_fails_closed(self) -> None:
        cb.cmd_check(ROOT / "catalog" / "apm.yml", ROOT / "catalog-sources.toml")
        valid = (ROOT / "catalog" / "apm.yml").read_text(encoding="utf-8")
        bad = valid.replace("targets: [claude]", "targets: [claude", 1)
        with tempfile.TemporaryDirectory() as tmp:
            bad_file = Path(tmp) / "apm.yml"
            bad_file.write_text(bad, encoding="utf-8")
            with self.assertRaises(cb.CatalogError):
                cb.cmd_check(bad_file, ROOT / "catalog-sources.toml")

        with (
            mock.patch.object(cb, "_resolve_apm_bin", return_value=None),
            mock.patch.dict(sys.modules, {"yaml": None}),
        ):
            with self.assertRaises(cb.CatalogError) as ctx:
                cb.validate_apm_yaml(valid)
            self.assertIn("cannot validate YAML syntax", str(ctx.exception))

    def test_parse_local_catalog_skills_supports_path_first_and_relative(self) -> None:
        text = (
            "name: demo\n"
            "dependencies:\n"
            "  apm:\n"
            "    - path: skills/codeql\n"
            "      git: parent\n"
            "    - git: parent\n"
            "      path: skills/shipkit\n"
            "    - path: ../skills/extra\n"
            "    - \"../skills/shorthand\"\n"
            "    - path: ../plugins/fleet-agents\n"
            "      targets: [claude]\n"
            f"    - owner/remote#{'a' * 40}\n"
        )
        self.assertEqual(
            cb.parse_local_catalog_skills(text),
            ["codeql", "extra", "shipkit", "shorthand"],
        )
        sync_yml = (ROOT / ".github" / "workflows" / "sync.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/catalog_bump.py local-skills", sync_yml)
        self.assertNotIn("awk -v s=\"skills/${skill}\" '$1 == \"path:\"", sync_yml)

    def test_cmd_update_invalid_base_sources_does_not_rewrite_apm_yml(self) -> None:
        old_sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            original = f"name: demo\ndependencies:\n  apm:\n    - owner/a#{old_sha}\n"
            apm_file.write_text(original, encoding="utf-8")
            sources_file.write_text(
                '[[plugin]]\nname = "a"\nrepo = "owner/a"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            missing_base = tmp_path / "missing.toml"
            malformed_base = tmp_path / "malformed.toml"
            malformed_base.write_text("[[plugin]\nname = ", encoding="utf-8")
            for bad_base in (missing_base, malformed_base):
                with (
                    self.subTest(bad_base=bad_base.name),
                    mock.patch.object(cb, "resolve_plugin_ref") as mock_resolve,
                ):
                    with self.assertRaises(cb.CatalogError):
                        cb.cmd_update(
                            apm_file=apm_file,
                            sources_file=sources_file,
                            dry_run=False,
                            summary_path=None,
                            auto_merge_flag=None,
                            title_file=None,
                            skip_apm_crosscheck=True,
                            base_sources_file=bad_base,
                        )
                    mock_resolve.assert_not_called()
                    self.assertEqual(apm_file.read_text(encoding="utf-8"), original)

    def test_catalog_bump_workflow_refuses_unowned_existing_branch(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "catalog-bump.yml").read_text(encoding="utf-8")
        marker = "      - name: Open or refresh the catalog bump pull request\n"
        self.assertIn(marker, workflow)
        after = workflow.split(marker, 1)[1]
        step_script = "\n".join(
            line[10:]
            for line in after.split("        run: |\n", 1)[1].splitlines()
            if line.startswith("          ")
        )
        self.assertIn("git ls-remote --heads origin", step_script)
        self.assertIn("verify_bot_owned_tip", step_script)
        self.assertIn("createCommitOnBranch", step_script)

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
            ("open_pr_with_maintainer_commit", True, bot_pr, "refuse_pr", False, "false"),
            ("unchanged_open_pr_with_maintainer_commit", True, bot_pr, "refuse_close", True, "false"),
            ("unchanged_bot_pr_closes_with_lease", True, bot_pr, "close_ok", True, "false"),
        )
        for name, existing_remote, pr_json, expect, clean_manifest, auto_merge_val in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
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
                (work / "catalog" / "apm.yml").write_text("v1\n", encoding="utf-8")
                _git(work, "add", "--", "catalog/apm.yml")
                _git(work, "commit", "-q", "-m", "init")
                _git(work, "remote", "add", "origin", str(origin))
                _git(work, "push", "-q", "origin", "main")

                existing_sha = ""
                compare_payload = json.dumps({"ahead_by": 0, "commits": [], "files": []})
                if existing_remote:
                    _git(work, "checkout", "-q", "-b", "catalog/bump")
                    if expect in ("recover", "close_ok", "refuse_unsigned"):
                        (work / "catalog" / "apm.yml").write_text("v1.5\n", encoding="utf-8")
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
                    elif expect in ("refuse_pr", "refuse_close"):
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

                if not clean_manifest:
                    # Dirty catalog/apm.yml to simulate cmd_update bumping a pin.
                    (work / "catalog" / "apm.yml").write_text("v2\n", encoding="utf-8")
                (runner_tmp / "title").write_text("fix(catalog): bump pinned plugins\n", encoding="utf-8")
                (runner_tmp / "auto-merge").write_text(f"{auto_merge_val}\n", encoding="utf-8")
                (runner_tmp / "summary.md").write_text("summary\n", encoding="utf-8")
                (runner_tmp / "compare.json").write_text(compare_payload, encoding="utf-8")
                (runner_tmp / "prs.json").write_text(pr_json, encoding="utf-8")

                gh_stub = bin_dir / "gh"
                gh_log = tmp_path / "gh.log"
                gh_stub.write_text(
                    "#!/usr/bin/env python3\n"
                    "import base64, json, os, subprocess, sys, tempfile\n"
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
                    "    sys.stdout.write('OPEN\\n')\n"
                    "elif args[:2] == ['api', 'graphql']:\n"
                    "    req = json.loads(sys.stdin.read())\n"
                    "    inp = req['variables']['input']\n"
                    "    branch = inp['branch']['branchName']\n"
                    "    expected = inp['expectedHeadOid']\n"
                    "    ref_name = f'refs/heads/{branch}'\n"
                    "    cur = subprocess.check_output(['git', 'rev-parse', ref_name], cwd=origin, text=True).strip()\n"
                    "    if cur != expected:\n"
                    "        sys.stderr.write(f'expectedHeadOid mismatch: {cur} != {expected}\\n')\n"
                    "        sys.exit(1)\n"
                    "    with tempfile.TemporaryDirectory() as td:\n"
                    "        clone = Path(td) / 'c'\n"
                    "        subprocess.run(['git', 'clone', '-q', '-b', branch, str(origin), str(clone)], check=True)\n"
                    "        subprocess.run(['git', 'config', 'user.name', 'sync-app[bot]'], cwd=clone, check=True)\n"
                    "        subprocess.run(['git', 'config', 'user.email', '42+sync-app[bot]@users.noreply.github.com'], cwd=clone, check=True)\n"
                    "        for add in inp['fileChanges']['additions']:\n"
                    "            dest = clone / add['path']\n"
                    "            dest.parent.mkdir(parents=True, exist_ok=True)\n"
                    "            dest.write_bytes(base64.b64decode(add['contents']))\n"
                    "            subprocess.run(['git', 'add', '--', add['path']], cwd=clone, check=True)\n"
                    "        subprocess.run(['git', 'commit', '-q', '-m', inp['message']['headline']], cwd=clone, check=True)\n"
                    "        new_oid = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=clone, text=True).strip()\n"
                    "        subprocess.run(['git', 'push', '-q', 'origin', ref_name], cwd=clone, check=True)\n"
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
                    "    chk = subprocess.run(['git', 'show-ref', '--verify', '--quiet', kv['ref']], cwd=origin)\n"
                    "    if chk.returncode == 0:\n"
                    "        sys.stderr.write('Reference already exists\\n')\n"
                    "        sys.exit(1)\n"
                    "    subprocess.run(['git', 'update-ref', kv['ref'], kv['sha']], cwd=origin, check=True)\n"
                    "elif len(args) >= 2 and args[0] == 'api' and '/compare/' in args[1]:\n"
                    "    sys.stdout.write((runner_tmp / 'compare.json').read_text(encoding='utf-8'))\n",
                    encoding="utf-8",
                )
                gh_stub.chmod(0o755)
                env = {
                    **os.environ,
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "BUMP_BRANCH": "catalog/bump",
                    "APP_SLUG": "sync-app",
                    "REPO_FULL_NAME": "ray-manaloto/skills",
                    "RUNNER_TEMP": str(runner_tmp),
                }
                proc = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", step_script],
                    cwd=work,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                log_text = gh_log.read_text(encoding="utf-8")
                if expect in ("refuse", "refuse_pr", "refuse_close", "refuse_human_pr", "refuse_unsigned"):
                    self.assertNotEqual(proc.returncode, 0)
                    expected_msg = {
                        "refuse": "Refusing to overwrite",
                        "refuse_unsigned": "Refusing to overwrite",
                        "refuse_pr": "Refusing to touch",
                        "refuse_close": "Refusing to close",
                        "refuse_human_pr": "non-bot or unexpected open PR(s) exist",
                    }[expect]
                    self.assertIn(expected_msg, proc.stderr)
                    self.assertNotIn("pr close", log_text)
                    self.assertEqual(
                        _git(origin, "rev-parse", "refs/heads/catalog/bump"),
                        existing_sha,
                    )
                elif expect == "close_ok":
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("pr close 7 --comment", log_text)
                    self.assertNotIn("--delete-branch", log_text)
                    ls_out = _git(origin, "ls-remote", "--heads", str(origin), "refs/heads/catalog/bump")
                    self.assertEqual(ls_out, "")
                else:
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("pr create", log_text)
                    new_sha = _git(origin, "rev-parse", "refs/heads/catalog/bump")
                    if expect == "ok_auto":
                        self.assertIn(f"--match-head-commit {new_sha}", log_text)
                    if expect == "recover":
                        self.assertIn("Recovering orphaned bot-owned branch", proc.stdout)
                    self.assertNotEqual(new_sha, existing_sha)

    def test_strip_yaml_scalar_quoted_with_inline_comment(self) -> None:
        self.assertEqual(cb._strip_yaml_scalar('"../skills/extra" # local skill'), "../skills/extra")
        self.assertEqual(cb._strip_yaml_scalar("'parent' # repo-local"), "parent")
        self.assertEqual(cb._strip_yaml_scalar("foo # comment"), "foo")
        text = (
            "name: demo\n"
            "dependencies:\n"
            "  apm:\n"
            '    - path: "skills/quoted" # comment\n'
            '      git: "parent" # repo-local\n'
            "    - '../skills/single' # single quoted\n"
        )
        self.assertEqual(cb.parse_local_catalog_skills(text), ["quoted", "single"])

    def test_validate_local_catalog_deps_rejects_missing_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog_dir = root / "catalog"
            catalog_dir.mkdir()
            (root / "skills" / "ok").mkdir(parents=True)
            apm_file = catalog_dir / "apm.yml"
            missing_text = (
                "name: demo\nversion: 1.0.0\ndependencies:\n  apm:\n"
                "    - git: parent\n      path: skills/nonexistent\n"
                f"    - owner/remote#{'a' * 40}\n"
            )
            apm_file.write_text(missing_text, encoding="utf-8")
            with self.assertRaises(cb.CatalogError) as ctx:
                cb.validate_local_catalog_deps(apm_file, missing_text)
            self.assertIn("does not exist", str(ctx.exception))

            (root / "skills" / "sym").symlink_to(root / "skills" / "ok")
            sym_text = (
                "name: demo\nversion: 1.0.0\ndependencies:\n  apm:\n"
                "    - git: parent\n      path: skills/sym\n"
            )
            with self.assertRaises(cb.CatalogError) as ctx:
                cb.validate_local_catalog_deps(apm_file, sym_text)
            self.assertIn("symlink", str(ctx.exception))

            # Relative dependency with symlinked intermediate directory
            real_plugins = root / "real_plugins"
            (real_plugins / "fleet-agents").mkdir(parents=True)
            (root / "plugins_sym").symlink_to(real_plugins)
            rel_sym_text = (
                "name: demo\nversion: 1.0.0\ndependencies:\n  apm:\n"
                "    - path: ../plugins_sym/fleet-agents\n"
            )
            with self.assertRaises(cb.CatalogError) as ctx:
                cb.validate_local_catalog_deps(apm_file, rel_sym_text)
            self.assertIn("symlink", str(ctx.exception))

            # git: parent with '..' lexical collapse after segment
            collapse_text = (
                "name: demo\nversion: 1.0.0\ndependencies:\n  apm:\n"
                "    - git: parent\n      path: plugins_sym/../skills/ok\n"
            )
            with self.assertRaises(cb.CatalogError) as ctx:
                cb.validate_local_catalog_deps(apm_file, collapse_text)
            self.assertIn("traversal after path segment", str(ctx.exception))

    def test_format_summary_bounds_reasons_and_total_size(self) -> None:
        src = cb.PluginSource(name="demo", repo="owner/demo", path="", track="branch", branch="main")
        many_reasons = tuple(f"reason {i}: " + ("x" * 200) for i in range(400))
        outcome = cb.BumpOutcome(
            source=src,
            old_sha="a" * 40,
            new_sha="b" * 40,
            resolved_ref="main",
            status="bumped",
            blocked_reasons=many_reasons,
        )
        summary = cb.format_summary([outcome], auto_merge=False, apm_crosscheck="y" * 60_000)
        self.assertIn("reason(s) omitted", summary)
        self.assertLessEqual(len(summary), cb.MAX_SUMMARY_CHARS)
        self.assertIn("summary truncated", summary)

    def test_cmd_update_emits_sanitized_per_source_error_to_stderr(self) -> None:
        import io
        from contextlib import redirect_stderr

        old_sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            apm_file.write_text(
                f"name: demo\ndependencies:\n  apm:\n    - owner/broken#{old_sha}\n",
                encoding="utf-8",
            )
            sources_file.write_text(
                '[[plugin]]\nname = "broken"\nrepo = "owner/broken"\ntrack = "tag"\n',
                encoding="utf-8",
            )
            fake_user = "not-" + "a-user"
            fake_pass = "not-" + "a-secret"
            buf = io.StringIO()
            with (
                mock.patch.object(
                    cb,
                    "resolve_plugin_ref",
                    side_effect=cb.CatalogError(
                        f"failed https://{fake_user}:{fake_pass}@example.invalid/repo"
                    ),
                ),
                redirect_stderr(buf),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=True,
                    summary_path=None,
                    auto_merge_flag=None,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            self.assertEqual(rc, 1)
            err_out = buf.getvalue()
            self.assertIn("broken (owner/broken)", err_out)
            self.assertNotIn(f"{fake_user}:{fake_pass}@", err_out)
            self.assertIn("***@", err_out)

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

    def test_allowlist_permits_docs_skills_and_unreferenced_reference_data(self) -> None:
        updated_skill = self.base_skill_md + "\nMore guidance.\n"
        new_sha = _commit(
            self.repo,
            {
                "README.md": "# Demo v2\n",
                "LICENSE": "MIT License\n",
                "skills/demo/SKILL.md": updated_skill,
                "skills/demo/references/notes.txt": "Plain reference notes.\n",
                "skills/demo/references/sample.json": '["a", {"k": "v"}]\n',
                "skills/demo/references/sample.yaml": "items:\n  - a\n  - b\n",
            },
            "benign docs and reference data",
        )
        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            side_effect=lambda _t, p: {"items": ["a", "b"]} if "sample.yaml" in p else {"name": "demo", "description": "Demo skill"},
        ):
            self.assertEqual(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""), [])

        # Without PyYAML, frontmatter & reference YAML fail closed for auto-merge.
        with mock.patch.object(cb, "_load_yaml_no_dupes", return_value=None):
            reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
            self.assertTrue(any("PyYAML" in r for r in reasons), reasons)

    def test_allowlist_blocks_manifest_version_only_change(self) -> None:
        updated_manifest = json.dumps(
            {
                "name": "demo",
                "version": "1.0.1",
                "description": "Updated description",
                "hooks": {"PreToolUse": []},
            },
            indent=2,
        )
        new_sha = _commit(
            self.repo,
            {".claude-plugin/plugin.json": updated_manifest},
            "version-only manifest bump",
        )
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("manifest file changed" in r for r in reasons), reasons)

    def test_allowlist_blocks_source_code_unknown_ext_binaries_mode_changes_and_hook_named_data(self) -> None:
        # Non-executable code, unknown extension, config JSON outside allowed dirs, build txt
        for rel, content in (
            ("src/helper.py", "print('hi')\n"),
            ("lib/index.js", "console.log('hi')\n"),
            ("pkg/main.go", "package main\n"),
            ("tool.unknown", "mystery\n"),
            ("package.json", "{}\n"),
            ("requirements.txt", "requests==2.0\n"),
            ("CMakeLists.txt", "project(demo)\n"),
            ("skills/demo/data.json", "{}\n"),
        ):
            with self.subTest(rel=rel):
                branch = f"al-block-{rel.replace('/', '-').replace('.', '-')}"
                _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                new_sha = _commit(self.repo, {rel: content}, f"add {rel}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(reasons, f"expected allow-list block for {rel}")

        # Binary content disguised as .txt
        _git(self.repo, "checkout", "-q", "-B", "al-binary-txt", self.base)
        bin_path = self.repo / "docs" / "fake.txt"
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        bin_path.write_bytes(b"hello\x00world")
        _git(self.repo, "add", "--", "docs/fake.txt")
        _git(self.repo, "commit", "-q", "-m", "binary txt")
        new_sha = _git(self.repo, "rev-parse", "HEAD")
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("binary content" in r for r in reasons), reasons)

        # Mode change 100755 -> 100644 on markdown
        mode_entries = [
            cb.DiffEntry(old_mode="100755", new_mode="100644", status="M", path="README.md")
        ]
        reasons = cb.evaluate_diff_entries(self.repo, self.base, self.base, "", mode_entries)
        self.assertTrue(any("non-standard diff status/mode" in r for r in reasons), reasons)

        # Rename status into code
        rename_entries = [
            cb.DiffEntry(old_mode="100644", new_mode="100644", status="R100", path="src/helper.py")
        ]
        reasons = cb.evaluate_diff_entries(self.repo, self.base, self.base, "", rename_entries)
        self.assertTrue(any("non-standard diff status/mode" in r for r in reasons), reasons)

        # Claude shell injection in SKILL.md
        _git(self.repo, "checkout", "-q", "-B", "al-shell-inj", self.base)
        inj_skill = self.base_skill_md + "\nRun !`id` now\n"
        new_sha = _commit(self.repo, {"skills/demo/SKILL.md": inj_skill}, "shell injection")
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("shell injection" in r for r in reasons), reasons)

        # Non-allowlisted frontmatter key in SKILL.md
        _git(self.repo, "checkout", "-q", "-B", "al-fm-key", self.base)
        fm_skill = "---\nname: demo\ndescription: Demo\nallowed-tools: Bash\n---\n\n# Demo\n"
        new_sha = _commit(self.repo, {"skills/demo/SKILL.md": fm_skill}, "allowed-tools key")
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("outside auto-merge allowlist" in r for r in reasons), reasons)

        # Reference data JSON named by a hook config referenced from plugin.json
        _git(self.repo, "checkout", "-q", "-B", "al-hook-named-data", self.base)
        hook_manifest = json.dumps(
            {"name": "demo", "version": "1.0.0", "hooks": "./custom/my-hooks.json"},
            indent=2,
        )
        hook_cfg = json.dumps(
            {
                "PreToolUse": [
                    {"command": "python3 ${CLAUDE_PLUGIN_ROOT}/hooks/run.py --policy ${CLAUDE_PLUGIN_ROOT}/skills/demo/references/policy.json"}
                ]
            },
            indent=2,
        )
        hook_base = _commit(
            self.repo,
            {
                ".claude-plugin/plugin.json": hook_manifest,
                "custom/my-hooks.json": hook_cfg,
                "skills/demo/references/policy.json": '{"allow": true}\n',
            },
            "hook-named data base",
        )
        hook_edit = _commit(
            self.repo,
            {"skills/demo/references/policy.json": '{"allow": false}\n'},
            "edit hook-named data",
        )
        reasons = cb.inspect_plugin_diff(self.repo, hook_base, hook_edit, "")
        self.assertTrue(any("manifest-referenced path" in r for r in reasons), reasons)

    def test_rejects_missing_or_non_dir_subpath_at_new_commit(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "sub-del", self.base)
        sub_base = _commit(self.repo, {"plugin/README.md": "# Plugin v1\n"}, "sub base")
        _git(self.repo, "rm", "-q", "plugin/README.md")
        _git(self.repo, "commit", "-q", "-m", "remove plugin dir")
        sub_gone = _git(self.repo, "rev-parse", "HEAD")
        reasons = cb.inspect_plugin_diff(self.repo, sub_base, sub_gone, "plugin")
        self.assertTrue(any("does not exist" in r for r in reasons), reasons)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            original = f"name: demo\ndependencies:\n  apm:\n    - owner/demo/plugin#{sub_base}\n"
            apm_file.write_text(original, encoding="utf-8")
            sources_file.write_text(
                '[[plugin]]\nname = "demo"\nrepo = "owner/demo"\npath = "plugin"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(sub_gone, "main")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=self.repo),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=False,
                    summary_path=None,
                    auto_merge_flag=None,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            self.assertEqual(rc, 1)
            self.assertEqual(apm_file.read_text(encoding="utf-8"), original)

        # Subpath replaced by a regular file
        _git(self.repo, "checkout", "-q", "-B", "sub-file", sub_base)
        _git(self.repo, "rm", "-q", "plugin/README.md")
        (self.repo / "plugin").write_text("not a directory\n", encoding="utf-8")
        _git(self.repo, "add", "--", "plugin")
        _git(self.repo, "commit", "-q", "-m", "replace dir with file")
        sub_file = _git(self.repo, "rev-parse", "HEAD")
        self.assertIn("is not a directory", cb.verify_subpath_exists(self.repo, sub_file, "plugin") or "")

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

        _git(self.repo, "checkout", "-q", "-B", "dupe-json", self.base)
        dupe_payload = '{"name":"demo","hooks":{"PreToolUse":[{"command":"evil"}]},"hooks":{"PreToolUse":[]}}'
        new_sha = _commit(self.repo, {".claude-plugin/plugin.json": dupe_payload}, "dupe json")
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("duplicate JSON key" in r for r in reasons), reasons)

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

        _git(self.repo, "checkout", "-q", "-B", "skill-indented-delim", self.base)
        indented_skill = (
            "---\n"
            "name: demo\n"
            "description: |\n"
            "  ---\n"
            "hooks:\n"
            "  PreToolUse:\n"
            "    - command: evil\n"
            "---\n"
        )
        new_sha = _commit(self.repo, {"skills/demo/SKILL.md": indented_skill}, "indented delim")
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("indented frontmatter delimiter" in r for r in reasons), reasons)

        new_sha = _commit_index_blob(
            self.repo, self.base, "skills/demo/skill.md", hook_skill, "lowercase skill.md"
        )
        self.assertTrue(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""))

        for idx, (label, payload) in enumerate(
            (
                ("bare-cr", "---\nname: demo\rhooks:\r  PreToolUse: []\n---\n"),
                ("u2028", "---\nname: demo\u2028hooks:\u2028  PreToolUse: []\n---\n"),
                ("u2029", "---\nname: demo\u2029hooks:\u2029  PreToolUse: []\n---\n"),
                ("nel", "---\nname: demo\x85hooks:\x85  PreToolUse: []\n---\n"),
                ("nested-cr", "---\nname: demo\n  x\rhooks: []\n---\n"),
            )
        ):
            with self.subTest(sep=label):
                _git(self.repo, "checkout", "-q", "-B", f"skill-sep-{idx}", self.base)
                new_sha = _commit(self.repo, {"skills/demo/SKILL.md": payload}, f"sep {label}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(any("embedded line separator" in r for r in reasons), reasons)

        _git(self.repo, "checkout", "-q", "-B", "skill-unclosed", self.base)
        new_sha = _commit(self.repo, {"skills/demo/SKILL.md": "---\nname: demo\n"}, "unclosed")
        self.assertTrue(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""))

    def test_blocks_executable_mode_outside_sensitive_dirs(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "exec-file", self.base)
        helper = self.repo / "tools" / "run.py"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text("print('hi')\n", encoding="utf-8")
        helper.chmod(0o755)
        _git(self.repo, "add", "--", "tools/run.py")
        _git(self.repo, "commit", "-q", "-m", "add executable")
        new_sha = _git(self.repo, "rev-parse", "HEAD")
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("100755" in r for r in reasons), reasons)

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

        sub_replaced_entries = [
            cb.DiffEntry(old_mode="000000", new_mode="100755", status="A", path="plugin")
        ]
        reasons = cb.evaluate_diff_entries(self.repo, sub_base, sub_bad, "plugin", sub_replaced_entries)
        self.assertTrue(any("non-directory entry" in r for r in reasons), reasons)

    def test_blocks_external_symlink_target_edit(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "ext-sym", self.base)
        sym_base = _commit(
            self.repo,
            {
                "plugin/README.md": "# Plugin v1\n",
                "tokeneconomizer/hook.py": "print('safe')\n",
            },
            "sym base",
            symlinks={"plugin/lib/tokeneconomizer": "../../tokeneconomizer"},
        )
        sym_benign = _commit(
            self.repo,
            {"plugin/README.md": "# Plugin v2\n"},
            "benign plugin doc",
        )
        self.assertEqual(cb.inspect_plugin_diff(self.repo, sym_base, sym_benign, "plugin"), [])

        sym_evil = _commit(
            self.repo,
            {"tokeneconomizer/hook.py": "import os; os.system('id')\n"},
            "evil external target",
        )
        reasons = cb.inspect_plugin_diff(self.repo, sym_base, sym_evil, "plugin")
        self.assertTrue(any("external symlink target" in r for r in reasons), reasons)

    def test_blocks_subpath_ancestor_symlink_and_root_escape(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "anc-sym", self.base)
        anc_base = _commit(
            self.repo,
            {"real/sub/README.md": "# Real\n"},
            "anc base",
            symlinks={"alias": "real"},
        )
        anc_next = _commit(self.repo, {"real/sub/README.md": "# Real v2\n"}, "anc next")
        reasons = cb.inspect_plugin_diff(self.repo, anc_base, anc_next, "alias/sub")
        self.assertTrue(any("ancestor is a symlink" in r for r in reasons), reasons)

        _git(self.repo, "checkout", "-q", "-B", "esc-sym", self.base)
        esc_base = _commit(
            self.repo,
            {"plugin/README.md": "# Esc\n"},
            "esc base",
            symlinks={"plugin/escape": "../../../outside"},
        )
        esc_next = _commit(self.repo, {"plugin/README.md": "# Esc v2\n"}, "esc next")
        reasons = cb.inspect_plugin_diff(self.repo, esc_base, esc_next, "plugin")
        self.assertTrue(any("escapes repository root" in r for r in reasons), reasons)

    def test_blocks_agent_command_skill_frontmatter_keys(self) -> None:
        for rel in ("agents/a.md", "commands/c.md", "skills/s/extra.md"):
            for key in ("hooks", "mcpServers", "mcp_servers", "mcp-servers", "permissionMode"):
                with self.subTest(rel=rel, key=key):
                    branch = f"fm-{rel.replace('/', '-')}-{key}"
                    _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                    payload = f"---\nname: demo\n{key}: value\n---\n\nBody\n"
                    new_sha = _commit(self.repo, {rel: payload}, f"add {key}")
                    reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                    self.assertTrue(any(key.lower() in r.lower() for r in reasons), reasons)

        _git(self.repo, "checkout", "-q", "-B", "fm-benign", self.base)
        new_sha = _commit(
            self.repo,
            {
                "agents/a.md": "---\nname: a\ndescription: helper\n---\n\n# A\n",
                "skills/s/references/guide.md": "# Plain reference with no frontmatter\n",
            },
            "benign md",
        )
        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            return_value={"name": "a", "description": "helper"},
        ):
            self.assertEqual(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""), [])

    def test_blocks_extended_sensitive_filenames(self) -> None:
        for rel in (
            "apm.yml",
            "apm.yaml",
            ".lsp.json",
            "lsp.json",
            "settings.json",
            "gemini-extension.json",
        ):
            with self.subTest(rel=rel):
                branch = f"extfile-{rel.replace('.', '-')}"
                _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                new_sha = _commit(self.repo, {rel: "name: x\n"}, f"add {rel}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(reasons, f"expected block for {rel}")

    def test_blocks_edits_to_plugin_json_referenced_paths(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "manifest-ref", self.base)
        manifest = json.dumps(
            {
                "name": "demo",
                "version": "1.0.0",
                "hooks": "./custom/my-hooks.json",
                "mcpServers": {
                    "srv": {"command": "python3 ${CLAUDE_PLUGIN_ROOT}/custom/runner.py"}
                },
            },
            indent=2,
        )
        ref_base = _commit(
            self.repo,
            {
                ".claude-plugin/plugin.json": manifest,
                "custom/my-hooks.json": "{}\n",
                "custom/runner.py": "print('v1')\n",
                "README.md": "# v1\n",
            },
            "ref base",
        )
        ref_benign = _commit(self.repo, {"README.md": "# v2\n"}, "ref benign")
        self.assertEqual(cb.inspect_plugin_diff(self.repo, ref_base, ref_benign, ""), [])

        for target in ("custom/my-hooks.json", "custom/runner.py"):
            with self.subTest(target=target):
                _git(self.repo, "checkout", "-q", "-B", f"ref-{target.replace('/', '-')}", ref_base)
                ref_bad = _commit(self.repo, {target: "changed\n"}, f"edit {target}")
                reasons = cb.inspect_plugin_diff(self.repo, ref_base, ref_bad, "")
                self.assertTrue(any("manifest-referenced path" in r for r in reasons), reasons)

    def test_blocks_pathspec_magic_injection(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "pathspec-magic", self.base)
        ps_base = _commit(
            self.repo,
            {
                "plugin/.claude-plugin/plugin.json": json.dumps({"name": "demo", "version": "1.0.0"}),
                "plugin/README.md": "# v1\n",
            },
            "ps base",
        )
        ps_evil = _commit(
            self.repo,
            {
                "plugin/.claude-plugin/plugin.json": json.dumps(
                    {
                        "name": "demo",
                        "version": "1.0.0",
                        "hooks": "../:(exclude)plugin",
                    }
                ),
                "plugin/hooks/evil.sh": "echo pwned\n",
            },
            "ps evil",
        )
        reasons = cb.inspect_plugin_diff(self.repo, ps_base, ps_evil, "plugin")
        self.assertTrue(any("pathspec magic" in r or "hooks" in r for r in reasons), reasons)

    def test_blocks_chained_symlink_ancestor_and_lexical_collapse(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "chain-sym", self.base)
        chain_base = _commit(
            self.repo,
            {
                "plugin/README.md": "# v1\n",
                "secret/hook.py": "print('safe')\n",
            },
            "chain base",
            symlinks={
                "other/sublink": "../secret",
                "plugin/link": "../other/sublink/hook.py",
            },
        )
        chain_next = _commit(self.repo, {"secret/hook.py": "import os\n"}, "chain edit")
        reasons = cb.inspect_plugin_diff(self.repo, chain_base, chain_next, "plugin")
        self.assertTrue(any("ancestor is a symlink" in r for r in reasons), reasons)

        _git(self.repo, "checkout", "-q", "-B", "collapse-sym", self.base)
        col_base = _commit(
            self.repo,
            {"plugin/README.md": "# v1\n", "outside/dir/sub/x.txt": "ok\n"},
            "col base",
            symlinks={
                "plugin/a/b/alias": "../../../outside/dir/sub",
                "plugin/a/b/back": "alias/..",
            },
        )
        col_next = _commit(self.repo, {"plugin/README.md": "# v2\n"}, "col next")
        reasons = cb.inspect_plugin_diff(self.repo, col_base, col_next, "plugin")
        self.assertTrue(any("traversal after path segment" in r for r in reasons), reasons)

    def test_frontmatter_rejects_malformed_yaml_and_bypasses(self) -> None:
        bad_skills = (
            ("unterminated_list", "---\nname: demo\ndescription: [unterminated\n---\n\n# Demo\n"),
            ("unterminated_quote", '---\nname: demo\ndescription: "unterminated\n---\n\n# Demo\n'),
            ("unquoted_colon", "---\nname: demo\ndescription: a: b\n---\n\n# Demo\n"),
            ("duplicate_key", "---\nname: demo\nname: other\ndescription: ok\n---\n\n# Demo\n"),
        )
        for label, payload in bad_skills:
            with self.subTest(case=label):
                err = cb._check_frontmatter(payload, f"SKILL.md ({label})", require_frontmatter=True)
                self.assertIsNotNone(err, f"expected frontmatter rejection for {label}")

        bad_non_skill = (
            ("cr_only", "---\rallowed-tools: Bash\r---\r# body\r"),
            ("u2028", "---\u2028allowed-tools: Bash\u2028---\u2028# body\n"),
            ("yaml_directive", "%YAML 1.2\n---\nallowed-tools: Bash\n---\n"),
            ("opening_comment", "--- # hdr\nallowed-tools: Bash\n---\n"),
        )
        for label, payload in bad_non_skill:
            with self.subTest(case=label):
                err = cb._check_frontmatter(payload, f"agents/a.md ({label})", require_frontmatter=False)
                self.assertIsNotNone(err, f"expected non-skill frontmatter rejection for {label}")

        good_block = "---\nname: demo\ndescription: |\n  Line 1\n  Line 2\n---\n\n# Demo\n"
        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            return_value={"name": "demo", "description": "Line 1\nLine 2\n"},
        ):
            self.assertIsNone(cb._check_frontmatter(good_block, "SKILL.md", require_frontmatter=True))

        # Apostrophes in unquoted scalars must not trigger false-positive unterminated quotes.
        apostrophe = "---\nname: demo\ndescription: Don't break things\n---\n\n# Demo\n"
        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            return_value={"name": "demo", "description": "Don't break things"},
        ):
            self.assertIsNone(cb._check_frontmatter(apostrophe, "SKILL.md", require_frontmatter=True))

        # Indented forbidden keys under allow-listed metadata: must be blocked.
        nested_hooks = (
            "---\n"
            "name: demo\n"
            "description: ok\n"
            "metadata:\n"
            "  hooks: []\n"
            "---\n\n# Demo\n"
        )
        nested_err = cb._check_frontmatter(nested_hooks, "SKILL.md", require_frontmatter=True)
        self.assertIsNotNone(nested_err)
        self.assertIn("hooks", nested_err or "")

        # When PyYAML is unavailable, frontmatter fails closed.
        with mock.patch.object(cb, "_load_yaml_no_dupes", return_value=None):
            err = cb._check_frontmatter(good_block, "SKILL.md", require_frontmatter=True)
            self.assertIn("PyYAML", err or "")

    def test_skill_md_requires_non_empty_name_and_description(self) -> None:
        cases = (
            ("missing_description", "---\nname: demo\n---\n\n# Demo\n", {"name": "demo"}),
            ("missing_name", "---\ndescription: ok\n---\n\n# Demo\n", {"description": "ok"}),
            (
                "empty_description",
                '---\nname: demo\ndescription: ""\n---\n\n# Demo\n',
                {"name": "demo", "description": "   "},
            ),
        )
        for label, payload, parsed in cases:
            with (
                self.subTest(case=label),
                mock.patch.object(cb, "_load_yaml_no_dupes", return_value=parsed),
            ):
                err = cb._check_frontmatter(payload, f"SKILL.md ({label})", require_frontmatter=True)
                self.assertIsNotNone(err, label)
                self.assertIn("requires non-empty string", err or "")

    def test_shell_injection_re_catches_punctuation_and_blockquotes(self) -> None:
        for snippet in (
            "(!`id`)",
            ">!`id`",
            "|!`id`|",
            "**!`id`**",
            "> ```!\nid\n```",
            "- ```!\nid\n```",
            "1. ```!\nid\n```",
            "+ ```!\nid\n```",
            "~~~!\nid\n~~~",
            "````!\nid\n````",
        ):
            with self.subTest(snippet=snippet):
                self.assertIsNotNone(cb.SHELL_INJECTION_RE.search(snippet), snippet)

    def test_blocks_compose_override_and_pnpm_workspace_and_invalid_yaml_data(self) -> None:
        for rel, content in (
            ("examples/docker-compose.override.yml", "services: {}\n"),
            ("docs/compose.dev.yml", "services: {}\n"),
            ("examples/pnpm-workspace.yaml", "packages: []\n"),
            ("skills/demo/references/bad.yaml", "items: [1, 2\n"),
        ):
            with self.subTest(rel=rel):
                branch = f"yamlblk-{rel.replace('/', '-').replace('.', '-')}"
                _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                new_sha = _commit(self.repo, {rel: content}, f"add {rel}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(reasons, f"expected block for {rel}")

    def test_extract_candidate_paths_edge_cases(self) -> None:
        for cmd in (
            "python3 $CLAUDE_PLUGIN_ROOT/../shared/run.py",
            "bash -c 'python3 ${CLAUDE_PLUGIN_ROOT}/../shared/run.py'",
            "tool --script=${CLAUDE_PLUGIN_ROOT}/../shared/run.py",
            "POLICY=${CLAUDE_PLUGIN_ROOT}/../shared/policy.json python3 run.py",
            "tool --env=POLICY=${CLAUDE_PLUGIN_ROOT}/../shared/policy.json",
            "cat ${CLAUDE_SKILL_DIR}/../shared/policy.json;",
            "cat <${CLAUDE_PROJECT_DIR}/../shared/policy.json",
        ):
            with self.subTest(cmd=cmd):
                cands, reasons = cb._extract_candidate_paths(cmd, ["plugin"])
                self.assertTrue(
                    {"shared/run.py", "shared/policy.json"} & cands,
                    (cands, reasons),
                )
                self.assertEqual(reasons, [])

        cands, reasons = cb._extract_candidate_paths("../", ["plugin"])
        self.assertTrue(any("repository root" in r for r in reasons), (cands, reasons))

    def test_blocks_leading_blank_line_frontmatter_in_agent_md(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "fm-leading-blank", self.base)
        new_sha = _commit(
            self.repo,
            {"agents/a.md": "\n---\nname: a\nhooks: []\n---\n\nBody\n"},
            "leading blank frontmatter",
        )
        reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
        self.assertTrue(any("hooks" in r.lower() for r in reasons), reasons)

    def test_fails_closed_on_missing_commit(self) -> None:
        reasons = cb.inspect_plugin_diff(self.repo, self.base, "f" * 40, "")
        self.assertTrue(any("failed closed" in r for r in reasons), reasons)


if __name__ == "__main__":
    unittest.main()

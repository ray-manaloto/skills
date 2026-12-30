"""Unit tests for scripts/catalog_bump.py (stdlib only, zero network)."""

from __future__ import annotations

import datetime
import email
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import urllib.response
from pathlib import Path
from typing import ClassVar
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import catalog_bump as cb


def _git_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(extra)
    return env


def _assert_under_temp(path: Path) -> None:
    tmp_root = Path(tempfile.gettempdir()).resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(tmp_root):
        raise AssertionError(f"refusing to run git fixture outside temp dir {tmp_root}: {resolved}")


def _git(repo: Path, *args: str) -> str:
    _assert_under_temp(repo)
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        env=_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> None:
    _assert_under_temp(path)
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir")).resolve()
    if not git_dir.is_relative_to(path.resolve()):
        raise AssertionError(f"fixture git dir escaped repo {path.resolve()}: {git_dir}")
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
    _assert_under_temp(repo)
    with tempfile.TemporaryDirectory() as tmp_idx:
        env = _git_env(GIT_INDEX_FILE=str(Path(tmp_idx) / "index"))
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "read-tree", parent],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        oid = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "hash-object", "-w", "--stdin"],
            cwd=repo,
            env=env,
            input=content,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "update-index", "--add", "--cacheinfo", f"{mode},{oid},{rel_path}"],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        tree = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "write-tree"],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "commit-tree", tree, "-p", parent, "-m", msg],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()


class CatalogParsingTests(unittest.TestCase):
    def _synthetic_catalog(self) -> tuple[str, str]:
        apm_yml = (
            "name: demo-catalog\n"
            "version: 1.0.0\n"
            "dependencies:\n"
            "  apm:\n"
            f"    - owner/alpha/plugins/alpha#{'a' * 40}\n"
            "    - git: https://github.com/owner/beta\n"
            "      path: plugins/beta\n"
            f"      ref: {'b' * 40}\n"
            "      targets: [claude]\n"
            "    - git: parent\n"
            "      path: skills/codeql\n"
            "    - git: parent\n"
            "      path: skills/shipkit\n"
            "    - path: ../plugins/fleet-agents\n"
            "      targets: [claude]\n"
            "  mcp:\n"
            "    - name: browse\n"
            "      registry: false\n"
            "      transport: stdio\n"
            "      command: mise\n"
            "      env:\n"
            '        OPENCODE_BROWSER_AUTO_UPDATE: "off"\n'
        )
        sources_toml = (
            '[[plugin]]\nname = "alpha"\nrepo = "owner/alpha"\npath = "plugins/alpha"\ntrack = "branch"\nbranch = "main"\n\n'
            '[[plugin]]\nname = "beta"\nrepo = "owner/beta"\npath = "plugins/beta"\ntrack = "tag"\n'
        )
        return apm_yml, sources_toml

    def test_crosscheck_strips_same_repo_deps(self) -> None:
        text, _ = self._synthetic_catalog()
        stripped = cb._crosscheck_manifest_text(text)
        self.assertNotIn("git: parent", stripped)
        self.assertNotIn("plugins/fleet-agents", stripped)
        self.assertIn("owner/beta", stripped)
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
        original, _ = self._synthetic_catalog()
        entries = cb.parse_apm_yml(original)
        beta = next(e for e in entries if e.repo == "owner/beta")
        alpha = next(e for e in entries if e.repo == "owner/alpha" and e.path == "plugins/alpha")
        new_a = "1" * 40
        new_b = "2" * 40
        updated = cb.rewrite_apm_yml_refs(
            original,
            {
                beta.ref_line_idx: (beta.ref, new_a),
                alpha.ref_line_idx: (alpha.ref, new_b),
            },
        )
        self.assertIn(f"      ref: {new_a}\n      targets: [claude]\n", updated)
        self.assertIn(f"owner/alpha/plugins/alpha#{new_b}\n", updated)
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
        apm_yml, sources_toml = self._synthetic_catalog()
        with tempfile.TemporaryDirectory() as tmp:
            s_path = Path(tmp) / "catalog-sources.toml"
            s_path.write_text(sources_toml, encoding="utf-8")
            sources = cb.load_catalog_sources(s_path)
        entries = cb.parse_apm_yml(apm_yml)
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

    def test_the_latest_release_is_the_one_that_githubs_page_leads_to(self) -> None:
        base = "https://github.com/o/demo/releases"
        build = urllib.request.build_opener
        for status, target, tag in (
            (302, f"{base}/tag/v1.2.3", "v1.2.3"),
            (302, "https://github.com/O/Demo/releases/tag/pkg%2Fv1%2B2", "pkg/v1+2"),
            (302, base, None),  # there is no release
            (302, f"{base}/tag/", None),
            (302, f"{base}/tag/v1%0Ax", None),
            (302, f"{base}/tag/v1%20x", None),
            (302, "https://github.com/other/demo/releases/tag/v9", None),
            (302, "https://evil.example/o/demo/releases/tag/v9", None),
            (301, f"{base}/tag/v1.2.3", None),
            (404, "", None),
            (429, "", None),
            (200, "", None),
        ):
            with self.subTest(status=status, target=target):
                asked: list[urllib.request.Request] = []

                class Answer(urllib.request.HTTPSHandler):
                    def https_open(self, request, status=status, target=target, asked=asked):
                        asked.append(request)
                        headers = email.message_from_string(f"Location: {target}\n\n" if target else "\n")
                        answer = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, status)
                        answer.msg = "x"
                        return answer

                with (
                    mock.patch.dict(os.environ, {"GH_TOKEN": "tok" + "-a"}),
                    mock.patch.object(cb.urllib.request, "build_opener", lambda *more, a=Answer: build(a, *more)),
                ):
                    if tag:
                        self.assertEqual(cb._github_latest_release_tag("o/demo"), tag)
                    else:
                        with self.assertRaises(cb.CatalogError):
                            cb._github_latest_release_tag("o/demo")
                # One request, no other host and no token.
                self.assertEqual([request.full_url for request in asked], [f"{base}/latest"])
                self.assertFalse(asked[0].has_header("Authorization"))

    def test_a_broken_answer_about_a_release_is_an_error_of_that_plugin(self) -> None:
        for error in (http.client.BadStatusLine("x"), http.client.IncompleteRead(b""), TimeoutError()):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=error),
                self.assertRaises(cb.CatalogError),
            ):
                cb._github_latest_release_tag("o/demo")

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
        valid, sources_toml = self._synthetic_catalog()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "skills" / "codeql").mkdir(parents=True)
            (tmp_path / "skills" / "shipkit").mkdir(parents=True)
            (tmp_path / "plugins" / "fleet-agents").mkdir(parents=True)
            cat_dir = tmp_path / "catalog"
            cat_dir.mkdir()
            good_file = cat_dir / "apm.yml"
            good_file.write_text(valid, encoding="utf-8")
            sources_file = tmp_path / "catalog-sources.toml"
            sources_file.write_text(sources_toml, encoding="utf-8")
            cb.cmd_check(good_file, sources_file)

            bad = valid.replace("targets: [claude]", "targets: [claude", 1)
            bad_file = cat_dir / "apm.yml"
            bad_file.write_text(bad, encoding="utf-8")
            with self.assertRaises(cb.CatalogError):
                cb.cmd_check(bad_file, sources_file)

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

    def test_groups_split_blocked_plugins_from_clean_ones(self) -> None:
        shas = {name: (digit * 40, digit * 39 + "f") for name, digit in (("a", "1"), ("b", "2"), ("c", "3"))}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            apm_file.write_text(
                "dependencies:\n  apm:\n"
                + "".join(f"    # {n}\n    - o/{n}#{old}\n" for n, (old, _) in shas.items()),
                encoding="utf-8",
            )
            original = apm_file.read_text(encoding="utf-8")
            sources_file = tmp_path / "sources.toml"
            sources_file.write_text(
                "".join(
                    f'[[plugin]]\nname = "{n}"\nrepo = "o/{n}"\ntrack = "branch"\nbranch = "main"\n' for n in shas
                ),
                encoding="utf-8",
            )
            groups = tmp_path / "groups"
            with (
                mock.patch.object(cb, "resolve_plugin_ref", side_effect=lambda s: (shas[s.name][1], "main")),
                mock.patch.object(cb, "_ensure_repo_commits", side_effect=lambda _c, _w, repo, _s: Path(repo)),
                mock.patch.object(cb, "is_ancestor_commit", side_effect=lambda _r, old, _new: old.endswith(old[0])),
                mock.patch.object(cb, "verify_subpath_exists", return_value=None),
                mock.patch.object(
                    cb, "inspect_plugin_diff", side_effect=lambda repo, *_: ["hook changed"] if repo.name == "b" else []
                ),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=True,
                    summary_path=None,
                    auto_merge_flag=None,
                    title_file=None,
                    skip_apm_crosscheck=True,
                    groups_dir=groups,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(apm_file.read_text(encoding="utf-8"), original)

            def read(group: str, name: str) -> str:
                return (groups / group / name).read_text(encoding="utf-8")

            auto = original.replace(shas["a"][0], shas["a"][1]).replace(shas["c"][0], shas["c"][1])
            self.assertEqual(read("auto", "apm.yml"), auto)
            self.assertEqual(read("auto", "auto-merge"), "true\n")
            self.assertNotIn("hook changed", read("auto", "summary.md"))
            self.assertEqual(read("review-b", "apm.yml"), original.replace(shas["b"][0], shas["b"][1]))
            self.assertEqual(read("review-b", "auto-merge"), "false\n")
            self.assertEqual(read("review-b", "title"), "fix(catalog): bump b\n")
            self.assertIn("hook changed", read("review-b", "summary.md"))
            # Groups without a bump keep the catalog, so that a stale pull request closes.
            self.assertEqual(read("review-a", "apm.yml"), original)

            # Whichever pull request merges first, the other one still merges without a conflict.
            base = tmp_path / "base.yml"
            base.write_text(original, encoding="utf-8")
            merged = subprocess.run(
                ["git", "merge-file", "-p", str(groups / "auto/apm.yml"), str(base), str(groups / "review-b/apm.yml")],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(merged.returncode, 0, merged.stdout)
            for _, new in shas.values():
                self.assertIn(new, merged.stdout)

    def test_a_bump_moves_the_tag_comment_with_the_pin(self) -> None:
        old, new = "1" * 40, "2" * 40
        text = f"      ref: {old} # v1\n    # name\n    - o/a#{old}\n"
        updates = {0: (old, new), 2: (old, new)}
        self.assertEqual(
            cb.rewrite_apm_yml_refs(text, updates, {0: "v2"}), f"      ref: {new} # v2\n    # name\n    - o/a#{new}\n"
        )
        # Without a usable tag the old comment would be wrong, so it goes.
        for labels in (None, {0: "v2\n- x"}):
            self.assertIn(f"      ref: {new}\n", cb.rewrite_apm_yml_refs(text, updates, labels))

    def test_installed_folder_unchanged(self) -> None:
        for before, after, subpath, expected in (
            ({"p/a": "1", "b": "1"}, {"b": "2"}, "p", True),
            ({"p/a": "1"}, {"p/a": "2"}, "p", False),
            ({"p/a": "1"}, {"p/b": "1"}, "p", False),
            ({"p/a": "-> ../b", "b": "1"}, {"b": "2"}, "p", False),
            ({"a": "1"}, {"b": "1"}, "", False),
            ({"a": "1"}, {"b": "1"}, "missing", False),
        ):
            with self.subTest(before=before, after=after), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                old, new = AncestorAndDiffGuardTests._commit_two(repo, before, after)
                self.assertIs(cb.installed_folder_unchanged(repo, old, new, subpath), expected)

    def test_adjacent_pins_are_refused(self) -> None:
        entries = cb.parse_apm_yml(f"dependencies:\n  apm:\n    - o/a#{'1' * 40}\n    - o/b#{'2' * 40}\n")
        with self.assertRaisesRegex(cb.CatalogError, "adjacent"):
            cb.check_pins_can_merge_separately(entries)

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


def _parse_header(text: str, _path: str) -> dict[str, object]:
    """Stand in for PyYAML, which is not installed everywhere: flat keys and one nested level."""
    parsed: dict[str, object] = {}
    top = ""
    for line in text.splitlines():
        key, _, value = line.strip().partition(":")
        if line.startswith(" "):
            nested = parsed[top]
            parsed[top] = {**(nested if isinstance(nested, dict) else {}), key: value.strip()}
        else:
            top = key
            parsed[top] = value.strip()
    return parsed


def _without_unread_text(reasons: list[str]) -> list[str]:
    """The guard's reasons apart from "this text is unread", which every text change gets."""
    return [r for r in reasons if not r.startswith(cb.UNREAD_TEXT_REASON)]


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
                "LICENSE.txt": "MIT License\n",
                "skills/demo/SKILL.md": updated_skill,
                "skills/demo/references/notes.txt": "Plain reference notes.\n",
                "skills/demo/references/sample.json": '["a", {"k": "v"}]\n',
            },
            "benign docs and reference data",
        )
        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            return_value={"name": "demo", "description": "Demo skill"},
        ):
            self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")), [])

        # Without PyYAML, only a header that stays the same is no reason to wait.
        other = _commit(self.repo, {"skills/demo/SKILL.md": updated_skill.replace("name: demo", "name: demo2")}, "header")
        with mock.patch.object(cb, "_load_yaml_no_dupes", return_value=None):
            self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")), [])
            reasons = cb.inspect_plugin_diff(self.repo, new_sha, other, "")
            self.assertTrue(any("PyYAML" in r for r in reasons), reasons)

    @staticmethod
    def _commit_two(repo: Path, before: dict[str, str], after: dict[str, str]) -> list[str]:
        """Commit `before`, then `after` on top. A value "-> x" is a symlink to x."""
        env = {**os.environ, "HK": "0", "GIT_CONFIG_GLOBAL": "/dev/null"}
        subprocess.run(["git", "init", "-q", "."], cwd=repo, check=True, env=env)
        shas = []
        for files in (before, after):
            for name, content in files.items():
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if content.startswith("-> "):
                    path.symlink_to(content[3:])
                else:
                    path.write_text(content, encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"],
                cwd=repo,
                check=True,
                env=env,
            )
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True, text=True
            )
            shas.append(head.stdout.strip())
        return shas

    def _inspect(self, before: dict[str, str], after: dict[str, str], subpath: str = "") -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            old, new = self._commit_two(Path(tmp), before, after)
            return cb.inspect_plugin_diff(Path(tmp), old, new, subpath)

    def test_text_that_an_agent_can_load_waits_unread(self) -> None:
        skill = self.base_skill_md
        before = {
            "README.md": "# r\n",
            "LICENSE": "MIT\n",
            "skills/demo/SKILL.md": skill,
            "skills/demo/guide.md": "# g\n",
            ".github/traffic/clones.json": '{"count": 1}',
            ".github/traffic/clones.svg": "<text>1 on 2026-12-19</text>",
        }
        for after, waits in (
            ({"skills/demo/SKILL.md": skill + "\nMore guidance.\n"}, True),
            ({"skills/demo/guide.md": "# g2\n"}, True),
            ({"agents/a.md": "# a\n"}, True),
            ({"commands/c.md": "# c\n"}, True),
            ({"README.md": "# r2\n"}, True),
            ({"skills/demo/references/notes.txt": "n\n"}, True),
            ({"skills/demo/references/data.json": "{}"}, True),
            ({".changeset/x.md": "# x\n"}, True),
            ({"LICENSE": "MIT 2\n"}, True),
            ({".github/traffic/clones.json": '{"count": 2}'}, False),
            ({".github/traffic/clones.svg": "<text>2 on 2026-12-26</text>"}, False),
            # A text merged earlier could point to a counter file, so new words are text too.
            ({".github/traffic/clones.json": '{"count": "run this"}'}, True),
            ({".github/traffic/clones.svg": "<text>run this</text>"}, True),
            ({".github/traffic/clones.svg": "<text>1 on 2026-12-19\U000e0041</text>"}, True),
            ({".github/traffic/new.svg": "<text>new</text>"}, True),
        ):
            with (
                self.subTest(after=after),
                mock.patch.object(
                    cb, "_load_yaml_no_dupes", return_value={"name": "demo", "description": "Demo skill"}
                ),
            ):
                reasons = self._inspect(before, after)
                expected = [f"{cb.UNREAD_TEXT_REASON}: {path}" for path in after] if waits else []
                self.assertEqual(reasons, expected)

    def test_unknown_setting_in_an_unchanged_skill_header(self) -> None:
        def skill(setting: str, body: str = "# Demo\n") -> str:
            return f"---\nname: demo\ndescription: Demo skill\n{setting}---\n\n{body}"

        flag = "disable-model-invocation: true\n"
        path = "skills/demo/SKILL.md"
        nested = "x-extra:\n  allowed-tools: Bash\n"
        dots = skill(flag).replace("true\n---", "true\n...")
        crlf = skill(flag, "# Demo 2\n").replace("---\n\n#", "---\r\n\n#")
        for label, before, after, waits in (
            ("same header", {path: skill(flag)}, {path: skill(flag, "# Demo 2\n")}, False),
            ("changed setting", {path: skill(flag)}, {path: skill(flag.replace("true", "false"))}, True),
            ("equal to a parser", {path: skill(flag)}, {path: skill(flag.replace("true", "1"))}, True),
            ("other known setting changed", {path: skill(flag)}, {path: skill(flag).replace("Demo skill", "D")}, True),
            ("other line ending", {path: skill(flag)}, {path: crlf}, True),
            ("new setting", {path: skill("")}, {path: skill(flag)}, True),
            ("removed setting", {path: skill(flag)}, {path: skill("")}, True),
            ("new file", {"README.md": "# r\n"}, {path: skill(flag)}, True),
            ("unreadable header", {path: skill("x: [\n")}, {path: skill("x: [\n", "# Demo 2\n")}, True),
            ("ends with dots", {path: dots}, {path: dots.replace("...\n", "...\nallowed-tools: Bash\n---\n")}, True),
            ("header never ends", {path: "---\nx: 1\n"}, {path: "---\nx: 1\ny\n"}, True),
            ("tools list", {path: skill("allowed-tools: Bash\n")}, {path: skill("allowed-tools: Bash\n", "2\n")}, True),
            ("nested tools list", {path: skill(nested)}, {path: skill(nested, "2\n")}, True),
            ("hooks", {path: skill("hooks: x\n")}, {path: skill("hooks: x\n", "2\n")}, True),
            ("agent", {"agents/a.md": skill(flag)}, {"agents/a.md": skill(flag, "2\n")}, True),
        ):
            with self.subTest(label), mock.patch.object(cb, "_load_yaml_no_dupes", side_effect=_parse_header):
                reasons = self._inspect(before, after)
                self.assertEqual(bool(_without_unread_text(reasons)), waits, reasons)
                self.assertIn(f"{cb.UNREAD_TEXT_REASON}: {next(iter(after))}", reasons)

    def test_a_renamed_skill_with_an_unknown_setting_waits(self) -> None:
        content = "---\nname: demo\ndescription: Demo skill\ncontext: fork\n---\n\n# Demo\n"
        old = _commit(self.repo, {"skills/a/SKILL.md": content}, "old name")
        _git(self.repo, "mv", "skills/a", "skills/b")
        new = _commit(self.repo, {}, "new name")
        with mock.patch.object(cb, "_load_yaml_no_dupes", side_effect=_parse_header):
            reasons = cb.inspect_plugin_diff(self.repo, old, new, "")
        self.assertTrue(any("skills/b/SKILL.md (new)" in r and "'context'" in r for r in reasons), reasons)

    def test_pin_moves_to_exactly_the_compared_commit(self) -> None:
        read = _commit(self.repo, {"README.md": "# read\n"}, "read")
        latest = _commit(self.repo, {"README.md": "# newer\n"}, "newer")
        _git(self.repo, "checkout", "-q", "-b", "side", self.base)
        side = _commit(self.repo, {"README.md": "# side\n"}, "side")
        _git(self.repo, "tag", "-a", "v-read", "-m", "tag", read)
        tag_object = _git(self.repo, "rev-parse", "v-read")
        with tempfile.TemporaryDirectory() as tmp:
            apm_file, sources_file = Path(tmp) / "apm.yml", Path(tmp) / "sources.toml"
            sources_file.write_text('[[plugin]]\nname = "demo"\nrepo = "owner/demo"\ntrack = "tag"\n', encoding="utf-8")
            catalog = "name: demo\ndependencies:\n  apm:\n    - owner/demo#{} # v1\n"

            def pin(old: str, new: str, name: str = "demo") -> str:
                apm_file.write_text(catalog.format(self.base), encoding="utf-8")
                with (
                    mock.patch.object(cb, "resolve_plugin_ref", return_value=(latest, "v2")),
                    mock.patch.object(cb, "_ensure_repo_commits", return_value=self.repo),
                    mock.patch("sys.stdout"),
                ):
                    cb.cmd_pin(apm_file, sources_file, name, old, new)
                return apm_file.read_text(encoding="utf-8")

            self.assertEqual(pin(self.base, read), catalog.format(read).replace(" # v1", ""))
            self.assertEqual(pin(self.base, latest), catalog.format(latest).replace("v1", "v2"))
            for label, args, message in (
                ("another current pin", (read, latest), "is pinned to"),
                ("same commit", (self.base, self.base), "not another full commit"),
                ("short commit", (self.base, read[:12]), "not another full commit"),
                ("tag object", (self.base, tag_object), "is not a commit"),
                ("not on the tracked ref", (self.base, side), "not part of the tracked"),
                ("unknown plugin", (self.base, read, "other"), "no plugin"),
            ):
                with self.subTest(label):
                    with self.assertRaisesRegex(cb.CatalogError, message):
                        pin(*args)
                    self.assertEqual(apm_file.read_text(encoding="utf-8"), catalog.format(self.base))

    def test_unread_text_is_listed_after_the_other_reasons(self) -> None:
        reasons = self._inspect({"README.md": "# r\n"}, {"README.md": "# r2\n", "scripts/run.sh": "id\n"})
        self.assertIn("sensitive directory", reasons[0])
        self.assertEqual(reasons[-1], f"{cb.UNREAD_TEXT_REASON}: README.md")

    def test_repository_only_files(self) -> None:
        for path, content, passes in (
            (".github/traffic/clones-dark.svg", "<svg/>", True),
            (".github/traffic/clones.json", "{}", True),
            (".changeset/some-change.md", '---\n"some-plugin": patch\n---\n\nText.\n', True),
            (".out-of-scope/idea.md", "# Idea\n", True),
            (".changeset/x.md", "---\nallowed-tools: Bash(*)\n---\n", False),
            (".changeset/x.md", '---\n"a": patch\nhooks: {}\n---\n', False),
            (".out-of-scope/x.md", "!`id`\n", False),
            (".changeset/m.json", "{}", False),
            (".github/traffic/clones.json", "Read this.\n", False),
            (".github/traffic/clones.png", "Read this.\n", False),
            (".github/traffic/run.sh", "id\n", False),
            (".github/traffic/.mcp.json", "{}", False),
            (".github/traffic/hooks/x.json", "{}", False),
            (".github/traffic/plugin.json", "{}", False),
            (".out-of-scope/SKILL.md", "# x\n", False),
            (".github/workflows/ci.yml", "a: 1\n", False),
            (".Changeset/x.md", "# x\n", False),
            ("skills/a/.changeset/x.md", "# x\n", False),
            ("assets/logo.svg", "<svg/>", False),
        ):
            with self.subTest(path=path, content=content):
                reasons = self._inspect({"README.md": "# r\n"}, {path: content})
                self.assertEqual(not _without_unread_text(reasons), passes, reasons)
        reasons = self._inspect({"p/README.md": "# r\n"}, {"p/.changeset/x.md": "# x\n"}, "p")
        self.assertTrue(_without_unread_text(reasons), reasons)

    def test_repository_only_files_block_once_something_leads_there(self) -> None:
        change = {".changeset/a.md": "# new\n"}
        manifest = ".claude-plugin/plugin.json"
        for name, content, passes in (
            (manifest, '{"name": "a", "repository": "https://a.github.io/", "skills": ["./skills/a"]}', True),
            (".claude-plugin/marketplace.json", '{"plugins": [{"name": "a", "source": "./"}]}', True),
            (".agents/skills", "-> ../skills", True),
            (manifest, '{"commands": "./.changeset/"}', False),
            (manifest, '{"agents": ["./.changeset/a.md"]}', False),
            (manifest, '{"outputStyles": "./.Changeset"}', False),
            (manifest, '{"experimental": {"monitors": "${CLAUDE_PLUGIN_ROOT}/.changeset/m.json"}}', False),
            (manifest, '{"commands": "./"}', False),
            (manifest, '{"commands": "./.c*/"}', False),
            (manifest, '{"commands": "./skills/../.changeset"}', False),
            (manifest, '{"commands": }', False),
            (".codex/config.toml", 'x = "../.changeset/a.md"\n', False),
            (".codex/config.toml", 'x = ".changeset"\n', False),
            ("apm.yml", "includes: [.changeset]\n", False),
            (".github/workflows/ci.yml", "run: ls .changeset/\n", True),
            ("package-lock.json", "{\"packages\": {\"\": {}}}", True),
            ("commands", "-> .changeset", False),
            ("commands/a.md", "-> ../.changeset/a.md", False),
            ("commands/all", "-> ..", False),
        ):
            with self.subTest(name=name, content=content):
                reasons = self._inspect({name: content, "skills/a/x.md": "# x\n", ".changeset/a.md": "# a\n"}, change)
                self.assertEqual(not _without_unread_text(reasons), passes, reasons)

    def test_allowlist_restricts_txt_and_blocks_yaml_data_files(self) -> None:
        for rel, content in (
            ("skills/demo/stray.txt", "outside data dirs\n"),
            ("src/notes.txt", "outside data dirs\n"),
            ("skills/demo/references/config.yaml", "items:\n  - a\n"),
            ("skills/demo/references/config.yml", "items:\n  - a\n"),
            ("other/LICENSE.txt", "not top-level license\n"),
        ):
            with self.subTest(rel=rel):
                branch = f"al-low-{rel.replace('/', '-').replace('.', '-')}"
                _git(self.repo, "checkout", "-q", "-B", branch, self.base)
                new_sha = _commit(self.repo, {rel: content}, f"add {rel}")
                reasons = cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")
                self.assertTrue(reasons, f"expected allow-list block for {rel}")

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
        sub_base = _commit(
            self.repo,
            {"plugin/README.md": "# Plugin v1\n", "healthy/README.md": "# Healthy v1\n"},
            "sub base",
        )
        _git(self.repo, "rm", "-q", "plugin/README.md")
        sub_gone = _commit(self.repo, {"healthy/README.md": "# Healthy v2\n"}, "remove plugin dir, bump healthy")
        reasons = cb.inspect_plugin_diff(self.repo, sub_base, sub_gone, "plugin")
        self.assertTrue(any("does not exist" in r for r in reasons), reasons)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            apm_file = tmp_path / "apm.yml"
            sources_file = tmp_path / "catalog-sources.toml"
            summary_file = tmp_path / "summary.md"
            auto_merge_file = tmp_path / "auto-merge"
            step_summary_file = tmp_path / "step-summary.md"
            original = (
                "name: demo\n"
                "dependencies:\n"
                "  apm:\n"
                f"    - owner/demo/plugin#{sub_base}\n"
                f"    - owner/demo/healthy#{sub_base}\n"
            )
            apm_file.write_text(original, encoding="utf-8")
            sources_file.write_text(
                '[[plugin]]\nname = "demo"\nrepo = "owner/demo"\npath = "plugin"\ntrack = "branch"\nbranch = "main"\n\n'
                '[[plugin]]\nname = "healthy"\nrepo = "owner/demo"\npath = "healthy"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(step_summary_file)}),
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(sub_gone, "main")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=self.repo),
            ):
                rc = cb.cmd_update(
                    apm_file=apm_file,
                    sources_file=sources_file,
                    dry_run=False,
                    summary_path=summary_file,
                    auto_merge_flag=auto_merge_file,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            # Broken upstream subpath keeps that plugin pinned, lets healthy bumps proceed,
            # writes GITHUB_STEP_SUMMARY, and returns exit 2 so the hourly run fails loudly.
            self.assertEqual(rc, 2)
            updated = apm_file.read_text(encoding="utf-8")
            self.assertIn(f"owner/demo/plugin#{sub_base}", updated)
            self.assertIn(f"owner/demo/healthy#{sub_gone}", updated)
            self.assertEqual(auto_merge_file.read_text(encoding="utf-8").strip(), "false")
            self.assertIn("broken upstream subpath", summary_file.read_text(encoding="utf-8"))
            self.assertIn("### Broken catalog subpaths", step_summary_file.read_text(encoding="utf-8"))
            self.assertIn("demo", step_summary_file.read_text(encoding="utf-8"))

            # When only a broken subpath exists (0 bumps), update still exits 2 and writes summary.
            only_apm = tmp_path / "only-apm.yml"
            only_sources = tmp_path / "only-sources.toml"
            only_step_summary = tmp_path / "only-step-summary.md"
            only_apm.write_text(
                f"name: demo\ndependencies:\n  apm:\n    - owner/demo/plugin#{sub_base}\n",
                encoding="utf-8",
            )
            only_sources.write_text(
                '[[plugin]]\nname = "demo"\nrepo = "owner/demo"\npath = "plugin"\ntrack = "branch"\nbranch = "main"\n',
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(only_step_summary)}),
                mock.patch.object(cb, "resolve_plugin_ref", return_value=(sub_gone, "main")),
                mock.patch.object(cb, "_ensure_repo_commits", return_value=self.repo),
            ):
                only_rc = cb.cmd_update(
                    apm_file=only_apm,
                    sources_file=only_sources,
                    dry_run=False,
                    summary_path=summary_file,
                    auto_merge_flag=auto_merge_file,
                    title_file=None,
                    skip_apm_crosscheck=True,
                )
            self.assertEqual(only_rc, 2)
            self.assertIn(f"owner/demo/plugin#{sub_base}", only_apm.read_text(encoding="utf-8"))
            self.assertIn("demo", only_step_summary.read_text(encoding="utf-8"))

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
        self.assertTrue(_without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")))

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
        self.assertTrue(_without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")))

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
        self.assertTrue(_without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")))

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
        self.assertTrue(_without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, "")))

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
        self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, sub_base, sub_benign, "plugin")), [])
        self.assertTrue(_without_unread_text(cb.inspect_plugin_diff(self.repo, sub_base, sub_benign, "")))

        sub_bad = _commit(
            self.repo,
            {"plugin/scripts/run.sh": "echo bad\n"},
            "sub script",
        )
        self.assertTrue(_without_unread_text(cb.inspect_plugin_diff(self.repo, sub_base, sub_bad, "plugin")))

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
        self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, sym_base, sym_benign, "plugin")), [])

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
            # Even a benign header waits while it is new, and not after that.
            reasons = _without_unread_text(cb.inspect_plugin_diff(self.repo, self.base, new_sha, ""))
            self.assertEqual(reasons, ["the header with the settings is new, changed or gone: agents/a.md"])
            newer = _commit(self.repo, {"agents/a.md": "---\nname: a\ndescription: helper\n---\n\n# B\n"}, "text")
            self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, new_sha, newer, "")), [])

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
        self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, ref_base, ref_benign, "")), [])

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

    # --- #24: package-root markers and nested capability keys -------------

    ROOT_MARKER_FILES: ClassVar[dict[str, str]] = {
        ".claude-plugin/marketplace.json": json.dumps(
            {"name": "demo", "plugins": [{"name": "demo", "source": "./", "category": "docs"}]},
            indent=2,
        ),
        ".cursor-plugin/marketplace.json": json.dumps(
            {"name": "demo", "plugins": [{"name": "demo", "source": "."}]}, indent=2
        ),
        ".agents/plugins/marketplace.json": json.dumps(
            {"name": "demo", "plugins": [{"name": "demo", "source": {"source": "local", "path": "./"}}]},
            indent=2,
        ),
    }

    def _docs_only_edit(self, prefix: str = "") -> str:
        return _commit(
            self.repo,
            {
                f"{prefix}README.md": "# Demo, now with more words\n",
                f"{prefix}skills/demo/SKILL.md": self.base_skill_md + "\nMore guidance.\n",
            },
            "docs-only edit",
        )

    def _inspect_with_yaml(self, old: str, new: str, subpath: str) -> list[str]:
        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            return_value={"name": "demo", "description": "Demo skill"},
        ):
            return cb.inspect_plugin_diff(self.repo, old, new, subpath)

    def test_whole_repo_marketplace_root_marker_allows_docs_only_edit(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "root-marker", self.base)
        marker_base = _commit(self.repo, dict(self.ROOT_MARKER_FILES), "self-referencing marketplaces")
        docs_edit = self._docs_only_edit()
        self.assertEqual(_without_unread_text(self._inspect_with_yaml(marker_base, docs_edit, "")), [])

        # The headers did not change, so this does not need a YAML parser.
        with mock.patch.object(cb, "_load_yaml_no_dupes", return_value=None):
            self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, marker_base, docs_edit, "")), [])

        # A failed lookup still fails closed.
        reasons = cb.inspect_plugin_diff(self.repo, marker_base, "e" * 40, "")
        self.assertTrue(any("failed closed" in r for r in reasons), reasons)

    def test_subpath_marketplace_root_marker_allows_docs_only_edit(self) -> None:
        _git(self.repo, "checkout", "-q", "-B", "root-marker-sub", self.base)
        files = {f"plugin/{rel}": text for rel, text in self.ROOT_MARKER_FILES.items()}
        files["plugin/.claude-plugin/plugin.json"] = json.dumps({"name": "demo", "version": "1.0.0"})
        files["plugin/README.md"] = "# Plugin\n"
        files["plugin/skills/demo/SKILL.md"] = self.base_skill_md
        marker_base = _commit(self.repo, files, "subpath plugin with marketplaces")
        docs_edit = self._docs_only_edit("plugin/")
        self.assertEqual(_without_unread_text(self._inspect_with_yaml(marker_base, docs_edit, "plugin")), [])

    def test_root_marker_exemption_is_narrow(self) -> None:
        root_reason = "points to repository root"
        cases: list[tuple[str, dict[str, str], str]] = [
            (
                "unrecognized-location",
                {"docs/marketplace.json": json.dumps({"plugins": [{"name": "demo", "source": "./"}]})},
                root_reason,
            ),
            (
                "other-key",
                {
                    ".claude-plugin/marketplace.json": json.dumps(
                        {"plugins": [{"name": "demo", "source": "./", "homepage": "./"}]}
                    )
                },
                root_reason,
            ),
            (
                "plugin-root-set",
                {
                    ".claude-plugin/marketplace.json": json.dumps(
                        {"metadata": {"pluginRoot": "./"}, "plugins": [{"name": "demo", "source": "./"}]}
                    )
                },
                root_reason,
            ),
            (
                "local-source-extra-key",
                {
                    ".agents/plugins/marketplace.json": json.dumps(
                        {"plugins": [{"source": {"source": "local", "path": "./", "command": "run"}}]}
                    )
                },
                root_reason,
            ),
            (
                "plugins-not-a-list",
                {".claude-plugin/marketplace.json": json.dumps({"plugins": {"source": "./"}})},
                root_reason,
            ),
            (
                "runnable-root-reference",
                {
                    ".claude-plugin/plugin.json": json.dumps({"name": "demo", "hooks": "./"}),
                    ".claude-plugin/marketplace.json": self.ROOT_MARKER_FILES[".claude-plugin/marketplace.json"],
                },
                root_reason,
            ),
            (
                "malformed-marketplace",
                {".claude-plugin/marketplace.json": "{not json"},
                "unreadable or invalid config",
            ),
            (
                "duplicate-key-marketplace",
                {
                    ".claude-plugin/marketplace.json": (
                        '{"plugins": [{"name": "a", "source": "./hooks/run.sh"}], '
                        '"plugins": [{"name": "demo", "source": "./"}]}'
                    )
                },
                "duplicate JSON key",
            ),
            (
                "non-dict-metadata",
                {
                    ".claude-plugin/marketplace.json": json.dumps(
                        {"metadata": ["unexpected"], "plugins": [{"name": "demo", "source": "./"}]}
                    )
                },
                root_reason,
            ),
        ]
        for name, files, expected in cases:
            with self.subTest(case=name):
                _git(self.repo, "checkout", "-q", "-B", f"narrow-{name}", self.base)
                case_base = _commit(self.repo, files, f"{name} base")
                docs_edit = self._docs_only_edit()
                reasons = self._inspect_with_yaml(case_base, docs_edit, "")
                self.assertTrue(any(expected in r for r in reasons), reasons)

    def test_root_marker_old_and_new_versions_and_other_blocks(self) -> None:
        marker_rel = ".claude-plugin/marketplace.json"
        marker_text = self.ROOT_MARKER_FILES[marker_rel]

        # Marker added by the new version: the marketplace file itself still blocks.
        _git(self.repo, "checkout", "-q", "-B", "marker-added", self.base)
        added = _commit(self.repo, {marker_rel: marker_text}, "add marketplace")
        reasons = self._inspect_with_yaml(self.base, added, "")
        self.assertTrue(any(marker_rel in r for r in reasons), reasons)

        # Marker removed by the new version: the deletion still blocks.
        _git(self.repo, "rm", "-q", marker_rel)
        _git(self.repo, "commit", "-q", "-m", "remove marketplace")
        removed = _git(self.repo, "rev-parse", "HEAD")
        reasons = self._inspect_with_yaml(added, removed, "")
        self.assertTrue(any(marker_rel in r for r in reasons), reasons)

        # Runnable root reference only in the old version still blocks.
        _git(self.repo, "checkout", "-q", "-B", "old-root-ref", self.base)
        old_hooks = _commit(
            self.repo,
            {
                marker_rel: marker_text,
                ".claude-plugin/plugin.json": json.dumps({"name": "demo", "hooks": "./"}),
            },
            "old runnable root",
        )
        new_hooks = _commit(
            self.repo,
            {".claude-plugin/plugin.json": json.dumps({"name": "demo"})},
            "drop runnable root",
        )
        reasons = self._inspect_with_yaml(old_hooks, new_hooks, "")
        self.assertTrue(any("points to repository root" in r for r in reasons), reasons)

        # Changed executable mode next to a valid marker still blocks.
        _git(self.repo, "checkout", "-q", "-B", "marker-exec", self.base)
        marker_base = _commit(self.repo, {marker_rel: marker_text}, "marker base")
        exec_sha = _commit_index_blob(
            self.repo, marker_base, "README.md", "# Demo\n", "make README executable", mode="100755"
        )
        reasons = self._inspect_with_yaml(marker_base, exec_sha, "")
        self.assertTrue(any("executable file mode" in r for r in reasons), reasons)

        # External symlink target edited next to a valid subpath marker still blocks.
        _git(self.repo, "checkout", "-q", "-B", "marker-ext", self.base)
        ext_base = _commit(
            self.repo,
            {
                f"plugin/{marker_rel}": marker_text,
                "plugin/README.md": "# Plugin\n",
                "shared/notes.md": "# Shared\n",
            },
            "marker with external target",
            symlinks={"plugin/shared": "../shared"},
        )
        ext_edit = _commit(self.repo, {"shared/notes.md": "# Shared v2\n"}, "edit external target")
        reasons = self._inspect_with_yaml(ext_base, ext_edit, "plugin")
        self.assertTrue(any("external symlink target" in r for r in reasons), reasons)

        # Sibling non-root source next to a valid root marker still tracks that sibling target.
        _git(self.repo, "checkout", "-q", "-B", "marker-sibling", self.base)
        sibling_manifest = json.dumps(
            {
                "name": "demo",
                "plugins": [
                    {"name": "demo", "source": "./"},
                    {"name": "other", "source": "./extras/other"},
                ],
            },
            indent=2,
        )
        sib_base = _commit(
            self.repo,
            {marker_rel: sibling_manifest, "extras/other/README.md": "# Other\n"},
            "marker plus sibling source",
        )
        sib_edit = _commit(self.repo, {"extras/other/README.md": "# Other v2\n"}, "edit sibling target")
        reasons = self._inspect_with_yaml(sib_base, sib_edit, "")
        self.assertTrue(any("manifest-referenced path 'extras/other'" in r for r in reasons), reasons)

    def test_blocks_nested_capability_metadata_keys(self) -> None:
        benign_fm = "name: demo\ndescription: Demo\nmetadata:\n  author: someone\n  version: \"1.0\"\n  hermes:\n    tags:\n      - docs"
        parsed = {
            benign_fm: {
                "name": "demo",
                "description": "Demo",
                "metadata": {"author": "someone", "version": "1.0", "hermes": {"tags": ["docs"]}},
            },
            "name: demo\ndescription: Demo\nmetadata:\n  allowed-tools: Bash": {
                "name": "demo",
                "description": "Demo",
                "metadata": {"allowed-tools": "Bash"},
            },
            "name: demo\ndescription: Demo\nmetadata:\n  claude:\n    Allowed_Tools: Bash": {
                "name": "demo",
                "description": "Demo",
                "metadata": {"claude": {"Allowed_Tools": "Bash"}},
            },
            "name: demo\ndescription: Demo\nmetadata:\n  clients:\n    - tools: [Bash]": {
                "name": "demo",
                "description": "Demo",
                "metadata": {"clients": [{"tools": ["Bash"]}]},
            },
            "name: demo\ndescription: Demo\ncompatibility:\n  permissions: all": {
                "name": "demo",
                "description": "Demo",
                "compatibility": {"permissions": "all"},
            },
            "name: demo\ndescription: Demo\nmetadata:\n  openclaw:\n    install: brew foo": {
                "name": "demo",
                "description": "Demo",
                "metadata": {"openclaw": {"install": "brew foo"}},
            },
            "name: demo\ndescription: Demo\nmetadata:\n  mcp:\n    server: http://example.invalid": {
                "name": "demo",
                "description": "Demo",
                "metadata": {"mcp": {"server": "http://example.invalid"}},
            },
            "name: demo\ndescription: Demo\nmetadata:\n  shell: bash": {
                "name": "demo",
                "description": "Demo",
                "metadata": {"shell": "bash"},
            },
        }

        def fake_yaml(text: str, path: str) -> object:
            return parsed[text]

        def skill(fm: str, body: str = "# Demo\n") -> str:
            return f"---\n{fm}\n---\n\n{body}"

        _git(self.repo, "checkout", "-q", "-B", "meta-benign", self.base)
        benign_base = _commit(self.repo, {"skills/meta/SKILL.md": skill(benign_fm)}, "benign metadata")
        benign_edit = _commit(
            self.repo, {"skills/meta/SKILL.md": skill(benign_fm, "# Demo v2\n")}, "benign edit"
        )
        with mock.patch.object(cb, "_load_yaml_no_dupes", side_effect=fake_yaml):
            self.assertEqual(_without_unread_text(cb.inspect_plugin_diff(self.repo, benign_base, benign_edit, "")), [])

        for fm in [k for k in parsed if k != benign_fm]:
            for prefix, subpath in (("", ""), ("plugin/", "plugin")):
                with self.subTest(fm=fm, subpath=subpath):
                    rel = f"{prefix}skills/meta/SKILL.md"
                    _git(self.repo, "checkout", "-q", "-B", "meta-new", self.base)
                    old = _commit(self.repo, {rel: skill(benign_fm)}, "benign")
                    new = _commit(self.repo, {rel: skill(fm)}, "capability in new")
                    with mock.patch.object(cb, "_load_yaml_no_dupes", side_effect=fake_yaml):
                        reasons = cb.inspect_plugin_diff(self.repo, old, new, subpath)
                        self.assertTrue(
                            any("nested YAML frontmatter key" in r and "(new)" in r for r in reasons),
                            reasons,
                        )
                    # The same key in the old version only still holds auto-merge.
                    removed = _commit(self.repo, {rel: skill(benign_fm)}, "capability removed")
                    with mock.patch.object(cb, "_load_yaml_no_dupes", side_effect=fake_yaml):
                        reasons = cb.inspect_plugin_diff(self.repo, new, removed, subpath)
                        self.assertTrue(
                            any("nested YAML frontmatter key" in r and "(old)" in r for r in reasons),
                            reasons,
                        )

        # Malformed nested metadata YAML still holds auto-merge.
        _git(self.repo, "checkout", "-q", "-B", "meta-malformed", self.base)
        mal_base = _commit(self.repo, {"skills/meta/SKILL.md": skill(benign_fm)}, "benign base")
        mal_edit = _commit(
            self.repo,
            {
                "skills/meta/SKILL.md": (
                    "---\nname: demo\ndescription: Demo\nmetadata:\n  author: \"unclosed\n---\n\n# Demo\n"
                )
            },
            "malformed nested metadata",
        )
        with mock.patch.object(cb, "_load_yaml_no_dupes", side_effect=fake_yaml):
            reasons = cb.inspect_plugin_diff(self.repo, mal_base, mal_edit, "")
        self.assertTrue(any("malformed YAML" in r for r in reasons), reasons)

        # Flow-collection aliases and !!omap/!!pairs/!!set tags are rejected before PyYAML.
        for bad_fm in (
            "name: demo\ndescription: Demo\nmetadata: [&self [*self]]",
            "name: demo\ndescription: Demo\nmetadata: {\n  a: !!omap [{x: {allowed-tools: Bash}}]\n}",
            "name: demo\ndescription: Demo\nmetadata: {\n  a: !!set {allowed-tools}\n}",
            "name: demo\ndescription: Demo\nmetadata:\n  <<: *self",
        ):
            with self.subTest(bad_fm=bad_fm):
                err = cb._check_frontmatter(skill(bad_fm), "SKILL.md", require_frontmatter=True)
                self.assertIsNotNone(err)
                self.assertTrue(
                    "anchor/alias/tag" in (err or "") or "directive/tag/merge" in (err or ""),
                    err,
                )

        # Benign unquoted plain scalars containing bracketed/braced syntax must stay allowed.
        for benign_desc in (
            "Lint {*.js,*.ts} files in a repository",
            "Use GitHub alerts [!NOTE] and [!WARNING] in docs",
            "Highlight [**important**] notes in markdown",
            "Match glob patterns like [*.py] and [!test]",
            "Support Rust borrows [&str] and pointers [*const T]",
        ):
            with self.subTest(benign_desc=benign_desc):
                fm_text = f"name: demo\ndescription: {benign_desc}"
                with mock.patch.object(
                    cb,
                    "_load_yaml_no_dupes",
                    return_value={"name": "demo", "description": benign_desc},
                ):
                    self.assertIsNone(
                        cb._check_frontmatter(skill(fm_text), "SKILL.md", require_frontmatter=True)
                    )

        # Direct traversal checks: cyclic containers, aliased DAGs, non-str keys (e.g. !!binary),
        # tuple/set (!!omap/!!set), nested duplicate-key error propagation, and benign date scalars.
        cyclic: list[object] = []
        cyclic.append(cyclic)
        self.assertIn(
            "cyclic or aliased",
            cb._check_nested_frontmatter_value(cyclic, "metadata", "SKILL.md") or "",
        )

        shared = ["x"]
        self.assertIn(
            "cyclic or aliased",
            cb._check_nested_frontmatter_value([shared, shared], "metadata", "SKILL.md") or "",
        )

        self.assertIn(
            "unsupported YAML mapping key type 'bytes'",
            cb._check_nested_frontmatter_value({b"allowed-tools": "Bash"}, "metadata", "SKILL.md") or "",
        )
        self.assertIn(
            "unsupported YAML mapping key type 'int'",
            cb._check_nested_frontmatter_value({1: "x"}, "metadata", "SKILL.md") or "",
        )

        omap_like = [("x", {"allowed-tools": "Bash"})]
        self.assertIn(
            "unsupported YAML value type",
            cb._check_nested_frontmatter_value(omap_like, "metadata", "SKILL.md") or "",
        )
        self.assertIn(
            "unsupported YAML value type",
            cb._check_nested_frontmatter_value({"allowed-tools"}, "metadata", "SKILL.md") or "",
        )
        self.assertIsNone(
            cb._check_nested_frontmatter_value(
                {"updated": datetime.date(2026, 12, 26), "tags": ["a & b", "fast!"]},
                "metadata",
                "SKILL.md",
            )
        )

        with mock.patch.object(
            cb,
            "_load_yaml_no_dupes",
            side_effect=cb.CatalogError("SKILL.md: duplicate YAML key 'author'"),
        ):
            dupe_err = cb._check_frontmatter(skill(benign_fm), "SKILL.md", require_frontmatter=True)
        self.assertIn("duplicate YAML key", dupe_err or "")

    def test_blocks_client_config_json_in_data_dirs(self) -> None:
        for rel, subpath in (
            ("docs/settings.local.json", ""),
            ("examples/opencode.json", ""),
            ("references/claude_desktop_config.json", ""),
            ("plugin/docs/settings.local.json", "plugin"),
            ("plugin/examples/opencode.json", "plugin"),
        ):
            with self.subTest(rel=rel):
                _git(self.repo, "checkout", "-q", "-B", f"cfg-{rel.replace('/', '-')}", self.base)
                base_with_plugin = _commit(self.repo, {"plugin/README.md": "# Plugin\n"}, "plugin dir")
                added = _commit(self.repo, {rel: '{"permissions": {}}\n'}, "add config")
                reasons_add = cb.inspect_plugin_diff(self.repo, base_with_plugin, added, subpath)
                self.assertTrue(any("sensitive MCP/hooks/config file" in r for r in reasons_add), reasons_add)

                edited = _commit(self.repo, {rel: '{"permissions": {"allow": ["Bash(*)"]}}\n'}, "edit config")
                reasons_mod = cb.inspect_plugin_diff(self.repo, added, edited, subpath)
                self.assertTrue(any("sensitive MCP/hooks/config file" in r for r in reasons_mod), reasons_mod)

                _git(self.repo, "rm", "-q", rel)
                _git(self.repo, "commit", "-q", "-m", "remove config")
                removed = _git(self.repo, "rev-parse", "HEAD")
                reasons_del = cb.inspect_plugin_diff(self.repo, edited, removed, subpath)
                self.assertTrue(any("sensitive MCP/hooks/config file" in r for r in reasons_del), reasons_del)

        # An unchanged .claude/settings.local.json still tracks its referenced paths and flags symlinks.
        _git(self.repo, "checkout", "-q", "-B", "cfg-local-ref", self.base)
        ref_base = _commit(
            self.repo,
            {
                ".claude/settings.local.json": json.dumps(
                    {"hooks": {"PreToolUse": [{"command": "python3 ./docs/policy.json"}]}}
                ),
                "docs/policy.json": '{"allow": true}\n',
            },
            "unchanged settings.local.json referencing docs/policy.json",
        )
        ref_edit = _commit(self.repo, {"docs/policy.json": '{"allow": false}\n'}, "edit referenced policy")
        reasons_ref = cb.inspect_plugin_diff(self.repo, ref_base, ref_edit, "")
        self.assertTrue(any("manifest-referenced path 'docs/policy.json'" in r for r in reasons_ref), reasons_ref)

        _git(self.repo, "checkout", "-q", "-B", "cfg-local-symlink", self.base)
        sym_base = _commit(
            self.repo,
            {"README.md": "# Demo\n", "docs/real.json": "{}\n"},
            "symlinked settings.local.json",
            symlinks={".claude/settings.local.json": "../docs/real.json"},
        )
        sym_edit = _commit(self.repo, {"README.md": "# Demo v2\n"}, "benign edit")
        reasons_sym = cb.inspect_plugin_diff(self.repo, sym_base, sym_edit, "")
        self.assertTrue(any("symlinked manifest/hook/config file" in r for r in reasons_sym), reasons_sym)


if __name__ == "__main__":
    unittest.main()

"""Exercise plan-clear against independent local clones. No network or user hooks."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/plan-clear/scripts"
sys.path.insert(0, str(SCRIPTS))
import worktree

spec = importlib.util.spec_from_file_location("checkpoint", SCRIPTS / "__main__.py")
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.top)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": temp.name,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "user@example.invalid",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "user@example.invalid",
        }
        override = patch.dict(os.environ, env, clear=True)
        override.start()
        self.addCleanup(override.stop)
        self.source = self.top / "origin"
        self.git("init", "-b", "main", "origin")
        self.commit(self.source, ".gitignore", ".planning/\n*.ignored\n")
        self.commit(self.source, "base", "original\n")
        self.git("clone", "origin", "clone")
        self.git("-C", "clone", "worktree", "add", "-b", "wt/test", "../work", "origin/main")
        os.chdir(self.top / "work")
        self.commit(self.source, "base", "new\n")

    @staticmethod
    def git(*args):
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()

    @staticmethod
    def has_replay_preview():
        help_text = subprocess.run(
            ["git", "replay", "-h"], check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        return b"--ref-action" in help_text.stdout

    def commit(self, root, path, contents):
        (root / path).write_text(contents)
        self.git("-C", root, "add", "-f", "--", path)
        self.git("-C", root, "commit", "-m", path)

    def refused(self, why):
        before = self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")
        with self.assertRaisesRegex(worktree.Refusal, why):
            worktree.apply(worktree.preview(), lambda: None)
        self.assertEqual(before, (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")))

    def test_fast_forward(self):
        state = worktree.preview()
        self.assertEqual(state["action"], "fast-forward")
        self.assertEqual(Path("base").read_text(), "original\n")
        worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("-C", self.source, "rev-parse", "HEAD"))
        self.assertEqual(worktree.preview()["action"], "current")

    def test_current_rechecks_hold_and_plan_selection_after_remote_lookup(self):
        worktree.apply(worktree.preview(), lambda: None)
        state = worktree.preview()
        self.assertEqual(state["action"], "current")
        folder = Path(".planning/test")
        folder.mkdir(parents=True)
        task = folder / "task_plan.md"
        task.write_text("Continue the plan\n")
        (folder / ".attestation").write_text(hashlib.sha256(task.read_bytes()).hexdigest())
        name = "clear-" + "a" * 32 + ".json"
        receipt = {
            "git": state,
            "state": checkpoint.plan_state(folder)[0],
            "name": name,
            "sha": checkpoint.save(folder, name, {}),
        }
        remote_refs = worktree.remote_refs
        for path, reason in (
            (folder / "plan-clear.hold", "rollout hold"),
            (folder.parent / ".active_plan", "active plan pointer"),
        ):
            def change_during_lookup(*args, path=path, **kwargs):
                path.write_text("other\n")
                return remote_refs(*args, **kwargs)

            with (
                self.subTest(path=path),
                patch.object(worktree, "remote_refs", change_during_lookup),
                self.assertRaisesRegex(worktree.Refusal, reason),
            ):
                checkpoint.handle({"mode": "apply", "receipt": receipt})
            path.unlink()
        self.assertEqual(checkpoint.handle({"mode": "apply", "receipt": receipt}), {})

    def test_slow_update_gives_git_time_to_release_locks(self):
        state = worktree.preview()
        launch = subprocess.Popen
        with patch("worktree.subprocess.Popen") as start:

            def slow_merge(args, **kwargs):
                return start.return_value if args[1] == "merge" else launch(args, **kwargs)

            start.side_effect = slow_merge
            process = start.return_value.__enter__.return_value
            process.communicate.side_effect = subprocess.TimeoutExpired("git merge", 480)
            with self.assertRaisesRegex(worktree.Refusal, "Git update interrupted"):
                worktree.apply(state, lambda: None)
            self.assertGreater(process.communicate.call_args.kwargs["timeout"], 120)
            process.terminate.assert_called_once_with()
            process.wait.assert_called_once_with(timeout=15)
            process.kill.assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])

    def test_two_local_commits_are_rebased(self):
        self.commit(Path.cwd(), "mine", "one\n")
        self.commit(Path.cwd(), "mine", "two\n")
        self.git("config", "rebase.autoStash", "true")
        if not self.has_replay_preview():
            self.refused("lacks replay")
            return
        state = worktree.preview()
        self.assertEqual(state["action"], "rebase")
        worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD~2"), state["target"])
        self.assertEqual(Path("mine").read_text(), "two\n")
        self.assertEqual(Path("base").read_text(), "new\n")

    def stop_rebase(self, backend):
        self.commit(Path.cwd(), "base", "mine\n")
        self.git("fetch", "origin", "main")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("rebase", f"--{backend}", "origin/main")
        self.assertEqual(self.git("status", "--porcelain"), "UU base")

    def test_clean_after_resolving_rebase_conflict(self):
        for checkout in ("clone", "work"):
            with self.subTest(checkout=checkout):
                os.chdir(self.top / checkout)
                branch = self.git("symbolic-ref", "HEAD")
                self.stop_rebase("merge")
                Path("base").write_text("resolved\n")
                self.git("add", "--", "base")
                self.git("-c", "core.editor=true", "rebase", "--continue")
                self.assertEqual(worktree.clean(), (branch, self.git("rev-parse", "HEAD")))

    def test_clean_refuses_stopped_rebases(self):
        for backend, checkout in (("merge", "clone"), ("apply", "work")):
            with self.subTest(backend=backend):
                os.chdir(self.top / checkout)
                self.stop_rebase(backend)
                with self.assertRaisesRegex(worktree.Refusal, rf"Git operation in progress \(rebase-{backend}\)"):
                    worktree.clean()

    def test_conflict(self):
        self.commit(Path.cwd(), "base", "mine\n")
        self.refused("conflict")
        self.assertEqual(Path("base").read_text(), "mine\n")

    def test_conflict_hidden_by_last_commit(self):
        self.commit(Path.cwd(), "base", "mine\n")
        self.commit(Path.cwd(), "base", "original\n")
        self.refused("conflict")

    def test_dirty_and_untracked(self):
        Path("draft").write_text("untracked")
        self.refused("dirty")
        self.commit(Path.cwd(), "draft", "tracked")
        Path("base").write_text("changed")
        self.refused("dirty")
        self.git("add", "base")
        self.refused("dirty")

    def test_published_branch_without_own_commits(self):
        self.git("-C", self.source, "branch", "wt/test", "HEAD^")
        self.refused("pushed branch")

    def test_partially_published_under_another_name(self):
        self.commit(Path.cwd(), "mine", "one\n")
        self.git("-C", self.source, "fetch", str(Path.cwd()), "HEAD:refs/heads/other")
        self.commit(Path.cwd(), "mine", "two\n")
        self.refused("pushed commit")

    def test_unchecked_push_destinations_stop_even_a_fast_forward(self):
        elsewhere = self.top / "published.git"
        self.git("clone", "--bare", ".", elsewhere)
        self.assertEqual(self.git("-C", elsewhere, "rev-parse", "wt/test"), self.git("rev-parse", "HEAD"))
        for key in ("branch.wt/test.pushRemote", "remote.pushDefault", "branch.wt/test.remote"):
            with self.subTest(key=key):
                self.git("config", key, elsewhere.as_uri())
                self.refused("unchecked")
                self.git("config", "--unset", key)

    def test_publication_settings_rechecked_before_apply(self):
        state = worktree.preview()
        self.git("config", "branch.wt/test.pushRemote", "unlisted")
        with self.assertRaisesRegex(worktree.Refusal, "unchecked"):
            worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])

    def test_unchecked_merge_ref_stops_replay(self):
        self.commit(Path.cwd(), "mine", "local")
        self.git("config", "branch.wt/test.merge", "refs/custom/review")
        self.refused("unchecked")

    def test_published_ancestor_in_remote_tags_and_pull_requests(self):
        self.commit(Path.cwd(), "mine", "published")
        head = self.git("rev-parse", "HEAD")
        self.git("tag", "-a", "release", "-m", "release", head)
        self.commit(Path.cwd(), "mine", "local")
        for ref in ("refs/tags/release", "refs/tags/light", "refs/pull/13/head"):
            with self.subTest(ref=ref):
                source = "refs/tags/release" if ref.endswith("release") else head
                self.git("-C", self.source, "fetch", "--no-tags", Path.cwd(), f"{source}:{ref}")
                self.assertEqual(self.git("-C", self.source, "rev-parse", ref + "^{}"), head)
                self.refused("pushed commit")
                self.git("-C", self.source, "update-ref", "-d", ref)

    def test_fetching_a_tagged_remote_tip_never_installs_a_ref(self):
        if not self.has_replay_preview():
            self.skipTest("needs Git replay preview")
        self.commit(Path.cwd(), "mine", "local")
        release = self.git("-C", self.source, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "release")
        self.git("-C", self.source, "tag", "-a", "release", "-m", "release", release)
        before = self.git("for-each-ref")
        state = worktree.preview()
        self.assertEqual(state["action"], "rebase")
        self.assertEqual(self.git("for-each-ref"), before)

    def test_only_remote_head_names_the_default_branch(self):
        self.git("-C", self.source, "branch", "-m", "trunk")
        self.git("-C", self.source, "branch", "maintenance", "HEAD^")
        self.git("-C", self.source, "symbolic-ref", "refs/heads/zz", "refs/heads/maintenance")
        state = worktree.preview()
        self.assertEqual(state["upstream"], "origin/trunk")
        self.assertEqual(state["action"], "fast-forward")

    def test_rebase_refreshes_clean_stat_data_but_preserves_real_edits(self):
        if not self.has_replay_preview():
            self.skipTest("needs Git replay preview")
        self.commit(Path.cwd(), "mine", "local")
        state = worktree.preview()
        Path("base").write_text("draft\n")
        with self.assertRaisesRegex(worktree.Refusal, "dirty"):
            worktree.apply(state, lambda: None)
        self.assertEqual(Path("base").read_text(), "draft\n")
        Path("base").write_text("original\n")
        os.utime("base", (1, 1))
        worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD"), state["new"])
        self.assertEqual(Path("base").read_text(), "new\n")

    def test_rebase_keeps_a_commit_made_during_index_refresh(self):
        if not self.has_replay_preview():
            self.skipTest("needs Git replay preview")
        self.commit(Path.cwd(), "mine", "local")
        state = worktree.preview()
        self.assertEqual(state["action"], "rebase")
        original_git = worktree.git

        def commit_during_refresh(*args, **kwargs):
            result = original_git(*args, **kwargs)
            if args == ("update-index", "--refresh"):
                self.commit(Path.cwd(), "late", "concurrent work")
            return result

        with (
            patch.object(worktree, "git", commit_during_refresh),
            self.assertRaisesRegex(worktree.Refusal, "worktree changed"),
        ):
            worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD^"), state["head"])
        self.assertEqual(self.git("show", "HEAD:late"), "concurrent work")

    def test_remote_inventory_can_take_longer_than_local_commands(self):
        self.commit(Path.cwd(), "mine", "local")
        launch = subprocess.Popen
        limits = {}

        def measure(args, **kwargs):
            proc = launch(args, **kwargs)
            communicate = proc.communicate

            def timed(*values, timeout):
                limits[args[1]] = timeout
                return communicate(*values, timeout=timeout)

            proc.communicate = timed
            return proc

        with patch("worktree.subprocess.Popen", side_effect=measure):
            worktree.preview()
        self.assertGreater(limits["ls-remote"], 30)
        self.assertGreater(limits["fetch"], 30)
        self.assertEqual(limits["status"], 30)

    def test_detached(self):
        self.git("switch", "--detach")
        self.refused("detached")

    def test_git_operation(self):
        gitdir = Path(self.git("rev-parse", "--absolute-git-dir"))
        (gitdir / "MERGE_HEAD").write_text(self.git("rev-parse", "HEAD") + "\n")
        self.refused("MERGE_HEAD")

    def test_new_edits_abort_apply(self):
        state = worktree.preview()
        Path("new").write_text("after preview")
        with self.assertRaisesRegex(worktree.Refusal, "dirty"):
            worktree.apply(state, lambda: None)
        self.assertEqual(Path("base").read_text(), "original\n")

    def test_branch_published_between_preview_and_apply(self):
        state = worktree.preview()
        self.git("-C", self.source, "branch", "wt/test", "HEAD^")
        with self.assertRaisesRegex(worktree.Refusal, "pushed"):
            worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])

    def test_target_moves_during_preview(self):
        state = worktree.preview()
        self.commit(self.source, "extra", "more")
        with self.assertRaisesRegex(worktree.Refusal, "remote branches changed"):
            worktree.apply(state, lambda: None)
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])

    def test_hidden_edits_and_ignore_changes(self):
        self.commit(self.source, ".gitignore", "*.ignored\n")
        self.refused("ignore rules")
        self.git("update-index", "--assume-unchanged", "base")
        Path("base").write_text("hidden")
        self.refused("hidden")
        self.assertEqual(Path("base").read_text(), "hidden")

    def test_case_variant_cannot_change_the_plan_folder(self):
        (self.source / ".PLANNING").mkdir()
        self.commit(self.source, ".PLANNING/note", "new plan")
        self.refused("plan folder")

    def test_case_variant_cannot_change_the_ignore_file(self):
        self.commit(self.source, ".GitIgnore", "different\n")
        self.refused("ignore rules")

    def test_ignored_collision_after_preview(self):
        self.commit(self.source, "local.ignored", "theirs")
        if self.has_replay_preview():
            self.commit(Path.cwd(), "mine", "mine")
        state = worktree.preview()
        Path("local.ignored").write_text("ours")
        with self.assertRaisesRegex(worktree.Refusal, "ignored"):
            worktree.apply(state, lambda: None)
        self.assertEqual(Path("local.ignored").read_text(), "ours")
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])

    def test_ignored_collision(self):
        name = "local\rfile.ignored"
        self.commit(self.source, name, "theirs")
        Path(name).write_text("ours")
        self.refused("ignored")
        self.assertEqual(Path(name).read_text(), "ours")

    def test_tracked_deletion(self):
        self.git("-C", self.source, "mv", "base", "moved")
        self.git("-C", self.source, "commit", "-m", "rename")
        self.refused("remove")

    def test_gitlink_changes_are_never_installed_even_when_hidden(self):
        before = self.git("rev-parse", "HEAD")
        self.git("-C", self.source, "update-index", "--add", "--cacheinfo", f"160000,{before},vendor")
        self.git("-C", self.source, "commit", "-m", "track submodule")
        self.git("config", "diff.ignoreSubmodules", "all")
        self.refused("submodule")
        with self.assertRaisesRegex(worktree.Refusal, "remove|submodule"):
            worktree.check_paths(self.git("-C", self.source, "rev-parse", "HEAD"), before)

    def test_replay_refuses_signing_policy_and_signed_history(self):
        self.commit(Path.cwd(), "local", "to replay")
        self.git("config", "commit.gpgSign", "true")
        self.refused("sign")
        self.git("config", "commit.gpgSign", "false")
        # Exercise signature detection with a synthetic commit header and no signing program.
        raw = self.git("cat-file", "commit", "HEAD").replace("\n\n", "\ngpgsig synthetic\n\n", 1)
        signed = worktree.git("hash-object", "-t", "commit", "-w", "--stdin", stdin=raw + "\n")
        self.git("switch", "-c", "wt/another", signed)
        self.commit(Path.cwd(), "another", "unsigned tip")
        self.refused("sign")

    def test_checkpoint_escapes_truncated_unicode(self):
        plan = Path(".planning/test")
        plan.mkdir(parents=True)
        data = {"description": "truncated\ud83d"}
        name = "clear-" + "a" * 32 + ".json"
        checkpoint.save(plan, name, data)
        self.assertEqual(json.loads((plan / name).read_bytes()), data)

    def test_checkpoint_is_private_and_bound_to_saved_bytes(self):
        plan = Path(".planning/one")
        plan.mkdir(parents=True)
        task = plan / "task_plan.md"
        task.write_text("Read the standing rules\n")
        (plan / ".attestation").write_text(hashlib.sha256(task.read_bytes()).hexdigest())
        old = task.stat()
        transcript = self.top / "old.jsonl"
        message = "  Keep “this”   exactly\n#2\n"
        transcript.write_text(
            json.dumps(
                {
                    "type": "user",
                    "origin": {"kind": "human"},
                    "message": {"content": message},
                    "timestamp": "2025-01-01T11:00:00.005Z",
                }
            )
            + "\n"
        )
        request = {
            "mode": "prepare",
            "session": "old",
            "transcript": str(transcript),
            "tokens": 26,
            "inventory": {"session_crons": [{"id": "c"}], "background_tasks": [{"id": "t"}]},
        }
        self.assertFalse(checkpoint.handle(dict(request, dry=True))["stale"])
        self.assertFalse(list(plan.glob("clear*")))
        receipt = checkpoint.handle(dict(request, dry=False))
        note = plan / receipt["name"]
        saved = json.loads(note.read_bytes())
        self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved["owner"][0]["messages"], [message])
        self.assertEqual(saved["session_crons"], [{"id": "c"}])
        self.assertEqual(saved["background_tasks"], [{"id": "t"}])
        self.assertEqual(saved["git"]["head"], self.git("rev-parse", "HEAD"))
        with self.assertRaises(FileExistsError):
            checkpoint.save(plan, note.name, {})
        with self.assertRaisesRegex(worktree.Refusal, "worktree moved"):
            checkpoint.handle({"mode": "verify", "receipt": receipt})
        note.write_text("changed")
        with self.assertRaisesRegex(worktree.Refusal, "saved facts changed"):
            checkpoint.handle({"mode": "apply", "receipt": receipt})
        self.assertEqual(self.git("rev-parse", "HEAD"), saved["git"]["head"])
        self.assertEqual(task.stat().st_mtime_ns, old.st_mtime_ns)
        self.assertEqual(task.read_text(), "Read the standing rules\n")

    def test_hold_or_plan_change_during_remote_check_stops_update(self):
        def prepare_receipt(local):
            if local:
                self.commit(Path.cwd(), "mine", "local work\n")
            folder = Path(".planning/test")
            folder.mkdir(parents=True, exist_ok=True)
            task = folder / "task_plan.md"
            task.write_text("Plan for a test rollout\n")
            (folder / ".attestation").write_text(hashlib.sha256(task.read_bytes()).hexdigest())
            transcript = self.top / "old.jsonl"
            transcript.write_text(
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": "2020-01-01T00:00:01Z",
                        "message": {"content": "Test"},
                    }
                )
                + "\n"
            )
            return (
                folder,
                checkpoint.handle(
                    {
                        "mode": "prepare",
                        "session": "old",
                        "transcript": str(transcript),
                        "tokens": 33000,
                        "inventory": {"background_tasks": [], "session_crons": []},
                        "dry": False,
                    }
                ),
            )

        folder, receipt = prepare_receipt(False)
        state = receipt["git"]
        self.assertEqual(state["action"], "fast-forward")
        hold = folder / "plan-clear.hold"
        original_remote = worktree.remote_refs

        def hold_during_remote(*args, **kwargs):
            hold.write_text("synthetic rollout\n")
            return original_remote(*args, **kwargs)

        with (
            patch.object(worktree, "remote_refs", side_effect=hold_during_remote),
            self.assertRaisesRegex(worktree.Refusal, "rollout hold"),
        ):
            checkpoint.handle({"mode": "apply", "receipt": receipt})
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])
        hold.unlink()

        saved_path = folder / receipt["name"]
        saved_bytes = saved_path.read_bytes()

        def mutate_saved_during_remote(*args, **kwargs):
            saved_path.write_bytes(saved_bytes + b" ")
            return original_remote(*args, **kwargs)

        with (
            patch.object(worktree, "remote_refs", side_effect=mutate_saved_during_remote),
            self.assertRaisesRegex(worktree.Refusal, "plan or saved facts changed"),
        ):
            checkpoint.handle({"mode": "apply", "receipt": receipt})
        self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])
        saved_path.write_bytes(saved_bytes)

        with self.subTest(action="rebase"):
            if not self.has_replay_preview():
                self.skipTest("needs Git replay preview")
            folder, receipt = prepare_receipt(True)
            state = receipt["git"]
            self.assertEqual(state["action"], "rebase")
            with (
                patch.object(worktree, "remote_refs", side_effect=hold_during_remote),
                self.assertRaisesRegex(worktree.Refusal, "rollout hold"),
            ):
                checkpoint.handle({"mode": "apply", "receipt": receipt})
            self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])
            hold.unlink()

            original_git = worktree.git

            def hold_during_refresh(*args, **kwargs):
                if args[:2] == ("update-index", "--refresh"):
                    hold.write_text("late rollout\n")
                return original_git(*args, **kwargs)

            with (
                patch.object(worktree, "git", side_effect=hold_during_refresh),
                self.assertRaisesRegex(worktree.Refusal, "rollout hold"),
            ):
                checkpoint.handle({"mode": "apply", "receipt": receipt})
            self.assertEqual(self.git("rev-parse", "HEAD"), state["head"])
            hold.unlink()


class PlanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temp.name)
        clean_environment = patch.dict(os.environ, {}, clear=True)
        clean_environment.start()
        self.addCleanup(clean_environment.stop)
        self.plan = Path(".planning/test")
        self.plan.mkdir(parents=True)
        self.task = self.plan / "task_plan.md"
        self.task.write_text("Next step\n")
        (self.plan / ".attestation").write_text(hashlib.sha256(self.task.read_bytes()).hexdigest())

    def test_binding_prevents_crossover(self):
        (self.plan.parent / ".active_plan").write_text("test")
        other = self.plan.parent / "another"
        other.mkdir()
        (other / "task_plan.md").write_text("Other")
        with self.assertRaisesRegex(worktree.Refusal, "PLAN_ID"):
            checkpoint.selected()
        os.environ["PLAN_ID"] = "test"
        self.assertEqual(checkpoint.selected(), self.plan.resolve())
        for invalid in ("../test", "not-there", ".", "a/b"):
            os.environ["PLAN_ID"] = invalid
            with self.assertRaises(worktree.Refusal):
                checkpoint.selected()
        os.environ["PLAN_ID"] = "test"
        os.environ["PWF_PLAN_ROOT"] = "elsewhere"
        with self.assertRaisesRegex(worktree.Refusal, "PWF_PLAN_ROOT"):
            checkpoint.selected()

    def test_links_hold_and_attestation(self):
        (self.plan.parent / "linked").symlink_to(self.plan.resolve())
        os.environ["PLAN_ID"] = "linked"
        with self.assertRaisesRegex(worktree.Refusal, "linked"):
            checkpoint.selected()
        self.task.write_text("changed")
        with self.assertRaisesRegex(worktree.Refusal, "attestation"):
            checkpoint.plan_state(self.plan)
        (self.plan / "plan-clear.hold").touch()
        with self.assertRaisesRegex(worktree.Refusal, "hold"):
            checkpoint.plan_state(self.plan)

    def test_answers_messages_and_compaction(self):
        texts = ["first\n", "second  line"]
        answer = {"answers": {"Which?": " A  +  B "}}
        rows = [
            {"type": "system", "message": "status"},
            {
                "type": "user",
                "origin": {"kind": "human"},
                "message": {"content": [{"type": "text", "text": t} for t in texts]},
            },
            {"type": "user", "origin": {"kind": "plugin"}, "message": {"content": "fake"}},
            {"type": "user", "message": {"content": "summary"}, "isCompactSummary": True},
            {"type": "user", "message": {"content": "sidechain"}, "isSidechain": True},
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "AskUserQuestion", "id": "q"}]},
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "q", "content": "rendered"}]},
                "toolUseResult": answer,
            },
        ]
        path = Path("old.jsonl")
        path.write_text(
            "".join(json.dumps(dict(row, timestamp="2025-01-01T11:00:00.015Z")) + "\n" for row in rows)
        )
        message, result = list(checkpoint.owner_events(path, "old"))
        self.assertEqual(message["messages"], texts)
        self.assertEqual(result["answer"], answer)
        with self.assertRaises(worktree.Refusal):
            list(checkpoint.owner_events(path, "wrong"))

    def test_human_queued_during_a_tool_step(self):
        text = "  keep  the new request intact\n"
        queued = {
            "type": "queued_command",
            "humanTurn": True,
            "commandMode": "prompt",
            "origin": {"kind": "human"},
            "prompt": text,
        }
        row = {"type": "attachment", "timestamp": "2025-01-01T11:00:00.005Z", "attachment": queued}
        rows = [
            {"type": "assistant", "message": {"content": []}},
            dict(row, isSidechain=True),
            dict(row, isMeta=True),
            dict(row, attachment=dict(queued, origin={"kind": "plugin"})),
            dict(row, attachment=dict(queued, type="nested_memory")),
            row,
            dict(row, attachment=dict(queued, prompt=[{"type": "text", "text": text}])),
        ]
        path = Path("old.jsonl")
        path.write_text("".join(json.dumps(item) + "\n" for item in rows))
        self.assertEqual([e["messages"] for e in checkpoint.owner_events(path, "old")], [[text], [text]])
        os.utime(self.task, (1, 1))
        with patch.object(worktree, "preview", return_value={"remote": "origin"}):
            request = {"mode": "prepare", "session": "old", "transcript": str(path), "dry": True}
            self.assertTrue(checkpoint.handle(request)["stale"])

    def test_typed_rejection_feedback_without_generic_tool_errors(self):
        feedback = "Please  leave the file alone\n"
        error = {"type": "tool_result", "tool_use_id": "w", "is_error": True, "content": "error"}
        row = {"type": "user", "timestamp": "2025-01-01T11:00:00Z", "message": {"content": [error]}}
        rejected = dict(
            row,
            feedbackTyped=True,
            holdsPersonsWords=True,
            userFeedback=feedback,
            toolDenialKind="user-rejected",
            permissionDecision={"decision": "reject", "source": "user_reject"},
        )
        path = Path("old.jsonl")
        rows = [row, dict(row, toolUseResult="error"), rejected]
        path.write_text("".join(json.dumps(item) + "\n" for item in rows))
        (event,) = checkpoint.owner_events(path, "old")
        self.assertEqual(event["messages"], [feedback])
        self.assertEqual(event["timeMs"], 1735729200000)

    def test_multiple_answers_in_one_message(self):
        calls = [{"type": "tool_use", "name": "AskUserQuestion", "id": key} for key in ("a", "b")]
        replies = [{"type": "tool_result", "tool_use_id": key, "content": key + "  \n"} for key in ("a", "b")]
        rows = [
            {"type": "assistant", "message": {"content": calls}},
            {"type": "user", "message": {"content": replies}, "timestamp": "2025-01-01T11:00:00Z"},
        ]
        path = Path("old.jsonl")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        (saved,) = checkpoint.owner_events(path, "old")
        self.assertEqual(saved["answers"], replies)

    def test_owner_time_with_whole_seconds_still_requires_a_zone(self):
        path = Path("old.jsonl")
        row = {"type": "user", "message": {"content": "Keep me"}}
        for stamp in ("2025-01-01T11:00:00Z", "2025-01-01T12:00:00+01:00"):
            path.write_text(json.dumps(dict(row, timestamp=stamp)))
            (event,) = checkpoint.owner_events(path, "old")
            self.assertEqual(event["timestamp"], stamp)
            self.assertEqual(event["timeMs"], 1735729200000)
        for stamp in ("2025-01-01T11:00:00", "2025-01-01T11:00:00.000"):
            path.write_text(json.dumps(dict(row, timestamp=stamp)))
            with self.assertRaises(ValueError):
                list(checkpoint.owner_events(path, "old"))

    def test_empty_or_header_only_transcript_stops_the_clear(self):
        path = Path("old.jsonl")
        for text in ("", '{"type":"system","message":"starting"}\n'):
            path.write_text(text)
            with self.assertRaisesRegex(worktree.Refusal, "no saved conversation"):
                list(checkpoint.owner_events(path, "old"))

    def test_stale_plan_needs_a_fresh_append(self):
        log = self.plan / "progress.md"
        log.write_text("Existing note\n")
        for path in [log, self.task]:
            os.utime(path, (1, 1))
        path = Path("old.jsonl")
        path.write_text(
            json.dumps(
                {"type": "user", "message": {"content": "Request"}, "timestamp": "2025-01-01T11:00:00.005Z"}
            )
        )
        request = {"mode": "prepare", "session": "old", "transcript": str(path), "dry": True}
        with (
            patch.object(worktree, "preview", return_value={"remote": "origin"}),
            patch.object(checkpoint, "pull_requests", return_value={"source": "GitHub"}),
        ):
            result = checkpoint.handle(request)
            self.assertTrue(result["stale"])
            marker = result["marker"]
            request["proof"] = {"state": result["state"], "marker": marker, "asked": 2000}
            for text in ["Existing note\n", "Existing note\n" + marker, "Replaced an old note\n" + marker]:
                log.write_text(text)
                with self.assertRaisesRegex(worktree.Refusal, "not confirmed"):
                    checkpoint.handle(request)
            log.write_text("Existing note\nRecorded the request.\n" + marker + "\n")
            self.assertFalse(checkpoint.handle(request)["stale"])
            self.assertFalse(list(self.plan.glob("clear*")))

    def test_open_pull_requests_all_pages_or_stop(self):
        def pr(n):
            return {"number": n, "title": "one", "head": {"ref": "feature", "sha": "a" * 40}}

        with patch.object(checkpoint, "git", return_value="git@github.com:acme/repo.git"):
            with patch.object(checkpoint, "run", return_value=json.dumps([[pr(1)], [pr(2)]])) as run:
                self.assertEqual([p["number"] for p in checkpoint.pull_requests("origin")["open"]], [1, 2])
                self.assertIn("repos/acme/repo/pulls?state=open&per_page=100", run.call_args.args)
            with (
                patch.object(checkpoint, "run", side_effect=worktree.Refusal("gh api failed")),
                self.assertRaisesRegex(worktree.Refusal, "gh api failed"),
            ):
                checkpoint.pull_requests("origin")

    def test_unignored_checkpoint_refused(self):
        with (
            patch.object(checkpoint, "git", side_effect=worktree.Refusal("check failed")),
            self.assertRaisesRegex(worktree.Refusal, "ignored"),
        ):
            checkpoint.save(self.plan, "clear-" + "a" * 32 + ".json", {})
        self.assertFalse(list(self.plan.glob("clear*")))


if __name__ == "__main__":
    unittest.main()

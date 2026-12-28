from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
            ("one\n" + "x" * tv.MAX_REQUEST_CHARS + "\n", "longer than"),
            ("one\nfamily 👩\u200d👧, ünïcode, 漢字 ✔️\n", None),
        ):
            with self.subTest(text=text[:20]):
                got = tv.unreadable(self.request({"a.md": text}))
                self.assertEqual(got is None, problem is None, got)
                if problem:
                    self.assertIn(problem, got)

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
        unread = [f"{cb.UNREAD_TEXT_REASON}: a.md"]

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

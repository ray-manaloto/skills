"""The reader on pc, with a stand-in for the Codex command."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import read_with_codex as rc
import text_verdicts as tv

REQUEST = {
    "prompt": tv.PROMPT_ID,
    "plugin": "demo",
    "files": [{"path": "a.md", "diff": "@@ -1 +1,2 @@\n one\n+more\n"}],
}
CLEAN = {"files": [{"path": "a.md", "change": "x", "verdict": "harmless", "findings": []}]}


def events(answer: object, *extra: dict, end: str = "turn.completed") -> str:
    items = [*extra, {"type": "agent_message", "text": answer if isinstance(answer, str) else json.dumps(answer)}]
    rows = [*({"type": "item.completed", "item": item} for item in items), {"type": end}]
    return "a log line\n" + "\n".join(json.dumps(row) for row in rows) + "\n"


class ReadWithCodexTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.answers = Path(tmp.name)

    def read(self, stdout: str, code: int = 0) -> tuple[dict, mock.Mock]:
        done = subprocess.CompletedProcess([], code, stdout, "")
        with (
            mock.patch.object(rc.subprocess, "run", return_value=done) as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return rc.read("demo.1", REQUEST, self.answers), run

    def test_a_clean_answer_is_kept_and_not_asked_for_again(self) -> None:
        result, run = self.read(events(CLEAN, {"type": "reasoning"}))
        self.assertEqual(result, {"answer": CLEAN})
        command, sent = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(json.loads(sent["input"]), REQUEST)
        self.assertLessEqual(set(sent["env"]), {"PATH", "HOME", "CODEX_HOME"})
        self.assertIn("--ignore-user-config", command)
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        result, run = self.read("")
        self.assertEqual(result, {"answer": CLEAN})
        run.assert_not_called()

    def test_an_answer_after_a_tool_call_does_not_count(self) -> None:
        for kind in ("tool_call", "command_execution", "mcp_tool_call", "web_search", "something_new"):
            with self.subTest(kind=kind), self.assertRaises(rc.Unusable):
                rc.final_answer(events(CLEAN, {"type": kind}))

    def test_a_message_before_an_error_is_no_answer(self) -> None:
        rows = events(CLEAN).split("\n")
        for late in ({"type": "error", "message": "x"}, {"type": "item.completed", "item": {"type": "error"}}):
            with self.subTest(late=late), self.assertRaises(rc.Unusable):
                rc.final_answer("\n".join([*rows[:-2], json.dumps(late), *rows[-2:]]))

    def test_a_slow_plugin_holds_up_nothing_else(self) -> None:
        requests = {name: {**REQUEST, "plugin": name} for name in ("a-slow", "b", "c")}
        now = [0.0]

        def ask(request: dict) -> object:
            now[0] += 100
            if request["plugin"] == "a-slow":
                now[0] += rc.READING_TIME_S
                raise rc.Unavailable("TimeoutExpired")
            return CLEAN

        with (
            mock.patch.object(rc, "ask", side_effect=ask),
            mock.patch.object(rc, "AT_ONCE", 1),
            mock.patch.object(rc.time, "monotonic", side_effect=lambda: now[0]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            first = rc.read_all(requests, self.answers)
            self.assertFalse(any("answer" in result for result in first.values()))
            second = rc.read_all(requests, self.answers)
        done = {name: "answer" in second[tv.digest(request)] for name, request in requests.items()}
        self.assertEqual(done, {"a-slow": False, "b": True, "c": True})

    def test_only_one_large_plugin_is_read_in_an_hour_and_updates_go_first(self) -> None:
        def files(plugin: str, count: int) -> dict[str, dict]:
            return {f"{plugin}.files.{i}": {**REQUEST, "plugin": plugin, "kind": tv.ALL_FILES, "part": i} for i in range(count)}

        requests = {**files("big", rc.LARGE + 2), **files("large", rc.LARGE + 1), **files("small", rc.LARGE), "z.1": REQUEST}
        for expected in ({"z.1", *files("small", rc.LARGE), *files("large", rc.LARGE + 1)}, set(files("big", rc.LARGE + 2)), set()):
            asked: list[dict] = []
            with (
                mock.patch.object(rc, "ask", side_effect=lambda request, asked=asked: asked.append(request) or CLEAN),
                mock.patch.object(rc, "AT_ONCE", 1),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc.read_all(requests, self.answers)
            self.assertCountEqual(asked, [requests[name] for name in expected])
            self.assertTrue("z.1" not in expected or asked[0] == REQUEST)

    def test_an_unusable_answer_is_asked_for_three_times_at_most(self) -> None:
        for bad in ("no json", {"files": []}, {**CLEAN, "approved": True}, []):
            with self.subTest(bad=bad):
                for calls in (1, 1, 1, 0, 0):
                    result, run = self.read(events(bad))
                    self.assertEqual(run.call_count, calls)
                    self.assertNotIn("answer", result)
                    self.assertIn("Codex: ", result["problem"])
                next(self.answers.glob("*.json")).unlink()

    def test_an_outage_is_tried_again_every_hour(self) -> None:
        for _ in range(5):
            for stdout, code in (("", 1), (events(CLEAN, end="turn.failed"), 0)):
                result, run = self.read(stdout, code)
                self.assertEqual((run.call_count, "answer" in result), (1, False))

    def test_every_answer_gets_its_turn_when_not_all_of_them_fit(self) -> None:
        big = {"answer": "x" * (rc.MAX_PAYLOAD_BYTES * 2 // 3)}
        results = {"1": dict(big), "2": dict(big), "3": dict(big), "4": {"problem": "z"}}
        seen = []
        for _hour in range(6):
            with contextlib.redirect_stdout(io.StringIO()):
                payload, sent = rc.pack(results)
            self.assertLessEqual(len(json.dumps(payload)), rc.MAX_PAYLOAD_BYTES)
            self.assertEqual(payload["problems"], {"4": "z"})
            for digest in sent:
                results[digest]["sent"] = results[digest].get("sent", 0) + 1
            seen += payload["answers"]
        self.assertEqual(sorted(seen), ["1", "1", "2", "2", "3", "3"])

    def test_answers_go_before_problems_and_what_is_read_later_is_not_sent(self) -> None:
        late = {"problem": "Codex: no time left in this hour", "later": True}
        results = {f"p{i}": {"problem": "x" * 50} for i in range(2000)} | {"a": {"answer": CLEAN}} | {f"l{i}": late for i in range(9)}
        with contextlib.redirect_stdout(io.StringIO()):
            payload, sent = rc.pack(results)
            result = rc.read("demo.1", REQUEST, self.answers, float("-inf"))
        self.assertEqual((payload["answers"], sent[0]), ({"a": CLEAN}, "a"))
        self.assertTrue(payload["problems"])
        self.assertFalse({name for name in payload["problems"] if name.startswith("l")})
        self.assertEqual(result, late)

    def test_an_answer_that_is_too_long_to_be_sent_does_not_count(self) -> None:
        result, _run = self.read(events({"files": [{**CLEAN["files"][0], "change": "x" * rc.MAX_PAYLOAD_BYTES}]}))
        self.assertIn("too long to be sent", result["problem"])


if __name__ == "__main__":
    unittest.main()

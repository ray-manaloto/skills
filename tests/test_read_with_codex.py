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

    def test_only_whole_plugins_go_into_the_payload(self) -> None:
        big = {"answer": "x" * (rc.MAX_PAYLOAD_BYTES // 2)}
        with contextlib.redirect_stdout(io.StringIO()):
            payload = rc.pack({"big": {"1": big, "2": big}, "a": {"3": {"answer": "y"}, "4": {"problem": "z"}}})
        self.assertEqual((payload["answers"], payload["problems"]), ({"3": "y"}, {"4": "z"}))


if __name__ == "__main__":
    unittest.main()

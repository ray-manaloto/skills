"""The reader script with a stand-in for the Anthropic SDK, which CI does not install for unit tests."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import text_verdicts as tv

REQUEST = {
    "prompt": tv.PROMPT_ID,
    "plugin": "demo",
    "repository": "o/demo",
    "old": "1" * 40,
    "new": "2" * 40,
    "files": [{"path": "a.md", "diff": "@@ -1 +1,2 @@\n one\n+more\n"}],
}
CLEAN = json.dumps(
    {"files": [{"path": "a.md", "change": "Adds a line.", "verdict": "harmless", "findings": []}]}
)


class AnthropicError(Exception):
    pass


class APIStatusError(AnthropicError):
    status_code = 429


class ReadTextsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.texts, self.verdicts = Path(tmp.name) / "texts", Path(tmp.name) / "verdicts"
        self.texts.mkdir()
        (self.texts / "demo.json").write_text(json.dumps(REQUEST), encoding="utf-8")
        self.output = Path(tmp.name) / "output"
        self.output.touch()
        self.client = mock.MagicMock()
        sdk = types.SimpleNamespace(
            Anthropic=mock.Mock(return_value=self.client), AnthropicError=AnthropicError, APIStatusError=APIStatusError
        )
        self.sdk = sdk
        with mock.patch.dict(sys.modules, {"anthropic": sdk}):
            sys.modules.pop("read_texts", None)
            self.reader = importlib.import_module("read_texts")

    def run_reader(self, stop_reason: str = "end_turn", text: str = CLEAN, signed_in: bool = True) -> dict:
        message = types.SimpleNamespace(
            stop_reason=stop_reason, content=[types.SimpleNamespace(type="text", text=text)] if text else []
        )
        self.client.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = message
        env = {name: "x" for name in self.reader.SIGN_IN} if signed_in else {}
        env |= {"GITHUB_OUTPUT": str(self.output), "PATH": os.environ["PATH"]}
        argv = ["read_texts.py", str(self.texts), str(self.verdicts)]
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.reader.main(), 0)
        return json.loads((self.verdicts / f"{tv.digest(REQUEST)}.json").read_text(encoding="utf-8"))

    def test_without_the_sign_in_every_text_waits_and_nothing_is_sent(self) -> None:
        verdict = self.run_reader(signed_in=False)
        self.assertEqual(tv.apply_verdicts([REQUEST], self.verdicts).reasons, verdict["reasons"])
        self.assertIn("not set up", verdict["reasons"][0])
        self.sdk.Anthropic.assert_not_called()
        self.assertEqual(self.output.read_text(encoding="utf-8"), "")

        # Once the values are there, the same change is read.
        self.assertTrue(self.run_reader()["harmless"])

    def test_a_clean_answer_is_kept_and_not_asked_for_again(self) -> None:
        self.assertTrue(self.run_reader()["harmless"])
        self.assertTrue(tv.apply_verdicts([REQUEST], self.verdicts).cleared)
        self.assertTrue(self.run_reader()["harmless"])
        self.assertEqual(self.client.messages.stream.call_count, 1)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "new=true\n")
        self.assertNotIn("tools", self.client.messages.stream.call_args.kwargs)

    def test_every_unfinished_answer_waits(self) -> None:
        for stop_reason, text in (
            ("max_tokens", CLEAN),
            ("refusal", CLEAN),
            ("schema_enforcement_failed", CLEAN),
            ("end_turn", CLEAN[:-5]),
            ("end_turn", ""),
        ):
            with self.subTest(stop_reason=stop_reason, text=text[-5:]):
                verdict = self.run_reader(stop_reason, text)
                (self.verdicts / f"{tv.digest(REQUEST)}.json").unlink()
                self.assertEqual((verdict["harmless"], verdict["read"]), (False, False))

    def test_an_unusable_answer_is_paid_for_three_times_at_most(self) -> None:
        for _ in range(5):
            self.assertFalse(self.run_reader("max_tokens")["read"])
        self.assertEqual(self.client.messages.stream.call_count, 3)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "new=true\n" * 3)

    def test_every_failed_request_waits(self) -> None:
        for error in (APIStatusError("credit"), AnthropicError("sign-in"), TimeoutError(), ValueError()):
            with self.subTest(error=type(error).__name__):
                self.client.messages.stream.side_effect = error
                verdict = self.run_reader()
                self.assertEqual((verdict["harmless"], verdict["read"]), (False, False))


if __name__ == "__main__":
    unittest.main()

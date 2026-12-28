# /// script
# requires-python = ">=3.11"
# dependencies = ["anthropic==2.25.0"]
# ///
"""Ask Claude about each changed text and write one verdict per request.

    uv run --locked --script scripts/read_texts.py REQUESTS_DIR VERDICTS_DIR

One Messages API call per request, without tools. The credentials come from
Workload Identity Federation (the ANTHROPIC_* variables of the job). A change
that was read before is not read again. Every failure becomes "no verdict",
which makes the change wait for a person, so this script ends with 0.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anthropic
import text_verdicts as tv

SIGN_IN = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
)


def ask(client: anthropic.Anthropic, request: dict) -> dict:
    try:
        with client.messages.stream(
            model=tv.READER["model"],
            max_tokens=32_000,
            thinking={"type": "adaptive"},
            output_config={
                "effort": tv.READER["effort"],
                "format": {"type": "json_schema", "schema": tv.ANSWER_SCHEMA},
            },
            system=tv.SYSTEM_PROMPT,
            messages=[{"role": "user", "content": json.dumps(request, ensure_ascii=False)}],
        ) as stream:
            message = stream.get_final_message()
    except anthropic.APIStatusError as exc:
        return tv.no_verdict(request, f"the API answered with status {exc.status_code}")
    except (anthropic.AnthropicError, OSError, ValueError) as exc:
        return tv.no_verdict(request, f"the request failed ({type(exc).__name__})")
    if message.stop_reason != "end_turn":
        return tv.no_verdict(request, f"the answer ended with {tv.quoted(message.stop_reason or 'nothing')}")
    texts = [block.text for block in message.content if block.type == "text"]
    try:
        return tv.judge(request, json.loads(texts[-1]))
    except (IndexError, ValueError):
        return tv.no_verdict(request, "the answer is not JSON")


def already_read(target: Path) -> bool:
    """A failed attempt is not kept: the next run tries again."""
    try:
        return json.loads(target.read_text(encoding="utf-8"))["read"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def main() -> int:
    requests_dir, verdicts_dir = (Path(arg) for arg in sys.argv[1:3])
    verdicts_dir.mkdir(parents=True, exist_ok=True)
    missing = [name for name in SIGN_IN if not os.environ.get(name)]
    client = None
    new = False
    for path in sorted(requests_dir.glob("*.json")):
        request = json.loads(path.read_text(encoding="utf-8"))
        target = verdicts_dir / f"{tv.digest(request)}.json"
        if already_read(target):
            print(f"{request['plugin']}: already read")
            continue
        problem = tv.unreadable(request)
        if problem is None and missing:
            problem = "the sign-in to the API is not set up"
        if problem is not None:
            verdict = tv.no_verdict(request, problem)
        else:
            client = client or anthropic.Anthropic(timeout=300.0, max_retries=2)
            verdict = ask(client, request)
        new = new or verdict["read"]
        target.write_text(json.dumps(verdict, indent=2) + "\n", encoding="utf-8")
        outcome = "harmless" if verdict["harmless"] else "waits for a person"
        print("\n  ".join([f"{request['plugin']}: {outcome}", *verdict["reasons"]]))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as fh:
            fh.write(f"new={str(new).lower()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

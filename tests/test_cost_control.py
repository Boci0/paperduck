"""Cost control: a shorter span for levels that think every round, a visible budget, and fewer cache resets.

Model: a cache hit costs about 1/50 of a miss on DeepSeek, and a thinking level is paid again on every round, so
the two things that decide a long answer's price are how many rounds it takes and how often it rewrites its own
context. These tests pin the policy, not the model.
"""

from __future__ import annotations

import json

import pytest

from src.tools import ai_assist
from src.tools.ai_assist import AiReply, budget_left, last_note, pace_note, round_cap, round_pace
from src.ui.chat_widgets import reply_details


def test_a_level_that_thinks_every_round_gets_a_shorter_span() -> None:
    assert round_cap("high") < round_cap("medium") < round_cap("low") == ai_assist.MAX_TOOL_ROUNDS
    assert round_cap("max") < round_cap("high")
    assert round_cap("off") == round_cap("low") == ai_assist.MAX_TOOL_ROUNDS
    assert round_cap("no-such-level") == ai_assist.MAX_TOOL_ROUNDS  # a level this build does not know is not cut


def test_the_notes_spell_out_their_own_cap() -> None:
    assert pace_note() == ai_assist.PACE_NOTE  # the default text is unchanged for off, low and medium
    assert last_note() == ai_assist.BUDGET_NOTE
    assert "60" in pace_note(60) and "42" in pace_note(60)  # 70 percent of 60
    assert "60 tool rounds" in last_note(60)
    assert round_pace(100) == ai_assist.PACE_AT


def test_the_countdown_says_rounds_and_billable_tokens_left() -> None:
    line = budget_left(1_500_000, 4, 60)
    assert "round 5 of 60" in line and "1500k" in line
    assert "0k" in budget_left(ai_assist.MAX_ANSWER_TOKENS + 10, 1, 60)  # never a negative countdown


def test_a_failure_stays_in_context_while_a_success_is_trimmed() -> None:
    long_ok = "line of output\n" * 4000
    long_error = "exit code 1\n" + "traceback line\n" * 4000
    messages = [
        {"role": "tool", "tool_call_id": "a", "content": long_error},
        {"role": "tool", "tool_call_id": "b", "content": long_ok},
        *({"role": "tool", "tool_call_id": f"k{i}", "content": long_ok} for i in range(6)),
    ]
    changed = ai_assist._trim_results(messages, 0)
    assert changed is True
    assert messages[0]["content"] == long_error, "the failure must not be trimmed: it is what stops a repeat"
    assert messages[1]["content"] != long_ok, "an old success is fair game"


class _Host:
    """Enough of a ToolHost to drive the chat-completions loop with one tool and a state anchor."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.specs = [{"type": "function", "function": {"name": "list_files", "description": "d", "parameters": {
            "type": "object", "properties": {"path": {"type": "string"}}}}}]

    def run(self, name: str, args: dict) -> str:
        self.calls.append((name, args))
        return "ok"

    def state_anchor(self) -> str:
        return "STATE-REMINDER"


def test_rounds_carry_a_countdown_and_the_anchor_is_appended_never_spliced(
        monkeypatch: "pytest.MonkeyPatch") -> None:
    monkeypatch.setattr(ai_assist, "MAX_TOOL_ROUNDS", 10)
    monkeypatch.setattr(ai_assist, "STATE_ANCHOR_EVERY", 2)  # anchor rounds 2, 4, 6, 8
    sent: list[dict] = []

    def fake(*args):
        sent.append(json.loads(json.dumps(args[3])))
        if args[3].get("tool_choice") == "none" or "tools" not in args[3]:
            return {"choices": [{"message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}]}
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{len(sent)}", "function": {"name": "list_files", "arguments": "{}"}}]}}]}

    monkeypatch.setattr(ai_assist, "_request", fake)
    reply = ai_assist._post("https://api.example/v1", "k", "m", [{"role": "user", "content": "go"}], "off", 5,
                            True, _Host())
    final = sent[-1]["messages"]
    tools = [m for m in final if m.get("role") == "tool"]
    assert any("[budget: round 5 of 10," in m["content"] for m in tools)
    assert not any("STATE-REMINDER" in m["content"] for m in tools), "an anchor must never rewrite an old result"
    assert any(m.get("role") == "user" and m.get("content") == "STATE-REMINDER" for m in final)
    assert reply.cache_resets == 0  # small results: nothing was trimmed, so no prefix was broken


def test_the_answer_line_reports_cache_resets() -> None:
    reply = AiReply(text="done", prompt_tokens=1000, completion_tokens=10, total_tokens=1010,
                    cached_tokens=900, cache_resets=2)
    line = reply_details(reply, "deepseek-flash", "high")
    assert "2 cache resets" in line
    assert "cache reset" not in reply_details(AiReply(text="done"), "deepseek-flash", "high")
    assert "1 cache reset" in reply_details(
        AiReply(text="done", total_tokens=1, cache_resets=1), "deepseek-flash", "high")


def test_a_long_run_of_failures_is_still_bounded(monkeypatch: "pytest.MonkeyPatch") -> None:
    """Keeping failures is the rule, but a page of them cannot grow the context without limit."""
    monkeypatch.setattr(ai_assist, "WORKING_CHARS", 1000)
    failure = "exit code 1\n" + "traceback line\n" * 400
    messages = [{"role": "tool", "tool_call_id": f"c{i}", "content": failure} for i in range(10)]
    changed = ai_assist._trim_results(messages, 0)
    assert changed is True
    kept = sum(len(m["content"]) for m in messages)
    assert kept < len(failure) * 10 // 2, "past twice the working budget even the oldest failures give way"
    assert messages[-1]["content"] == failure, "the newest results are always kept whole"
    assert messages[0]["content"].endswith(ai_assist.TRIMMED)

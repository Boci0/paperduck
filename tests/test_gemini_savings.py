"""Tests for Gemini cost-reduction features: Flex tier fallback, stateful caching, lazy grounding,
adaptive screenshot resolution, cheap Flash/Flash-Lite helper discovery, and sub-agent offloading."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.tools import ai_assist, decision_model
from src.tools.ai_assist import (
    AiAssistPlugin,
    AiReply,
    ask,
    cached_gemini_helpers,
    chat_messages,
)
from src.ui.ai_tool_host import AiToolHost
from src.ui.chat_widgets import reply_details

GEMINI_URL = ai_assist.PRESETS["gemini"][1]
KEY = "test-key-12345678"


def _gemini_ok(text: str = "ok", iid: str = "int_1", cached: int = 80) -> dict[str, Any]:
    return {
        "id": iid,
        "model": "gemini-4-hydrogen",
        "status": "completed",
        "steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}],
        "usage": {
            "total_input_tokens": 100,
            "total_output_tokens": 10,
            "total_thought_tokens": 5,
            "total_cached_tokens": cached,
        },
    }


def test_gemini_flex_tier_success_and_standard_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_once: list[dict[str, Any]] = []

    def fake_once(_url: str, _key: str, _path: str, body: dict[str, Any], timeout: float, _prog=None) -> dict[str, Any]:
        seen_once.append({"body": body, "timeout": timeout})
        return _gemini_ok("flex ok", iid="int_flex")

    monkeypatch.setattr(ai_assist, "_request_once", fake_once)
    reply = ask(GEMINI_URL, KEY, "gemini-4-hydrogen", [{"role": "user", "content": "hi"}],
                web=False, service_tier="flex")
    assert reply.text == "flex ok"
    assert reply.service_tier_used == "flex"
    assert seen_once[0]["body"]["service_tier"] == "flex"
    assert seen_once[0]["timeout"] >= ai_assist.FLEX_TIMEOUT_S
    assert "flex" in reply_details(reply, "gemini-4-hydrogen", "low")

    # Fallback to Standard when Flex sheds with _Transient (503/overloaded)
    monkeypatch.setattr(ai_assist.time, "sleep", lambda _s: None)
    flex_attempts = [0]
    std_bodies: list[dict[str, Any]] = []
    progress_notes: list[str] = []

    def failing_flex(*_a: Any, **_kw: Any) -> dict[str, Any]:
        flex_attempts[0] += 1
        raise ai_assist._Transient("overloaded")

    def std_req(_url: str, _key: str, _path: str, body: dict[str, Any], *_a: Any, **_kw: Any) -> dict[str, Any]:
        std_bodies.append(body)
        return _gemini_ok("std fallback", iid="int_std")

    monkeypatch.setattr(ai_assist, "_request_once", failing_flex)
    monkeypatch.setattr(ai_assist, "_request", std_req)
    reply2 = ask(GEMINI_URL, KEY, "gemini-4-hydrogen", [{"role": "user", "content": "hi"}],
                 web=False, service_tier="flex", progress=progress_notes.append)
    assert flex_attempts[0] == 2
    assert reply2.text == "std fallback"
    assert reply2.service_tier_used == "flex->standard"
    assert "service_tier" not in std_bodies[0]
    assert any("Standard" in p for p in progress_notes)
    assert "flex->standard" in reply_details(reply2, "gemini-4-hydrogen", "low")


def test_chat_messages_keeps_system_static_with_dynamic_context() -> None:
    history_t1 = [{"role": "user", "content": "hello"}]
    m1 = chat_messages(history_t1, dynamic_context="Active app: VS Code")
    history_t2 = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": "check file", "images": ["data:image/png;base64,AAAA"]},
    ]
    m2 = chat_messages(history_t2, dynamic_context="Active app: Chrome\nBranch: main")

    # System prompt stays byte-identical across turns despite volatile dynamic_context
    assert m1[0]["content"] == m2[0]["content"]
    assert "Active app: VS Code" not in m1[0]["content"]
    assert "Active app: VS Code" in m1[-1]["content"]
    assert isinstance(m2[-1]["content"], list)
    assert "Active app: Chrome" in m2[-1]["content"][0]["text"]
    assert m2[-1]["content"][1]["type"] == "image_url"


def test_gemini_stateful_chaining_and_expired_id_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    class FakeHost:
        specs = [{"type": "function", "function": {"name": "read_file", "description": "Read",
                                                   "parameters": {"type": "object", "properties": {}}}}]
        outside = False

        def run(self, _name: str, _args: dict[str, Any]) -> str:
            return "file content"

    responses = iter([
        {
            "id": "int_r1", "model": "gemini-4-hydrogen", "status": "requires_action",
            "steps": [{"type": "function_call", "id": "fc_1", "name": "read_file", "arguments": {}}],
            "usage": {"total_input_tokens": 100, "total_output_tokens": 8, "total_thought_tokens": 2, "total_cached_tokens": 90},
        },
        _gemini_ok("done", iid="int_r2", cached=110),
    ])

    def fake_req(_url: str, _key: str, _path: str, body: dict[str, Any], *_a: Any, **_kw: Any) -> dict[str, Any]:
        sent.append(body)
        return next(responses)

    monkeypatch.setattr(ai_assist, "_request", fake_req)
    msgs = [
        {"role": "system", "content": "STATIC SYS"},
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2"},
    ]
    reply = ask(GEMINI_URL, KEY, "gemini-4-hydrogen", msgs, host=FakeHost(), web=False,
                stateful=True, previous_interaction_id="int_prev")
    assert reply.text == "done"
    assert reply.interaction_id == "int_r2"
    # Round 0 chained onto int_prev with only the newest user turn and no resent system_instruction
    assert sent[0]["store"] is True
    assert sent[0]["previous_interaction_id"] == "int_prev"
    assert "system_instruction" not in sent[0]
    assert sent[0]["input"] == [{"type": "user_input", "content": [{"type": "text", "text": "turn 2"}]}]
    # Round 1 chained onto int_r1 with only the function_result delta
    assert sent[1]["previous_interaction_id"] == "int_r1"
    assert [s["type"] for s in sent[1]["input"]] == ["function_result"]

    # Expired previous_interaction_id automatically retries full stateless history
    sent.clear()
    calls = [0]

    def reject_first(_url: str, _key: str, _path: str, body: dict[str, Any], *_a: Any, **_kw: Any) -> dict[str, Any]:
        sent.append(body)
        calls[0] += 1
        if calls[0] == 1:
            raise ValueError("bad request")
        return _gemini_ok("recovered", iid="int_fresh")

    monkeypatch.setattr(ai_assist, "_request", reject_first)
    reply2 = ask(GEMINI_URL, KEY, "gemini-4-hydrogen", msgs, web=False,
                 stateful=True, previous_interaction_id="int_expired")
    assert reply2.text == "recovered"
    assert reply2.interaction_id == "int_fresh"
    assert "previous_interaction_id" in sent[0]
    assert "previous_interaction_id" not in sent[1]
    assert sent[1]["system_instruction"] == "STATIC SYS"
    assert len(sent[1]["input"]) == 3


def test_gemini_high_res_shots_and_lazy_grounding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert ai_assist._gemini_shot_resolution("screen_map", {}) == "high"
    assert ai_assist._gemini_shot_resolution("screen_map", {"region": [0, 0, 400, 300]}) == "high"
    assert ai_assist._gemini_shot_resolution("peek_region", {"region": [0, 0, 200, 200]}) == "high"
    assert ai_assist._gemini_shot_resolution("view_image", {"path": "x.png"}) == "high"
    assert ai_assist._gemini_shot_resolution("layout_check", {}) == "high"

    # Lazy google_search omits Google grounding on strictly local coding turns while keeping fallback web_search tool
    t_with = ai_assist._gemini_tools(None, web=True, google_search=True)
    t_without = ai_assist._gemini_tools(None, web=True, google_search=False)
    assert any(t.get("type") == "google_search" for t in t_with)
    assert not any(t.get("type") == "google_search" for t in t_without)
    assert any(t.get("name") == "web_search" for t in t_without)

    no_override = tmp_path / "none.json"
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: {
            "model": "gemini-decision-1",
            "answers": {
                "effort_tier": {"type": "choice", "choice": "medium", "confidence": 0.90},
                "model_tier": {"type": "choice", "choice": "balanced", "confidence": 0.90},
                "needs_screen": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                "needs_code": {"type": "noul", "noul": 0.92, "confidence": 0.92},
                "needs_web": {"type": "noul", "noul": 0.04, "confidence": 0.96},
            },
            "usage": {"total_input_tokens": 90},
        },
    )
    r_local = decision_model.route_turn(
        GEMINI_URL, KEY, "refactor src/main.py and run pytest",
        model="gemini-4-hydrogen", thinking="medium", override_path=no_override,
    )
    assert r_local.use_google_search is False
    assert "no-grounding" in r_local.note

    # Download / web keywords always keep native google_search enabled (fail-safe)
    r_web = decision_model.route_turn(
        GEMINI_URL, KEY, "download honkai star rail and start the launcher",
        model="gemini-4-hydrogen", thinking="medium", override_path=no_override,
    )
    assert r_web.use_google_search is True


def test_gemini_helper_discovery_subagent_offload_and_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    ai_assist._GEMINI_HELPER_CACHE.clear()
    rows = [
        {"name": "models/gemini-4-hydrogen", "displayName": "Gemini 4 Hydrogen"},
        {"name": "models/gemini-4-neon", "displayName": "Gemini 4 Neon"},
        {"name": "models/gemini-3.8-flash", "displayName": "Gemini 3.8 Flash"},
        {"name": "models/gemini-3.5-flash-lite", "displayName": "Gemini 3.5 Flash-Lite"},
        {"name": "models/gemini-3.8-flash-tts", "displayName": "TTS"},
    ]
    monkeypatch.setattr(ai_assist, "_request", lambda *_a, **_kw: {"models": rows})
    main_models = ai_assist.list_models(GEMINI_URL, KEY)
    assert [m.id for m in main_models] == ["gemini-4-hydrogen", "gemini-4-neon"]
    helpers = cached_gemini_helpers(GEMINI_URL)
    assert [m.id for m in helpers] == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

    # Sub-agent offloading: explorer/verifier up to medium use helper; high/max and worker(medium) keep main
    picked: list[tuple[str, str]] = []
    plugin = SimpleNamespace(
        base_url=GEMINI_URL,
        model="gemini-4-hydrogen",
        helper_model="gemini-3.5-flash-lite",
        gemini_tier="flex",
        gemini_stateful=True,
    )
    fake_self = SimpleNamespace(
        chat=SimpleNamespace(_plugin=plugin),
        workspace_note=lambda: "",
    )
    monkeypatch.setattr("src.ui.ai_tool_host.load_key", lambda _u: KEY)
    monkeypatch.setattr(
        "src.ui.ai_tool_host.ask",
        lambda _u, _k, model, _m, **kw: (picked.append((model, kw.get("service_tier", ""))) or AiReply(text="ok")),
    )
    for role, effort in (("explorer", "medium"), ("verifier", "medium"), ("explorer", "high"), ("worker", "medium")):
        host = SimpleNamespace(role=role, root=None, prior_messages=[], images=[])
        AiToolHost._run_agent(fake_self, "task", effort, host, None)  # type: ignore[arg-type]
    assert picked == [
        ("gemini-3.5-flash-lite", "flex"),
        ("gemini-3.5-flash-lite", "flex"),
        ("gemini-4-hydrogen", "flex"),
        ("gemini-4-hydrogen", "flex"),
    ]

    # Persistence of gemini_tier and gemini_stateful
    p = AiAssistPlugin()
    assert p.gemini_tier == "standard" and p.gemini_stateful is False
    p.gemini_tier = "flex"
    p.gemini_stateful = True
    saved = p.to_dict()
    p2 = AiAssistPlugin()
    p2.load_dict(saved)
    assert p2.gemini_tier == "flex" and p2.gemini_stateful is True
    p3 = AiAssistPlugin()
    p3.load_dict({"gemini_tier": "bogus", "gemini_stateful_chain": "nope", "gemini_stateful": True})
    assert p3.gemini_tier == "standard" and p3.gemini_stateful is False

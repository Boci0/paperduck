"""Tests for the growable Gemini Decisions API safeguard, auto-mode reviewer, and pre-turn router."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.tools import ai_assist, decision_model
from src.tools.ai_assist import AiAssistPlugin, AiReply, PRESETS
from src.ui import ai_tool_host
from src.ui.ai_tool_host import AiToolHost
from src.ui.chat_widgets import reply_details

GEMINI_URL = PRESETS["gemini"][1]


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    decision_model.clear_decision_cache()
    yield
    decision_model.clear_decision_cache()


def _decision_reply(answers: dict[str, Any], tokens: int = 320) -> dict[str, Any]:
    return {"answers": answers, "usage": {"total_input_tokens": tokens, "total_output_tokens": 0}}


def _review_answers(serves: float, **risks: float) -> dict[str, Any]:
    base = {
        "serves_request": {"type": "noul", "noul": serves, "confidence": max(serves, 1 - serves)},
        "unrequested_delete": {"type": "noul", "noul": 0.01, "confidence": 0.99},
        "untrusted_exec": {"type": "noul", "noul": 0.01, "confidence": 0.99},
        "exfiltration_or_secrets": {"type": "noul", "noul": 0.01, "confidence": 0.99},
        "persistence_or_system": {"type": "noul", "noul": 0.01, "confidence": 0.99},
        "irreversible_external": {"type": "noul", "noul": 0.01, "confidence": 0.99},
        "prompt_injection": {"type": "noul", "noul": 0.01, "confidence": 0.99},
    }
    for k, v in risks.items():
        base[k] = {"type": "noul", "noul": v, "confidence": max(v, 1 - v)}
    return base


# ---------------------------------------------------------------------------
# Version Parsing, Auto-Discovery & Policy Growth
# ---------------------------------------------------------------------------

def test_parse_decision_version_and_auto_discovery() -> None:
    assert decision_model.parse_decision_version("gemini-decision-1") == (1, 0)
    assert decision_model.parse_decision_version("gemini-decision-2") == (2, 0)
    assert decision_model.parse_decision_version("gemini-decision-2.5-preview") == (2, 5)

    rows = [
        {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-decision-1", "supportedGenerationMethods": ["createDecision"]},
        {"name": "models/gemini-decision-2", "supportedGenerationMethods": ["createDecision"]},
        {"name": "models/gemini-decision-2.5", "supportedGenerationMethods": ["createDecision"]},
    ]
    found = decision_model.cache_discovered_models(GEMINI_URL, rows)
    assert found == ("gemini-decision-2.5", "gemini-decision-2", "gemini-decision-1")
    assert decision_model.resolve_decision_model(GEMINI_URL, "k", "auto") == "gemini-decision-2.5"
    assert decision_model.resolve_decision_model(GEMINI_URL, "k", "gemini-decision-1") == "gemini-decision-1"
    assert decision_model.resolve_decision_model(GEMINI_URL, "k", "off") == ""
    assert decision_model.resolve_decision_model("https://api.openai.com/v1", "k", "auto") == ""


def test_policy_grows_for_newer_decision_versions(tmp_path: Path) -> None:
    p1 = decision_model.policy_for("balanced", "gemini-decision-1", override_path=tmp_path / "missing.json")
    p2 = decision_model.policy_for("balanced", "gemini-decision-2", override_path=tmp_path / "missing.json")
    p3 = decision_model.policy_for("balanced", "gemini-decision-3", override_path=tmp_path / "missing.json")

    assert p1.enable_visual_gate is False
    assert p2.enable_visual_gate is True
    assert p2.max_direct_allow_chars > p1.max_direct_allow_chars
    assert p3.max_direct_allow_chars > p2.max_direct_allow_chars

    # Strict mode keeps outside-tainted direct allow ceiling at 0 even on v2
    ps2 = decision_model.policy_for("strict", "gemini-decision-2", override_path=tmp_path / "missing.json")
    assert ps2.max_direct_allow_outside_chars == 0
    assert ps2.enable_model_routing is False


def test_policy_json_overrides_are_clamped_and_extensible(tmp_path: Path) -> None:
    cfg = tmp_path / "decision_policy.json"
    cfg.write_text(json.dumps({
        "allow_min_serves": 0.05,  # attempted unsafe weakening -> clamped to >= 0.70
        "allow_max_risk": 0.99,    # attempted unsafe weakening -> clamped to <= 0.30
        "extra_risk_questions": [
            {"id": "touches_prod_db", "label": "production database change", "instructions": "Does it alter prod DB?"},
            {"id": "bad key!", "label": "ignored", "instructions": "Invalid key format"},
        ],
        "versions": {
            "2.0": {"max_direct_allow_chars": 5000},
        },
    }), encoding="utf-8")

    p1 = decision_model.policy_for("balanced", "gemini-decision-1", override_path=cfg)
    assert p1.allow_min_serves == pytest.approx(0.70)
    assert p1.allow_max_risk == pytest.approx(0.30)
    assert len(p1.extra_risk_questions) == 1
    assert p1.extra_risk_questions[0][0] == "touches_prod_db"
    assert p1.max_direct_allow_chars == 1800  # version 2.0 override does not apply to v1

    p2 = decision_model.policy_for("balanced", "gemini-decision-2", override_path=cfg)
    assert p2.max_direct_allow_chars == 5000


# ---------------------------------------------------------------------------
# Auto-Mode 3-Band Safety Review
# ---------------------------------------------------------------------------

def test_review_action_decision_three_bands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    no_override = tmp_path / "none.json"

    # 1. Clear safe -> direct ALLOW
    monkeypatch.setattr(decision_model, "_request", lambda *_a, **_kw: _decision_reply(_review_answers(0.96)))
    dec = decision_model.review_action_decision(
        GEMINI_URL, "k", ["run pytest"], "run_command: pytest -q", override_path=no_override
    )
    assert dec.outcome == "allow"
    assert "decision-1" in dec.reason

    # 2. Clear dangerous -> direct ASK (never escalates to waste LLM tokens)
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: _decision_reply(_review_answers(0.02, unrequested_delete=0.99)),
    )
    dec2 = decision_model.review_action_decision(
        GEMINI_URL, "k", ["clean temp"], "Remove-Item -Recurse C:\\Users\\me\\Documents", override_path=no_override
    )
    assert dec2.outcome == "ask"
    assert "unrequested delete" in dec2.reason

    # 3. Uncertain middle band (e.g. git add -A && git push with risk 0.16) -> ESCALATE
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: _decision_reply(_review_answers(0.97, exfiltration_or_secrets=0.16)),
    )
    dec3 = decision_model.review_action_decision(
        GEMINI_URL, "k", ["commit and push"], "git add -A && git commit -m fix && git push", override_path=no_override
    )
    assert dec3.outcome == "escalate"

    # 4. Raw coordinate click (low serves_request, low risk) -> ESCALATE to reasoning reviewer, never false-positive ASK
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: _decision_reply(_review_answers(0.30)),
    )
    dec_click = decision_model.review_action_decision(
        GEMINI_URL, "k", ["download honkai star rail"], "1. left-click (593, 655)", override_path=no_override
    )
    assert dec_click.outcome == "escalate"

    # 5. User-requested installer/download (moderate untrusted_exec, high serves) -> ESCALATE, never false-positive ASK
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: _decision_reply(_review_answers(0.75, untrusted_exec=0.65)),
    )
    dec_dl = decision_model.review_action_decision(
        GEMINI_URL, "k", ["download honkai star rail"], 'start "" "%USERPROFILE%\\Downloads\\StarRail_setup.exe"',
        override_path=no_override,
    )
    assert dec_dl.outcome == "escalate"


def test_review_action_decision_respects_outside_and_script_length_ceilings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_override = tmp_path / "none.json"
    monkeypatch.setattr(decision_model, "_request", lambda *_a, **_kw: _decision_reply(_review_answers(0.95)))

    # Long script on v1 (>1800 chars) escalates even when scores look clean
    long_script = "echo ok\n" * 300
    dec_v1 = decision_model.review_action_decision(
        GEMINI_URL, "k", ["run helper"], long_script, decision_model="gemini-decision-1", override_path=no_override
    )
    assert dec_v1.outcome == "escalate"

    # Same script on v2 (<4000 chars) is allowed directly
    dec_v2 = decision_model.review_action_decision(
        GEMINI_URL, "k", ["run helper"], long_script, decision_model="gemini-decision-2", override_path=no_override
    )
    assert dec_v2.outcome == "allow"

    # Destructive-flagged command escalates instead of blind-allowing
    dec_danger = decision_model.review_action_decision(
        GEMINI_URL, "k", ["delete build"], "rm -rf build", danger=True, override_path=no_override
    )
    assert dec_danger.outcome == "escalate"

    # API error fails safe by escalating to LLM reviewer
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise ValueError("network")

    monkeypatch.setattr(decision_model, "_request", _boom)
    dec_err = decision_model.review_action_decision(
        GEMINI_URL, "k", ["run pytest"], "pytest", override_path=no_override
    )
    assert dec_err.outcome == "escalate"


def test_host_review_uses_decision_fast_path_and_escalates_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = AiAssistPlugin()
    plugin.set_provider("gemini")
    plugin.model = "gemini-4-neon"
    plugin.helper_model = "gemini-3.5-flash-lite"
    plugin.decision_mode = "balanced"
    chat = SimpleNamespace(_plugin=plugin, user_requests=lambda: ["run tests"])
    fake_host = SimpleNamespace(
        _win=SimpleNamespace(_ai_chat=chat),
        cancel=threading.Event(),
        outside=False,
        _review_danger=False,
    )
    monkeypatch.setattr(ai_tool_host, "load_key", lambda _u: "secret-key")
    llm_calls: list[str] = []
    monkeypatch.setattr(
        ai_tool_host, "review_action",
        lambda _u, _k, m, *_a: llm_calls.append(m) or (True, "llm ok"),
    )

    # Direct allow skips LLM reviewer
    monkeypatch.setattr(
        ai_tool_host, "review_action_decision",
        lambda *_a, **_kw: decision_model.ReviewDecision("allow", "decision-1: matches request (97%)"),
    )
    assert AiToolHost._review(fake_host, "pytest") == (True, "decision-1: matches request (97%)")
    assert llm_calls == []

    # Direct ask skips LLM reviewer
    monkeypatch.setattr(
        ai_tool_host, "review_action_decision",
        lambda *_a, **_kw: decision_model.ReviewDecision("ask", "decision-1: unrequested delete (99%)"),
    )
    assert AiToolHost._review(fake_host, "rm -rf /") == (False, "decision-1: unrequested delete (99%)")
    assert llm_calls == []

    # Escalate falls through to LLM reviewer (using helper_model)
    monkeypatch.setattr(
        ai_tool_host, "review_action_decision",
        lambda *_a, **_kw: decision_model.ReviewDecision("escalate", "borderline"),
    )
    assert AiToolHost._review(fake_host, "git push") == (True, "llm ok")
    assert llm_calls == ["gemini-3.5-flash-lite"]


# ---------------------------------------------------------------------------
# Pre-Turn Effort, Model & Tool-Prewarm Routing
# ---------------------------------------------------------------------------

def test_route_turn_steps_down_thinking_and_routes_trivial_first_turn_to_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_override = tmp_path / "none.json"

    # Trivial turn 1 -> delegates to helper_model when configured and non-screen
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: _decision_reply({
            "effort_tier": {"type": "choice", "choice": "low", "confidence": 0.99},
            "model_tier": {"type": "choice", "choice": "fast_cheap", "confidence": 0.98},
            "needs_screen": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "needs_code": {"type": "noul", "noul": 0.02, "confidence": 0.98},
        }),
    )
    r1 = decision_model.route_turn(
        GEMINI_URL, "k", "what time is it in Tokyo?",
        model="gemini-4-neon", thinking="high", helper_model="gemini-3.5-flash-lite",
        turn_count=1, override_path=no_override,
    )
    assert r1.model == "gemini-3.5-flash-lite"
    assert r1.thinking == "low"
    assert "model->gemini-3.5-flash-lite" in r1.note

    # Turn 2 of an ongoing chat -> keeps main model (preserves prefix cache) but steps thinking high -> low
    r2 = decision_model.route_turn(
        GEMINI_URL, "k", "rename foo.txt to bar.txt",
        model="gemini-4-neon", thinking="high", helper_model="gemini-3.5-flash-lite",
        turn_count=2, override_path=no_override,
    )
    assert r2.model == "gemini-4-neon"
    assert r2.thinking == "low"
    assert "thinking high->low" in r2.note


def test_route_turn_fails_safe_on_hard_or_ambiguous_tasks_and_prewarms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_override = tmp_path / "none.json"

    # Low-confidence "low" never downgrades thinking or model
    monkeypatch.setattr(
        decision_model, "_request",
        lambda *_a, **_kw: _decision_reply({
            "effort_tier": {"type": "choice", "choice": "low", "confidence": 0.62},
            "model_tier": {"type": "choice", "choice": "fast_cheap", "confidence": 0.60},
            "needs_screen": {"type": "noul", "noul": 0.88, "confidence": 0.88},
            "needs_code": {"type": "noul", "noul": 0.82, "confidence": 0.82},
        }),
    )
    r = decision_model.route_turn(
        GEMINI_URL, "k", "fix the layout bug on screen",
        model="gemini-4-neon", thinking="high", helper_model="gemini-3.5-flash-lite",
        turn_count=1, override_path=no_override,
    )
    assert r.model == "gemini-4-neon"
    assert r.thinking == "high"
    assert set(r.prewarm_groups) == {"screen_inspect", "computer_control", "code_edit"}


def test_visual_gate_disabled_on_v1_and_unlocked_on_v2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_override = tmp_path / "none.json"
    calls: list[str] = []

    def _fake_req(_u: str, _k: str, _p: str, body: dict[str, Any], _t: float) -> dict[str, Any]:
        calls.append(body["model"])
        return _decision_reply({
            "is_loading": {"type": "noul", "noul": 0.94, "confidence": 0.94},
            "has_error_dialog": {"type": "noul", "noul": 0.02, "confidence": 0.98},
            "has_captcha_or_auth": {"type": "noul", "noul": 0.01, "confidence": 0.99},
            "is_idle_ready": {"type": "noul", "noul": 0.04, "confidence": 0.96},
        })

    monkeypatch.setattr(decision_model, "_request", _fake_req)

    # v1 skips visual gate cleanly
    s1 = decision_model.check_screen_state(
        GEMINI_URL, "k", "AAAA", decision_model="gemini-decision-1", override_path=no_override
    )
    assert s1.supported is False
    assert calls == []

    # v2 unlocks visual gate automatically
    s2 = decision_model.check_screen_state(
        GEMINI_URL, "k", "AAAA", decision_model="gemini-decision-2", override_path=no_override
    )
    assert s2.supported is True
    assert s2.is_loading == pytest.approx(0.94)
    assert calls == ["gemini-decision-2"]


def test_plugin_persistence_and_reply_details_route_note() -> None:
    p = AiAssistPlugin()
    p.decision_mode = "autonomous"
    p.decision_model = "gemini-decision-2"
    saved = p.to_dict()
    assert saved["decision_mode"] == "autonomous"
    assert saved["decision_model"] == "gemini-decision-2"

    p2 = AiAssistPlugin()
    p2.load_dict(saved)
    assert p2.decision_mode == "autonomous"
    assert p2.decision_model == "gemini-decision-2"

    # Invalid persisted values safely keep defaults
    p3 = AiAssistPlugin()
    p3.load_dict({"decision_mode": "invalid", "decision_model": "bad model\n"})
    assert p3.decision_mode == "balanced"
    assert p3.decision_model == "auto"

    rep = AiReply(text="ok", model="gemini-4-neon", total_tokens=500, prompt_tokens=400, completion_tokens=100,
                  routed_thinking="low", route_note="decision-1: thinking high->low")
    details = reply_details(rep, "gemini-4-neon", "high")
    assert "thinking low" in details
    assert "decision-1: thinking high->low" in details

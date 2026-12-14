"""No recording, personal profile, provider credentials or real API traffic."""
from __future__ import annotations

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtGui import QImage
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from src.tools import ai_assist, computer, login_vault, voice_stt
from src.tools.interview import InterviewProfile, InterviewUsage, references_window
from src.ui import ai_chat, ai_tool_host, interview_dialog, pet_remote


def until(condition):
    end = time.monotonic() + 4
    while not condition():
        assert time.monotonic() < end
        QTest.qWait(10)


@pytest.fixture
def chat(monkeypatch):
    app = QApplication.instance() or QApplication([])
    for module in (ai_assist, ai_chat, interview_dialog, voice_stt):
        monkeypatch.setattr(module, "load_key", lambda *_: "fixture")
    monkeypatch.setattr(ai_chat, "play_cue", lambda *_: None)
    monkeypatch.setattr(ai_chat.AiChat, "_fetch_models", lambda *a, **kw: None)
    plugin = ai_assist.AiAssistPlugin()
    plugin.set_provider("gemini")
    plugin.model = "gemini-4-hydrogen"
    widget = ai_chat.AiChat(plugin)
    widget.set_interview_mode(True)
    try:
        yield widget
    finally:
        widget.stop()
        widget.close()
        widget.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("line", ["Macam mana nak debug function ni", "Boleh explain code ini",
                                  "Terangkan perbezaan antara stack dan queue", "Kenapa?"])
def test_mixed_questions(line):
    assert voice_stt.should_auto_answer("Other", line)
    assert not voice_stt.should_auto_answer("You", line)


@pytest.mark.parametrize("line", ["Baiklah.", "Boleh dengar saya?", "Terima kasih.", "Boleh nampak skrin saya?"])
def test_malay_logistics(line):
    assert not voice_stt.should_auto_answer("Other", line)


def test_dynamic_context():
    assert "Never invent personal experience" in InterviewProfile().answer_prompt()
    p = InterviewProfile(language="Bahasa Melayu", length="Brief", role="Developer", resume="x" * 5000)
    prompt = p.answer_prompt()
    assert "Bahasa Melayu" in prompt and "35 words" in prompt and "Developer" in prompt
    assert "x" * 4001 not in prompt
    assert references_window("Kenapa function ni error?")
    assert references_window("Explain this function.")
    assert not references_window("What is a hash table?")


def test_pricing():
    usage = InterviewUsage()
    usage.add(ai_assist.AiReply("test", model="gemini-4-hydrogen", prompt_tokens=100000,
                                cached_tokens=80000, completion_tokens=4000), 1.5)
    assert usage.usd == pytest.approx(.066)
    usage.add(ai_assist.AiReply("test", model="unknown"), 2.5)
    assert usage.tokens == 104000 and usage.unpriced == 1 and "2.00 s" in usage.summary()


def test_question_interrupts_voice_but_not_chat(chat, monkeypatch):
    first = threading.Event()
    requests = []

    def ask(url, key, model, messages, **kw):
        assert kw["host"] is None
        requests.append(messages)
        if len(requests) == 1:
            first.set()
            kw["cancel"].wait(3)
            return ai_assist.AiReply("late")
        return ai_assist.AiReply("latest")

    monkeypatch.setattr(ai_chat, "ask", ask)
    bar = chat._voice_bar
    bar.add_transcript("Other", "Explain the first solution?", now=1)
    until(first.is_set)
    bar.add_transcript("Other", "Without recursion.", now=2)
    assert bar._pending_auto and not chat.interview_usage.interrupted
    bar.add_transcript("Other", "How would you test it?", now=3)
    until(lambda: chat._job is None)
    assert len(requests) == 2 and "test it?" in requests[-1][-1]["content"]
    assert chat.interview_usage.interrupted == chat.interview_usage.completed == 1
    assert not any(t["content"] == "late" for t in chat._history)
    assert not chat.user_requests()
    monkeypatch.setattr(chat, "stop", lambda: pytest.fail("ordinary job interrupted"))
    chat._job = object()
    try:
        bar.add_transcript("Other", "What is a queue?", now=6)
        assert bar._pending_auto
    finally:
        chat._job = None
        monkeypatch.delattr(chat, "stop")


def test_window_is_opt_in_and_not_replayed(chat, monkeypatch):
    calls, shots = [], []
    target = [44]
    monkeypatch.setattr(computer, "front_app", lambda: target[0])
    monkeypatch.setattr(computer, "foreground_window", lambda: target[0])
    monkeypatch.setattr(computer, "window_state", lambda _: ("mock.py", False))
    monkeypatch.setattr(login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(pet_remote, "private_screen_reason", lambda: "")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)

    def shot(hwnd):
        shots.append(hwnd)
        image = QImage(20, 20, QImage.Format.Format_RGB32)
        image.fill(0)
        return image

    def ask(url, key, model, messages, **kw):
        calls.append((model, messages))
        return ai_assist.AiReply("ok")

    monkeypatch.setattr(ai_tool_host, "_front_window_shot", shot)
    monkeypatch.setattr(ai_chat, "ask", ask)
    bar = chat._voice_bar
    bar._listening = True
    assert chat._voice_snapshot("this function") is None
    bar._window.setChecked(True)
    bar.add_transcript("Other", "What is wrong with this function?", now=1)
    until(lambda: chat._job is None)
    assert calls[0][0] == "gemini-4-hydrogen"
    assert calls[0][1][-1]["content"][1]["type"] == "image_url"
    assert "data:image" not in str(chat._history)
    bar.add_transcript("Other", "Explain dependency injection?", now=7)
    until(lambda: chat._job is None)
    assert shots == [44] and "data:image" not in str(calls[-1])
    monkeypatch.setattr(pet_remote, "private_screen_reason", lambda: "private")
    bar.add_transcript("Other", "Explain this code?", now=13)
    until(lambda: chat._job is None)
    assert "data:image" not in str(calls[-1])
    target[0] = 99
    assert chat._voice_snapshot("this function") is None
    assert not bar._window.isChecked()


def test_practice_profile_review_and_reset(chat, monkeypatch):
    calls = []

    def ask(url, key, model, messages, **kw):
        assert not kw["web"] and kw["host"] is None and not kw["google_search"]
        calls.append(messages)
        return ai_assist.AiReply(["What have you built?", "Why Flutter?", "Feedback here."][len(calls)-1])

    monkeypatch.setattr(interview_dialog, "ask", ask)
    chat._voice_bar._options.click()
    d = chat._interview_dialog
    d.role.setPlainText("Flutter developer")
    d.language.setCurrentText("Bahasa Melayu")
    d.next.click()
    until(lambda: d.job is None)
    assert "Flutter developer" in calls[0][0]["content"]
    d.response.setPlainText("StudentHub")
    d.next.click()
    until(lambda: d.job is None)
    d.response.setPlainText("Cross-platform support")
    d.finish.click()
    until(lambda: d.job is None)
    assert "Feedback here" in d.log.toPlainText()
    assert "StudentHub" in str(calls[-1]) and "Cross-platform support" in str(calls[-1])
    assert not chat._history and chat.interview_usage.completed == 3
    chat.new_chat()
    assert chat._interview_dialog is None and chat.interview_usage.completed == 0


def test_preview_metrics_exclude_missing_or_invalid_times():
    usage = InterviewUsage()
    for first in (0.2, None, 0.4, -1, 3):
        usage.add(ai_assist.AiReply("ok"), 2, first_text=first)
    assert usage.completed == 5
    assert usage.streamed == 2
    assert "0.30 s (2 replies)" in usage.summary()


def test_interview_budget():
    from src.tools.interview import voice_budget

    assert voice_budget("Brief") < voice_budget("Adaptive") < voice_budget("Adaptive", True)
    assert voice_budget("Detailed", True) == voice_budget("Detailed") == 3072


def test_cancel_stops_retry(monkeypatch):
    cancel = threading.Event()

    def fail(*args):
        assert not cancel.is_set()
        cancel.set()
        raise ai_assist._Transient("network")

    def progress(_):
        pass

    progress.cancel = cancel
    monkeypatch.setattr(ai_assist, "_request_once", fail)
    with pytest.raises(ValueError, match="stopped"):
        ai_assist._request("url", "", "path", {}, 1, progress)


@pytest.mark.parametrize("current", [True, False])
def test_only_current_live_disconnect_triggers_fallback(current):
    from src.tools.voice_live_stt import _LiveSpeakerSession

    class Disconnected:
        def recv_json(self):
            raise EOFError

        def close(self):
            pass

    errors = []
    ws = Disconnected()
    session = _LiveSpeakerSession("Other", "fixture", lambda *_: None, lambda *_: None, errors.append)
    try:
        session._ws = ws if current else None
        session._read_loop(ws)
        assert errors == (["Live transcription disconnected."] if current else [])
    finally:
        session.close()

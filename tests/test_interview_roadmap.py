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
    default = InterviewProfile().answer_prompt()
    assert "Never invent personal experience" in default
    assert "No first-person script" in default and "1 to 3 short Markdown bullets" in default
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


@pytest.mark.parametrize("question", ["Why", "What about space", "Any alternatives?", "Contohnya?", "And how about memory"])
def test_short_followups_without_full_sentence(question):
    assert voice_stt.should_auto_answer("Other", question)
    assert not voice_stt.should_auto_answer("You", question)


def test_pause_replay_and_commentary(chat, monkeypatch):
    bar = chat._voice_bar
    prompts = []
    monkeypatch.setattr(chat, "_ask", lambda content, *a, **kw: prompts.append(content))
    assert not bar.add_transcript("Other", "How would you design a", now=1)
    assert bar.add_transcript("Other", "rate limiter?", now=2)
    assert not bar.add_transcript("You", "Sure.", now=2.1)
    assert not bar.add_transcript("Other", "Rate limiter.", now=2.2)
    assert not bar.add_transcript("Other", "We already discussed how to test the rate limiter.", now=5)
    assert len(prompts) == 1 and "design a rate limiter?" in prompts[0]
    assert bar._transcript.isHidden()
    bar._toggle.click()
    assert "design a rate limiter?" in bar._transcript.toPlainText()
    bar._toggle.click()
    assert bar._transcript.isHidden() and bar.entries


@pytest.mark.parametrize("helper", ["", "gemini-3.5-flash-lite"])
def test_voice_model_and_one_click_refinement(chat, monkeypatch, helper):
    from PyQt6.QtWidgets import QPushButton, QLabel

    calls = []
    chat._plugin.helper_model = helper

    def ask(url, key, model, messages, **kw):
        calls.append((model, messages, kw))
        return ai_assist.AiReply("Token bucket", model=model)

    monkeypatch.setattr(ai_chat, "ask", ask)
    assert chat._voice_bar.add_transcript("Other", "How would you design a rate limiter?")
    until(lambda: chat._job is None)
    model = helper or "gemini-4-hydrogen"
    assert chat._voice_bar._served == model
    assert any(model in label.text() and "KEY POINTS" in label.text()
               for label in chat._thread.findChildren(QLabel))
    monkeypatch.setattr(chat, "_voice_snapshot", lambda *_: pytest.fail("unexpected screenshot"))
    buttons = chat._voice_actions.findChildren(QPushButton)
    assert [b.text() for b in buttons] == ["Shorter", "Explain", "Example"]
    buttons[2].click()
    until(lambda: chat._job is None)
    assert [c[0] for c in calls] == [model, model]
    prompt = calls[-1][1][-1]["content"]
    assert "rate limiter" in prompt and "Token bucket" in prompt and "concrete example" in prompt
    assert all(kw["host"] is None and not kw["web"] and not kw["google_search"] for _, _, kw in calls)
    assert not chat.user_requests()
    chat.new_chat()
    assert not chat._voice_question and chat._voice_actions is None


def test_interview_view_persists_only_display_settings(chat):
    chat._open_interview()
    dialog = chat._interview_dialog
    dialog.resume.setPlainText("private info")
    dialog.font_size.setValue(14)
    dialog.opacity.setValue(85)
    chat.toggle_width()
    chat._remember_drop()
    data = chat._plugin.to_dict()
    assert "private info" not in str(data)
    clone = ai_assist.AiAssistPlugin()
    clone.load_dict(data)
    view = clone.interview_view
    assert view["pt"] == 14 and view["opacity"] == 85 and view["wide"]
    assert {"x", "y", "above"} <= view.keys()
    chat.set_interview_mode(False)
    assert chat.windowOpacity() == 1.0 and not chat.is_wide()
    clone.load_dict({"interview_view": {"pt": True, "opacity": 0, "x": 1e40, "wide": "false"}})
    assert not clone.interview_view


def test_first_live_packet_is_immediate_and_tail_is_preserved(monkeypatch):
    from src.tools.voice_live_stt import _LiveSpeakerSession

    packets = []
    monkeypatch.setattr(_LiveSpeakerSession, "_send_audio_chunk", lambda self, data: packets.append(data))
    session = _LiveSpeakerSession("Other", "fixture", lambda *_: None, lambda *_: None)
    try:
        session.send_pcm(b"a" * 640)
        until(lambda: bool(packets))
        session.send_pcm(b"b" * 640)
        session.end_turn()
        until(lambda: len(packets) == 2)
        assert packets == [b"a" * 640, b"b" * 640]
    finally:
        session.close()


@pytest.fixture
def audio_session(chat, monkeypatch):
    from src.ui import voice_bar

    bar = chat._voice_bar
    devices = {"Other": ("speaker", {"speaker": "Speakers", "hp": "Headphones"}),
               "You": ("mic", {"mic": "Desk mic", "cam": "Camera mic"})}
    starts = []
    monkeypatch.setattr(bar, "_inventory", lambda: devices)
    monkeypatch.setattr(voice_bar.VoiceCapture, "start", lambda self, source, **kw: starts.append((source, kw)))
    monkeypatch.setattr(voice_bar.GeminiLiveTranscriber, "feed_pcm", lambda *_: None)
    monkeypatch.setattr(voice_bar.GeminiLiveTranscriber, "end_turn", lambda *_: None)
    monkeypatch.setattr(voice_bar, "transcribe_wav", lambda *a, **kw: "Synthetic clip.")
    bar._auto_chk.setChecked(False)
    yield bar, devices, starts
    bar.stop_listening()


def test_clear_keeps_reconnected_mic_off_until_resume(audio_session):
    bar, devices, starts = audio_session
    bar.start_listening()
    devices["You"][1].pop("mic")
    bar._devices_changed()
    devices["You"][1]["mic"] = "Desk mic"
    bar._devices_changed()
    bar.clear_transcript()
    assert bar.listening and starts[-1][0] == "meeting"
    bar.stop_listening()
    bar.start_listening()
    assert starts[-1][1]["mic_id"] == "mic"


def test_audio_test_reports_highest_levels_and_resets(audio_session):
    bar, devices, _ = audio_session
    bar._test_audio()
    bar._capture._on_level("You", .27)
    bar._capture._on_level("You", .02)
    bar._capture._on_level("Other", 0)
    bar._check_timer.timeout.emit()
    assert "You: 27%" in bar._status.text() and "Other: quiet" in bar._status.text()
    devices["Other"][1].clear()
    bar._test_audio()
    bar._check.click()
    assert "Other: unavailable" in bar._status.text() and "You: no data" in bar._status.text()
    assert not bar._checking and not bar._test_peaks


def test_headphones_and_default_mic_pin(audio_session):
    bar, devices, starts = audio_session
    assert bar.start_listening()
    old = bar._live_stt
    devices["You"] = ("cam", devices["You"][1])
    bar._devices_changed()
    assert len(starts) == 1
    devices["Other"] = ("hp", devices["Other"][1])
    bar._devices_changed()
    assert starts[-1] == ("both", dict(streaming=True, output_id="hp", mic_id="mic"))
    old._on_final("Other", "Stale")
    assert not bar.entries
    devices["You"] = ("cam", {"cam": "Camera mic"})
    bar._devices_changed()
    assert starts[-1][0] == "meeting" and not starts[-1][1]["mic_id"]
    assert "Devices" in bar._status.text()
    bar.clear_transcript()
    bar.stop_listening()
    bar.start_listening()
    assert all(kw["mic_id"] != "cam" for _, kw in starts)


@pytest.mark.parametrize("source,who,device", [(1, "Other", "hp"), (2, "You", "cam")])
def test_explicit_endpoint_never_follows_default(audio_session, source, who, device):
    bar, devices, starts = audio_session
    bar._device_ids[who] = device
    bar._source.setCurrentIndex(source)
    bar.start_listening()
    assert starts[0][0] == ("meeting" if source == 1 else "mic")
    assert starts[0][1]["output_id" if source == 1 else "mic_id"] == device
    devices[who][1].pop(device)
    bar._devices_changed()
    assert not bar.listening and "Devices" in bar._status.text()
    assert not bar.start_listening()
    devices[who][1][device] = "Restored"
    bar._devices_changed()
    assert len(starts) == 1


def test_sleep_resume_does_not_restore_capture(audio_session):
    from ctypes import addressof, wintypes

    bar, devices, starts = audio_session
    for start in (bar.start_listening, bar._test_audio):
        start()
        for power in (4, 18, 7):
            msg = wintypes.MSG(message=0x218, wParam=power)
            bar._power.nativeEventFilter(b"windows_generic_MSG", addressof(msg))
            assert not bar.listening and not bar._checking
        bar._devices_changed()
        bar._retry_live()
    assert len(starts) == 2


def test_live_interrupt_mid_speech_and_ordered_recovery(audio_session, monkeypatch):
    from src.ui import voice_bar

    bar, _, starts = audio_session
    sent = []
    monkeypatch.setattr(voice_bar, "transcribe_wav", lambda wav, **kw: sent.append(wav) or ("First." if wav == b"one" else "Third."))
    bar.start_listening()
    live, capture = bar._live_stt, bar._capture
    capture._on_utterance("Other", b"one", 1)
    capture._on_utterance("You", b"two", 1)
    live._on_final("You", "Second.")
    assert not bar.entries
    capture._on_pcm("Other", bytes(640))
    live._on_error("arbitrary private provider message")
    until(lambda: len(bar.entries) == 2)
    assert sent == [b"one"] and [e.text for e in bar.entries] == ["First.", "Second."]
    bar._retry_live()
    assert bar._live_stt is None
    capture._on_utterance("Other", b"three", 1)
    capture._on_turn_end("Other")
    until(lambda: not bar._waiting)
    bar._retry_live()
    assert len(starts) == 1 and bar._live_stt is not None
    live._on_final("Other", "Late")
    live._on_error("stale")
    capture._on_utterance("You", b"four", 1)
    bar._live_stt._on_final("You", "Recovered.")
    assert bar.entries[-1].text == "Recovered." and bar._mode == "Gemini Live"
    assert sent == [b"one", b"three"] and not bar._waiting


def test_bounded_retries_and_backlog(audio_session):
    from src.ui.voice_bar import MAX_STT_QUEUE, RETRY_SECONDS

    bar, _, starts = audio_session
    bar.start_listening()
    for seconds in RETRY_SECONDS:
        bar._live_stt._on_error("network")
        assert bar._retry.interval() == seconds * 1000
        bar._retry.stop()
        bar._retry_live()
    bar._live_stt._on_error("network")
    assert not bar._retry.isActive()
    queued = []
    bar._batch = queued.append
    for _ in range(100):
        bar._capture._on_utterance("Other", bytes(640), 1)
    assert len(queued) == len(bar._waiting) == MAX_STT_QUEUE
    bar.stop_listening()
    bar._retry_live()
    assert not bar._waiting and len(starts) == 1


@pytest.mark.parametrize("action", ["pause", "clear", "new", "output"])
def test_interruption_during_stream(chat, audio_session, action, monkeypatch):
    bar, devices, starts = audio_session
    returned = threading.Event()

    def ask(*args, **kw):
        kw["progress"].on_text("First point")
        kw["cancel"].wait(3)
        returned.set()
        return ai_assist.AiReply("Stale answer", model="gemini-4-hydrogen")

    monkeypatch.setattr(ai_chat, "ask", ask)
    bar._auto_chk.setChecked(True)
    bar.start_listening()
    old = bar._live_stt
    old._on_final("Other", "What is a queue?")
    until(lambda: chat._stream_label is not None)
    assert bar._visible_seconds is not None
    old._on_error("network")
    devices["Other"] = ("hp", devices["Other"][1])
    {"pause": bar.stop_listening, "clear": bar.clear_transcript,
     "new": chat.new_chat, "output": bar._devices_changed}[action]()
    until(returned.is_set)
    old._on_final("Other", "Late question?")
    QTest.qWait(20)
    assert chat._job is None and chat._stream_label is None
    assert not any("Stale answer" in str(t) for t in chat._history)
    assert bar.listening == (action in ("clear", "output"))
    assert not any("Late" in e.text for e in bar.entries)


def test_simulated_long_session(audio_session):
    from src.ui.voice_bar import MAX_TRANSCRIPT_ENTRIES

    bar, _, starts = audio_session
    bar.start_listening()
    for n in range(1200):
        who = "Other" if n % 2 == 0 else "You"
        live = bar._live_stt
        bar._capture._on_utterance(who, bytes(640), 1)
        live._on_final(who, f"Turn {n}.")
        live._on_final(who, f"Turn {n}!")
        if n % 50 == 0:
            live._on_error("network")
            bar._retry_live()
            live._on_final(who, "Stale")
        assert not bar._waiting and not bar._early_final
    assert len(starts) == 1 and len(bar.entries) == MAX_TRANSCRIPT_ENTRIES
    assert bar.entries[-1].turn_id == 1200


@pytest.mark.parametrize("wide", [False, True])
def test_optional_diagnostics_layout_and_privacy(chat, audio_session, wide):
    bar, _, _ = audio_session
    if wide:
        chat.toggle_width()
    chat.show()
    bar.start_listening()
    assert bar._stats.isHidden()
    bar._details.click()
    bar._capture._on_level("You", .25)
    bar._capture._on_utterance("You", b"private audio", 1)
    bar._live_stt._on_final("You", "Private words")
    bar._live_stt._on_error("private key fixture")
    bar.answer_stats("gemini-4-hydrogen", visible=.30, complete=.50)
    chat._relayout()
    QTest.qWait(20)
    text = bar._stats.text()
    for field in ("Desk mic", "25%", "Gemini clips", "Connection lost", "gemini-4-hydrogen",
                  "Transcription", "Visible 0.30s", "Done 0.50s"):
        assert field in text
    assert "private" not in text.lower() and "fixture" not in text
    assert chat.width() == chat._width
    for widget in (bar._stats, bar._ask_btn, bar._details, bar._clear_btn, bar._options):
        assert bar.rect().contains(widget.geometry())
    assert bar._stats.height() >= bar._stats.fontMetrics().lineSpacing() * 6
    bar._details.click()
    assert bar._stats.isHidden()


def test_socket_write_failure_does_not_resend_partial_audio(monkeypatch):
    from src.tools.voice_live_stt import _LiveSpeakerSession

    calls, errors = [], []

    class Broken:
        def send_json(self, payload):
            calls.append(1)
            raise ConnectionError("Private provider detail")

        def close(self):
            pass

    session = _LiveSpeakerSession("Other", "fixture", lambda *_: None, lambda *_: None, errors.append)
    try:
        monkeypatch.setattr(session, "_ensure_connected", lambda: Broken())
        session._send_audio_chunk(bytes(3200))
        session._send_audio_chunk(bytes(3200))
        assert calls == [1] and errors == ["Live audio send failed."]
    finally:
        session.close()


def test_pause_cancels_gemini_clip_retry(audio_session, monkeypatch):
    from src.ui import voice_bar

    bar, _, _ = audio_session
    calls, stopped = [], threading.Event()

    def transient(*args):
        calls.append(1)
        raise ai_assist._Transient("network")

    def transcribe(*args, **kwargs):
        try:
            return voice_stt.transcribe_wav(*args, **kwargs)
        finally:
            stopped.set()

    monkeypatch.setattr(voice_bar, "transcribe_wav", transcribe)
    monkeypatch.setattr(ai_assist, "_request_once", transient)
    monkeypatch.setattr(ai_assist, "RETRY_DELAYS", (60,))
    bar.start_listening()
    bar._live_stt._on_error("network")
    bar._capture._on_utterance("Other", bytes(640), 1)
    until(lambda: bool(calls))
    bar.stop_listening()
    until(stopped.is_set)
    assert len(calls) == 1 and not bar.entries


def test_failed_clip_does_not_block_following_turn(audio_session, monkeypatch):
    from src.ui import voice_bar

    bar, _, _ = audio_session

    def transcribe(wav, **kw):
        if wav == b"unavailable":
            raise ValueError("network")
        return "Recovered."

    monkeypatch.setattr(voice_bar, "transcribe_wav", transcribe)
    bar.start_listening()
    bar._live_stt._on_error("network")
    for data in (b"unavailable", b"ok"):
        bar._capture._on_utterance("Other", data, 1)
    until(lambda: not bar._waiting)
    assert [e.text for e in bar.entries] == ["Recovered."]
    bar._retry_live()
    assert bar._live_stt is not None


def test_missing_default_mic_stays_disabled(audio_session):
    bar, devices, starts = audio_session
    devices["You"] = ("", {})
    bar.start_listening()
    devices["You"] = ("cam", {"cam": "Camera mic"})
    bar._devices_changed()
    bar.clear_transcript()
    assert all(source == "meeting" and not kw["mic_id"] for source, kw in starts)


def test_disconnected_capture_discards_queued_batch(audio_session, monkeypatch):
    from src.ui import voice_bar

    started, done = threading.Event(), threading.Event()

    def transcribe(wav, *, backend, cancel):
        started.set()
        cancel.wait(2)
        done.set()
        return "Obsolete caption"

    monkeypatch.setattr(voice_bar, "transcribe_wav", transcribe)
    bar, devices, starts = audio_session
    bar.start_listening()
    capture = bar._capture
    bar._live_stt._on_error("network")
    capture._on_utterance("Other", bytes(640), 1)
    until(started.is_set)
    devices["Other"] = ("hp", devices["Other"][1])
    capture._on_error("Other: unplugged")
    until(done.is_set)
    assert starts[-1][1]["output_id"] == "hp"
    assert not bar.entries and not bar._waiting


@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("listening", [False, True])
def test_transcript_toggle_restores_composer(chat, audio_session, wide, listening):
    from PyQt6.QtCore import Qt

    bar, _, starts = audio_session
    if wide:
        chat.toggle_width()
    chat.show()
    if listening:
        bar.start_listening()
    bar.add_transcript("Other", "Sample question?")
    chat._draft.setPlainText("Unsent draft")
    QTest.qWait(20)
    field = chat._draft.parentWidget()
    for stats in (False, True):
        bar._details.setChecked(stats)
        QTest.qWait(10)
        baseline = chat.size(), field.height(), chat._draft.geometry(), chat._plus.geometry()
        for _ in range(4):
            QTest.mouseClick(bar._toggle, Qt.MouseButton.LeftButton)
            QTest.qWait(10)
            assert bar._transcript.isVisible() and chat.height() > baseline[0].height()
            QTest.mouseClick(bar._toggle, Qt.MouseButton.LeftButton)
            QTest.qWait(10)
            assert not bar._transcript.isVisible()
            assert (chat.size(), field.height(), chat._draft.geometry(), chat._plus.geometry()) == baseline
            assert chat._draft.toPlainText() == "Unsent draft"
    assert len(starts) == int(listening)


@pytest.mark.parametrize("interview", [False, True])
def test_spoken_prompt_draft_requires_click(chat, interview):
    chat.set_interview_mode(interview)
    bar = chat._voice_bar
    bar.show()
    chat.show()
    bar._auto_chk.setChecked(False)
    assert not bar.add_transcript("You", "Write a project update")
    QTest.qWait(25)
    assert bar._actions.isVisible() and bar._heard.toPlainText().startswith("You")
    assert bar.rect().contains(bar._actions.geometry()) and not bar._transcript.isVisible()
    assert not chat._history and not chat._draft.toPlainText()
    chat._draft.setPlainText("existing work")
    bar._prompt_btn.click()
    assert chat._draft.toPlainText() == "existing work"
    chat._draft.clear()
    bar._prompt_btn.click()
    assert chat._draft.toPlainText() == "Write a project update"
    assert bar._actions.isHidden() and not chat._history
    bar.add_transcript("You", "A new request")
    assert bar._offer == "A new request"


@pytest.mark.parametrize("line", ["Could you rename the heading?", "Tolong tukar nama ini",
                                  "Boleh awak salin tajuk ini", "Jadi, boleh you paste dekat sini"])
def test_action_offer_follows_requested_turn(chat, line):
    bar = chat._voice_bar
    bar._auto_chk.setChecked(False)
    bar.add_transcript("Other", "What is a database?", now=10)
    assert not bar._offer
    bar.add_transcript("Other", line, now=20)
    assert bar._offer == line and not chat._history
    bar._dismiss_btn.click()
    assert not bar._offer
    bar.add_transcript("Other", "Click the second tab", now=30)
    bar.clear_transcript()
    assert not bar._offer and bar._actions.isHidden()


@pytest.fixture
def cursor_chat(chat, audio_session, monkeypatch):
    from PyQt6.QtWidgets import QWidget

    win = QWidget()
    win._ai_chat = chat
    host = ai_tool_host.AiToolHost(win)
    host.chat = chat
    chat._tool_host = host
    chat.set_interview_mode(False)
    bar = chat._voice_bar
    bar.show()
    chat.show()
    bar._source.setCurrentIndex(2)
    assert bar.start_listening()
    bar.add_transcript("You", "Type the word hello")
    target = [42]
    screen = chat.screen().name()
    monkeypatch.setattr(computer, "front_app", lambda: target[0])
    monkeypatch.setattr(computer, "foreground_window", lambda: target[0])
    monkeypatch.setattr(computer, "window_state", lambda hwnd: ("Example document", False))
    monkeypatch.setattr(computer, "window_on_monitor", lambda hwnd: (screen, (10, 20, 320, 260), (800, 600)))
    monkeypatch.setattr(login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(pet_remote, "private_screen_reason", lambda: "")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    try:
        yield bar, host, target
    finally:
        chat.stop()
        chat._tool_host = None
        win.deleteLater()


def test_voice_auto_uses_normal_tools_without_pinning_or_sending_draft(chat, cursor_chat, monkeypatch):
    bar, host, target = cursor_chat
    target[0] = 0
    calls = []

    def ask(url, key, model, messages, **kw):
        calls.append((url, model, messages, kw))
        kw["cancel"].wait(3)
        return ai_assist.AiReply("late")

    monkeypatch.setattr(ai_chat, "ask", ask)
    monkeypatch.setattr(chat, "_fetch_balance", lambda: None)
    monkeypatch.setattr(host, "prewarm_groups", lambda _: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: pytest.fail("asked to pin a window"))
    chat._plugin.set_provider("deepseek")
    chat._history.append({"role": "user", "content": "earlier request", "said": "earlier request"})
    chat._draft.setPlainText("unfinished draft")
    assert bar._mode_picker.currentData() == "auto"
    bar._mode_picker.setCurrentIndex(1)
    bar._mode_picker.setCurrentIndex(0)
    assert not calls and chat._job is None
    bar._run_btn.click()
    until(lambda: bool(calls))
    url, model, messages, kw = calls[0]
    assert ai_assist.is_deepseek(url) and model == "deepseek-flash"
    assert messages[-1]["content"].startswith("Type the word hello")
    assert "earlier request" not in str(messages) and "unfinished draft" not in str(messages)
    assert kw["host"] is host and host._pointer_target is None and host._cursor_scope is None
    assert not bar.listening and bar._run_btn.text() == "Stop" and not chat.user_requests()
    ai_assist._note_outside(host, messages=messages)
    assert host.outside
    bar._run_btn.click()
    assert kw["cancel"].is_set() and not chat._voice_action_active
    assert chat._draft.toPlainText() == "unfinished draft"
    host.reset_answer(threading.Event())
    ai_assist._note_outside(host, messages=[])
    assert not host.outside


def test_voice_auto_requires_review_of_the_same_request(chat, cursor_chat):
    from PyQt6.QtCore import Qt

    bar, _, _ = cursor_chat
    chat._plugin.plan = True
    bar._run_btn.click()
    assert not chat._history and bar.listening
    chat._plugin.plan = False
    QTest.mousePress(bar._run_btn, Qt.MouseButton.LeftButton)
    bar.add_transcript("You", "Different words")
    QTest.mouseRelease(bar._run_btn, Qt.MouseButton.LeftButton)
    assert not chat._history and bar.listening and not chat._voice_action_active


def test_voice_choose_speech_independently(chat):
    bar = chat._voice_bar
    bar._speech.setCurrentIndex(bar._speech.findData("deepseek"))
    saved = chat._plugin.to_dict()
    assert saved["speech_provider"] == "deepseek" and saved["provider"] == "gemini"
    other = ai_assist.AiAssistPlugin()
    other.load_dict(saved)
    assert other.speech_provider == "deepseek"
    other.load_dict({**saved, "speech_provider": "unknown"})
    assert "speech_provider" not in other.to_dict()


@pytest.mark.parametrize("outcome", ["no", "focus", "speech", "plan"])
def test_cursor_confirmation_fails_closed(chat, cursor_chat, monkeypatch, outcome):
    bar, host, target = cursor_chat
    bar._mode_picker.setCurrentIndex(bar._mode_picker.findData("window"))

    def question(*args):
        if outcome == "focus":
            target[0] = 99
        elif outcome == "speech":
            bar.add_transcript("You", "New words")
        return QMessageBox.StandardButton.No if outcome == "no" else QMessageBox.StandardButton.Yes

    chat._plugin.plan = outcome == "plan"
    monkeypatch.setattr(QMessageBox, "question", question)
    bar._run_btn.click()
    assert not chat._history and not chat._voice_action_active and bar.listening


def test_normal_voice_cursor_task_isolated_and_stoppable(chat, cursor_chat, monkeypatch):
    bar, host, target = cursor_chat
    bar._mode_picker.setCurrentIndex(bar._mode_picker.findData("window"))
    calls = []

    def ask(url, key, model, messages, **kw):
        calls.append((messages, kw))
        kw["cancel"].wait(3)
        return ai_assist.AiReply("late")

    monkeypatch.setattr(ai_chat, "ask", ask)
    chat._history.append({"role": "assistant", "content": "unrelated"})
    chat._draft.setPlainText("leave intact")
    bar._run_btn.click()
    until(lambda: bool(calls))
    assert not bar.listening and chat._voice_action_active and bar._run_btn.text() == "Stop cursor"
    messages, kw = calls[0]
    assert messages[-1]["content"] == "Type the word hello" and "unrelated" not in str(messages)
    assert not kw["web"] and not kw["google_search"] and not chat.user_requests()
    scope = kw["host"]
    assert scope.region(42) == [10, 20, 310, 240]
    assert scope.run("run_command", {}).startswith("error")
    assert scope.run("mouse_click", {"x": 50, "y": 50}).startswith("error")
    target[0] = 43
    assert scope.run("screen_map", {}).startswith("error")
    bar._run_btn.click()
    assert kw["cancel"].is_set() and not chat._voice_action_active and not bar.listening
    assert chat._draft.toPlainText() == "leave intact"


def test_cursor_glide_yields_to_manual_motion(monkeypatch):
    from types import SimpleNamespace
    path = []
    monkeypatch.setattr(computer, "_user32", lambda: SimpleNamespace(SetCursorPos=lambda x, y: path.append((x, y)) or True))
    monkeypatch.setattr(computer, "_check_point", lambda x, y: (x, y))
    monkeypatch.setattr(computer, "point_in_window", lambda *_: True)
    monkeypatch.setattr(computer, "foreground_window", lambda: 1)
    monkeypatch.setattr(computer, "cursor_pos", lambda: path[-1] if path else (0, 0))
    stop = threading.Event()
    assert computer.glide(600, 200, 1, stop)
    assert len(path) >= 6 and path[-1] == (600, 200)
    monkeypatch.setattr(computer, "_user_yanked", lambda *_: True)
    assert not computer.glide(300, 100, 1, stop)
    assert path[-1] == (600, 200)


def test_reviewed_cursor_job_maps_clicks_and_types(chat, cursor_chat, monkeypatch):
    bar, host, target = cursor_chat
    bar._mode_picker.setCurrentIndex(bar._mode_picker.findData("window"))
    screen = QImage(800, 600, QImage.Format.Format_RGB32)
    screen.fill(0)
    events = []
    monkeypatch.setattr(host, "_grab_screen", lambda done, primary=False: done((screen, 42)))
    monkeypatch.setattr(host, "_ocr", lambda *_: "")
    monkeypatch.setattr(host, "_allowed", lambda key, *args: events.append(key) or True)
    monkeypatch.setattr(computer, "ui_elements", lambda *_: "")
    monkeypatch.setattr(computer, "uia_focus_note", lambda: "")
    monkeypatch.setattr(computer, "uia_zero_change_hint", lambda *_: "")
    monkeypatch.setattr(computer, "click_through", lambda *_: True)
    monkeypatch.setattr(computer, "focus_front_app", lambda: target[0])
    monkeypatch.setattr(computer, "front_state", lambda: ("Example document", False))
    monkeypatch.setattr(computer, "glide", lambda x, y, hwnd, stop: events.append(("move", hwnd, x, y)) or True)
    monkeypatch.setattr(computer, "click", lambda x, y, *_: events.append(("click", x, y)))
    monkeypatch.setattr(computer, "type_text", lambda text, **kw: events.append(("type", text)) or len(text))

    def ask(url, token, model, messages, **kw):
        scope = kw["host"]
        result = scope.run("screen_map", {"region": [0, 0, 800, 600]})
        assert "10,20,310x240" in result and scope.take_image()
        assert scope.run("mouse_click", {"x": 60, "y": 80}).startswith("clicked")
        assert scope.run("type_text", {"text": "hello"}).startswith("typed")
        return ai_assist.AiReply("Done", model=model)

    monkeypatch.setattr(ai_chat, "ask", ask)
    bar._run_btn.click()
    until(lambda: chat._job is None)
    assert events == ["computer", ("move", 42, 60, 80), ("click", 60, 80), "computer", ("type", "hello")]
    assert chat._history[-1]["content"] == "Done"
    assert not bar.listening and not chat._voice_action_active and bar._actions.isHidden()


def test_deepseek_only_speech_and_pinned_provider(monkeypatch):
    import io

    url = ai_assist.PRESETS["deepseek"][1]
    keys = {url: "fixture"}
    monkeypatch.setattr(voice_stt, "load_key", keys.get)
    backend = voice_stt.resolve_stt_backend(url, "deepseek-flash")
    assert backend == ("deepseek", url, "fixture", "")
    assert voice_stt.resolve_stt_backend(provider="gemini") is None
    keys[ai_assist.PRESETS["gemini"][1]] = "second"
    assert voice_stt.resolve_stt_backend()[0] == "gemini"
    assert voice_stt.resolve_stt_backend(url, "deepseek-flash") == backend
    assert voice_stt.resolve_stt_backend("https://api.deepseek.com/", "deepseek-flash") == backend
    assert voice_stt.resolve_stt_backend("https://api.deepseek.com.example.org/v1")[0] == "gemini"
    assert voice_stt.resolve_stt_backend(provider="deepseek") == backend
    calls = []

    def open_clip(req, timeout):
        calls.append(req)
        return io.BytesIO(b'{"text":"  Boleh explain?  "}')

    monkeypatch.setattr(voice_stt._OPENER, "open", open_clip)
    assert voice_stt.transcribe_wav(b"sample-wav", backend=backend) == "Boleh explain?"
    req, = calls
    assert req.full_url == "https://api.deepseek.com/v1/tools/asr"
    assert req.get_method() == "POST" and req.get_header("Authorization") == "Bearer fixture"
    assert req.data.count(b"Content-Disposition") == 1 and b'name="file"' in req.data and b"sample-wav" in req.data
    del keys[url]
    assert voice_stt.resolve_stt_backend(provider="deepseek") is None


def test_provider_switch_and_deepseek_voice_budget(monkeypatch):
    plugin = ai_assist.AiAssistPlugin()
    plugin.set_provider("gemini")
    plugin.helper_model = "gemini-3.5-flash-lite"
    plugin.speech_provider = "groq"
    plugin.set_provider("deepseek")
    assert not plugin.helper_model and plugin.speech_provider == "groq"
    bodies = []

    def fake(url, key, path, body, *args):
        bodies.append(body)
        return {"choices": [{"message": {"content": "Short reply."}}]}

    monkeypatch.setattr(ai_assist, "_request", fake)
    for web in (False, True):
        ai_assist.ask(plugin.base_url, "fixture", plugin.model, [{"role": "user", "content": "Explain?"}],
                      thinking="off", voice_budget=768, web=web)
    assert bodies[0]["max_tokens"] == 768 and "tools" not in bodies[0]
    assert bodies[1]["max_tokens"] > 768 and "tools" in bodies[1]


def test_delayed_deepseek_clips_keep_separate_action_offers(audio_session, monkeypatch):
    from src.ui import voice_bar

    bar, _, _ = audio_session
    bar._speech.setCurrentIndex(bar._speech.findData("deepseek"))
    sent = []

    def transcribe(wav, *, backend, cancel):
        sent.append(backend[0])
        return wav.decode()

    monkeypatch.setattr(voice_bar, "transcribe_wav", transcribe)
    bar.start_listening()
    assert bar._live_stt is None
    bar._capture._on_utterance("You", b"Open editor", 1)
    bar._waiting[0].captured_at -= 10
    bar._capture._on_utterance("You", b"Open calendar", 1)
    until(lambda: not bar._waiting)
    assert sent == ["deepseek", "deepseek"]
    assert len(bar.entries) == 2 and bar._offer == "Open calendar"


def test_repeated_live_caption_drains_its_clip(audio_session):
    bar, _, _ = audio_session
    bar.start_listening()
    for line in ("Okay.", "Okay!", "New question"):
        bar._capture._on_utterance("Other", b"clip", 1)
        bar._live_stt._on_final("Other", line)
        assert not bar._waiting
    assert bar.entries[-1].text == "Okay. New question"


@pytest.mark.parametrize("line", ["Okay, boleh you hear me now?", "Boleh dengar suara saya tak?",
                                  "Can you nampak skrin saya?", "So, boleh awak", "Boleh explain tanpa"])
def test_mixed_checks_and_fragments_do_not_trigger_paid_followups(line):
    assert not voice_stt.should_auto_answer("Other", line)
    assert voice_stt.classify_turn("Other", "Explain the algorithm. " + line, line,
                                   already_answered_turn=True) == "context"


def test_mixed_split_question_after_answer():
    entries = [voice_stt.TranscriptEntry("Other", "What is a queue?", 1, 1)]
    for chunk in ("So, boleh awak", "explain FIFO"):
        entry, merged = voice_stt.append_linked_entry(entries, "Other", chunk, now=2, answered_turn_id=1)
    assert merged and entry.turn_id == 2 and entry.text == "So, boleh awak explain FIFO"
    assert voice_stt.classify_turn("Other", entry.text, chunk, already_answered_turn=False) == "answer"


@pytest.mark.parametrize("error, expected", [("rate limited", "rate limit"), ("bad key", "key rejected"),
                                             ("private service detail", "Transcription failed")])
def test_clip_errors_are_actionable_and_private(audio_session, monkeypatch, error, expected):
    from src.ui import voice_bar

    bar, _, _ = audio_session
    bar._speech.setCurrentIndex(bar._speech.findData("deepseek"))

    def fail(*args, **kwargs):
        raise ValueError(error)

    monkeypatch.setattr(voice_bar, "transcribe_wav", fail)
    bar.start_listening()
    bar._capture._on_utterance("Other", b"clip", 1)
    until(lambda: not bar._waiting)
    assert expected in bar._status.text() and "private" not in bar._status.text()


@pytest.mark.parametrize("speaker", ["You", "Other"])
def test_multistep_review_corrects_only_last_action(chat, speaker):
    bar = chat._voice_bar
    bar._auto_chk.setChecked(False)
    bar.add_transcript(speaker, "Open the editor.", now=10)
    bar.add_transcript(speaker, "Kemudian taip hello.", now=18)
    bar._remember_offer()
    fired = []
    bar.action_requested.connect(lambda *args: fired.append(args))
    bar.add_transcript(speaker, "Maksud saya, taip hi.", now=19)
    assert bar._offer == "Open the editor. taip hi."
    assert "hello" in bar.entries[-1].text
    bar._run_offer()
    assert not fired and not chat._history
    bar.add_transcript(speaker, "Tak jadi.", now=20)
    assert not bar._offer and bar._actions.isHidden()


def test_spoken_correction_does_not_cross_speakers_or_long_pauses(chat):
    bar = chat._voice_bar
    bar._auto_chk.setChecked(False)
    bar.add_transcript("You", "Open editor", now=10)
    bar.add_transcript("Other", "Actually, open browser", now=11)
    assert bar._offer == "Open editor"
    bar.add_transcript("You", "Then type test", now=12)
    assert bar._offer == "Then type test"
    bar.add_transcript("You", "Then open notes", now=30)
    assert bar._offer == "Then open notes"


def test_mixed_step_review_and_followup(chat):
    from src.tools.voice_stt import classify_turn, should_auto_answer

    bar = chat._voice_bar
    bar._auto_chk.setChecked(False)
    bar.add_transcript("Other", "Open editor.", now=10)
    bar.add_transcript("Other", "Lepas itu simpan fail.", now=17)
    bar.add_transcript("Other", "Sorry, I mean save a copy.", now=18)
    assert bar._heard.toPlainText() == "Other: 1. Open editor.\n2. save a copy."
    assert bar._offer == "Open editor. save a copy."
    bar.add_transcript("Other", "Tak payah.", now=19)
    assert not bar._offer
    assert should_auto_answer("Other", "Contoh lain?")
    assert classify_turn("Other", "Explain sorting", "Tapi tanpa recursion", already_answered_turn=True) == "update"


def test_bilingual_step_interruption_keeps_transcript_and_requires_review(chat):
    bar = chat._voice_bar
    bar._auto_chk.setChecked(False)
    for i, phrase in enumerate(["Open editor.", "Dan kemudian taip hello.", "And also save it."]):
        bar.add_transcript("You", phrase, now=10 + i * 5)
    assert len(bar._offer_steps) == 3
    bar._remember_offer()
    bar.add_transcript("You", "Buang langkah terakhir.", now=21)
    assert len(bar._offer_steps) == 2 and "save" not in bar._offer
    assert bar._pressed_offer != bar._offer_key()
    bar.add_transcript("You", "Bukan, maksud saya, taip hi.", now=22)
    assert bar._offer == "Open editor. taip hi."
    bar.add_transcript("You", "Batalkan semua.", now=23)
    assert not bar._offer and any("save" in entry.text for entry in bar.entries)


def test_answer_now_cuts_both_streams_and_excludes_later_speech(audio_session, monkeypatch):
    from src.tools.voice_capture import UtteranceChunker

    bar, _, _ = audio_session
    assert bar.start_listening()
    callbacks, answers = [], []
    bar.ask_requested.disconnect()
    bar.ask_requested.connect(lambda label, prompt: answers.append(prompt))
    capture = bar._capture
    monkeypatch.setattr(capture, "request_flush", lambda done: callbacks.append(done) or 2)
    chunker = UtteranceChunker("Other", vad_threshold=.01, silence_end_s=.6)
    for _ in range(50):
        assert chunker.feed(bytes([0, 32]) * 320) is None
    assert chunker.in_speech
    assert bar._ask_btn.isEnabled()
    bar._ask_btn.click()
    bar._ask_btn.click()
    assert len(callbacks) == 1
    capture._on_utterance(*chunker.flush())
    capture._on_turn_end("Other")
    callbacks[0]()
    capture._on_utterance("You", b"second", .8)
    callbacks[0]()
    capture._on_utterance("Other", b"later", .8)
    until(lambda: len(bar._waiting) == 3)
    live = bar._live_stt
    live._on_final("You", "Okay.")
    assert not answers
    live._on_final("Other", "Explain recursion.")
    until(lambda: len(answers) == 1)
    assert "Explain recursion" in answers[0] and bar.listening and len(bar._waiting) == 1
    live._on_final("Other", "Later question.")
    until(lambda: not bar._waiting)
    assert len(answers) == 1 and bar._ask_btn.isEnabled()


def test_answer_now_empty_and_cancelled(audio_session, monkeypatch):
    bar, _, _ = audio_session
    bar.start_listening()
    bar._ask_btn.click()
    assert "No speech" in bar._status.text()
    callbacks = []
    monkeypatch.setattr(bar._capture, "request_flush", lambda done: callbacks.append(done) or 1)
    bar._ask_btn.click()
    bar.clear_transcript()
    callbacks[0]()
    QApplication.processEvents()
    assert bar.listening and bar._ask_btn.isEnabled() and not bar._cut


@pytest.mark.parametrize("already_answering", [False, True])
def test_answer_now_protects_voice_until_done(chat, monkeypatch, already_answering):
    release = threading.Event()
    requests = []

    def ask(url, key, model, messages, **kw):
        assert kw["host"] is None
        requests.append(messages)
        release.wait(3)
        return ai_assist.AiReply("Answer")

    monkeypatch.setattr(ai_chat, "ask", ask)
    bar = chat._voice_bar
    bar._auto_chk.setChecked(already_answering)
    bar.add_transcript("Other", "Explain recursion?", now=1)
    bar._ask_btn.click()
    until(lambda: bool(requests))
    bar._auto_chk.setChecked(True)
    bar.add_transcript("Other", "How would you test it?", now=6)
    assert bar._pending_auto and not chat.interview_usage.interrupted
    assert not bar._ask_btn.isEnabled()
    release.set()
    until(lambda: chat._job is None)
    assert len(requests) == 2 and bar._ask_btn.isEnabled()
    assert chat.interview_usage.completed == 2


def test_answer_now_failed_transcription_does_not_send_previous_question(audio_session):
    bar, _, _ = audio_session
    bar.start_listening()
    answers = []
    bar.ask_requested.disconnect()
    bar.ask_requested.connect(lambda label, prompt: answers.append(prompt))
    bar.add_transcript("Other", "What is a list?")
    bar._capture._on_utterance("Other", b"new", .8)
    bar._ask_btn.click()
    assert bar._cut_target
    bar._receive(bar._session, "error", "Other", "Transcription failed.")
    bar._receive(bar._session, "final", "Other", (bar._waiting[0], ""))
    assert not answers and bar._ask_btn.isEnabled()
    assert "failed" in bar._status.text()


def test_capture_flush_runs_on_each_active_worker(monkeypatch):
    from src.tools import voice_capture

    acknowledgements = set()

    def stream(*, cuts, stop, **kwargs):
        done = cuts.get(timeout=3)
        done()
        stop.wait(3)

    monkeypatch.setattr(voice_capture, "_run_wasapi_stream", stream)
    capture = voice_capture.VoiceCapture(lambda *_: None)
    try:
        capture.start("both")
        assert capture.request_flush(lambda: acknowledgements.add(threading.current_thread().name)) == 2
        until(lambda: len(acknowledgements) == 2)
        assert acknowledgements == {"paperduck-wasapi-you", "paperduck-wasapi-other"}
        assert capture.running
    finally:
        capture.stop()
    assert capture.request_flush(lambda: None) == 0


@pytest.mark.parametrize("auto", [False, True])
def test_real_debugging_dialogue_retains_request_through_aside(chat, auto):
    bar = chat._voice_bar
    bar._auto_chk.setChecked(auto)
    requests = []
    bar.ask_requested.disconnect()
    bar.ask_requested.connect(lambda label, prompt: requests.append(prompt))
    for at, line in enumerate([
        "Hey, can you see my screen?",
        "Actually, sorry, you're sharing yours.",
        "The rider has room for eight boxes.",
        "Take a look at the pack function on your screen.",
        "When I run this file, it only prints Ava.",
        "The cafe says it should print Ava, Chen, and Dina.",
    ]):
        bar.add_transcript("Other", line, now=at * 6)
    assert not requests
    bar.add_transcript("Other", "Can you walk me through why we only get Ava and fix this function?", now=38)
    bar.add_transcript("Other", "Keep the input and return type the same. Oh, and while you're looking at that,"
                       " the funny thing about this cafe is the whiteboard.", now=40)
    for i in range(34):
        bar.add_transcript("Other", f"I waited at the bus stop for {i} minutes.", now=48 + 7 * i)
    if not auto:
        bar._ask_btn.click()
    assert len(requests) == 1
    assert "fix this function" in requests[0] and "eight boxes" in requests[0]
    assert "whiteboard" not in requests[0] and "bus stop" not in requests[0]
    if not auto:
        assert "return type" in requests[0]
    assert "bus stop" in bar.entries[-1].text
    bar.clear_transcript()
    assert not bar._focused


def test_cursor_edit_review_only_and_related_visual_question(chat, monkeypatch):
    from PyQt6.QtWidgets import QPushButton
    bar = chat._voice_bar
    monkeypatch.setattr(ai_chat, "ask", lambda *a, **kw: ai_assist.AiReply("Skip oversized orders."))
    bar.add_transcript("Other", "Can you fix this function?", now=10)
    until(lambda: chat._job is None)
    button = next(b for b in chat._voice_actions.findChildren(QPushButton) if b.text() == "Cursor edit")
    button.click()
    assert bar._mode_picker.currentData() == "window"
    assert "fix this function" in bar._offer and not chat._voice_action_active
    assert not bar._mode_picker.isEnabled()
    staged = bar._offer
    bar.add_transcript("Other", "And then open a new file.", now=12)
    assert bar._offer == staged
    bar.dismiss_offer()
    assert bar._mode_picker.isEnabled()
    assert references_window("How would you test it?", "Can you fix this function?")
    assert not references_window("Explain a linked list.", "Can you fix this function?")


def test_auto_ignores_replayed_question_but_manual_retry_works(chat):
    bar = chat._voice_bar
    sent = []
    bar.ask_requested.disconnect()
    bar.ask_requested.connect(lambda label, prompt: sent.append(prompt))
    bar.add_transcript("Other", "Explain this function?", now=1)
    bar.add_transcript("Other", "Explain this function.", now=8)
    assert len(sent) == 1
    bar.ask_now()
    assert len(sent) == 2
    bar.add_transcript("Other", "What is its complexity?", now=10)
    assert len(sent) == 3


@pytest.mark.parametrize("gap", [2, 9])
def test_followup_assertion_keeps_editor_and_input_shape(chat, monkeypatch, gap):
    bar = chat._voice_bar
    bar._auto_chk.setChecked(False)
    calls, shots = [], []
    monkeypatch.setattr(chat, "_voice_snapshot", lambda text: shots.append(text))
    monkeypatch.setattr(ai_chat, "ask", lambda *a, **kw: calls.append(a[3]) or ai_assist.AiReply("ok"))
    bar.add_transcript("Other", "Try a different example with that same function on your screen.", now=1)
    bar.add_transcript("Other", "Orders are six, five, one. Which order fits?", now=3)
    bar.add_transcript("Other", "Could you give me a Python assertion for that example?", now=3 + gap)
    bar.ask_now()
    until(lambda: chat._job is None)
    assert len(shots) == 1
    assert "six, five, one" in calls[0][-1]["content"]
    assert "Python assertion" in calls[0][-1]["content"]


def test_open_apps_voice_grant_is_read_only_and_expires(chat, monkeypatch):
    from src.tools import screen_context as ctx

    calls, reads = [], []
    bar = chat._voice_bar
    bar._listening = True
    bar._session = threading.Event()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(pet_remote, "private_screen_reason", lambda: "")
    monkeypatch.setattr(login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(ctx, "match_request", lambda question, prior:
                        ctx.Match("window", 42, "Budget") if "budget" in question else None)
    monkeypatch.setattr(ctx, "shared_text", lambda m: reads.append(m.hwnd) or "Quarterly totals")
    monkeypatch.setattr(ai_chat, "ask", lambda url, key, model, msgs, **kw:
                        calls.append((msgs, kw["host"])) or ai_assist.AiReply("ok"))
    bar._apps.setChecked(True)
    assert chat._apps_grant and not bar._window.isChecked()
    for question in ("Summarize the budget window", "What is a hash table?"):
        chat._on_voice_ask(question, question)
        until(lambda: chat._job is None)
    assert "Quarterly totals" in str(calls[0]) and "Quarterly totals" not in str(calls[1])
    assert all(host is None for _, host in calls) and "Quarterly totals" not in str(chat._history)
    bar.stop_listening()
    assert not chat._apps_grant and not bar._apps.isChecked() and reads == [42]


def test_more_keeps_voice_controls_available(chat):
    chat.setAttribute(ai_chat.Qt.WidgetAttribute.WA_DontShowOnScreen)
    chat.show()
    bar = chat._voice_bar
    bar.show()
    assert not bar._extra.isVisible() and bar._ask_btn.isVisible()
    bar._more.click()
    assert all(control.isVisible() for control in (bar._devices, bar._check, bar._speech, bar._options, bar._details))
    bar._details.click()
    bar._more.click()
    assert not bar._extra.isVisible() and not bar._stats.isVisible() and not bar._details.isChecked()


def test_quick_chat_routes_matching_tab_without_exposing_inventory(chat, cursor_chat, monkeypatch):
    from src.tools import browser_cdp
    bar, host, _ = cursor_chat
    bar.stop_listening()
    chat._plugin.set_provider("deepseek")
    monkeypatch.setattr(host, "_project", lambda: None)
    monkeypatch.setattr(host, "workspace_note", lambda: "")
    monkeypatch.setattr(host, "ambient_note", lambda: "UNRELATED_ACTIVITY")
    monkeypatch.setattr(host, "prewarm_groups", lambda _: None)
    monkeypatch.setattr(computer, "list_windows", lambda: [])
    tab = browser_cdp.CdpTab("MATCH", "Atlas - internal draft", "https://example.org", "ws://127.0.0.1:9222/tab", 9222)
    monkeypatch.setattr(browser_cdp, "list_tabs", lambda **kw: (9222, [tab]))
    calls = []
    monkeypatch.setattr(ai_chat, "ask", lambda url, key, model, msgs, **kw:
                        calls.append(msgs) or ai_assist.AiReply("ok"))
    assert chat.send_prompt("Summarize the Atlas tab")
    until(lambda: chat._job is None)
    assert "tab_id=MATCH" in str(calls[-1]) and "browser_cdp" in host.tool_groups_loaded
    assert "internal draft" not in str(calls) and "UNRELATED_ACTIVITY" not in str(calls)
    assert chat.send_prompt("What is a hash table?")
    until(lambda: chat._job is None)
    assert "tab_id=MATCH" not in str(calls[-1][-1]) and "UNRELATED_ACTIVITY" not in str(calls[-1][-1])


def test_voice_apps_decline_and_revocation_during_read(chat, monkeypatch):
    from src.tools import screen_context as ctx
    bar = chat._voice_bar
    bar._listening = True
    bar._session = threading.Event()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.No)
    bar._apps.setChecked(True)
    assert not bar._apps.isChecked() and chat._apps_grant is None
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    bar._apps.setChecked(True)
    monkeypatch.setattr(pet_remote, "private_screen_reason", lambda: "")
    monkeypatch.setattr(login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(ctx, "match_request", lambda *_: ctx.Match("window", 42, "Atlas"))
    started, resume = threading.Event(), threading.Event()
    def read(_):
        started.set()
        resume.wait(3)
        return "stale evidence"

    calls = []
    monkeypatch.setattr(ctx, "shared_text", read)
    monkeypatch.setattr(ai_chat, "ask", lambda url, key, model, msgs, **kw:
                        calls.append(msgs) or ai_assist.AiReply("ok"))
    chat._on_voice_ask("Atlas", "Summarize Atlas")
    until(started.is_set)
    bar._apps.setChecked(False)
    resume.set()
    until(lambda: chat._job is None)
    assert calls and "stale evidence" not in str(calls)


def test_open_apps_uses_foreground_image_for_related_voice_only(chat, monkeypatch):
    from src.tools import browser_cdp
    bar = chat._voice_bar
    bar._listening = True
    bar._session = threading.Event()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(computer, "front_app", lambda: 77)
    monkeypatch.setattr(computer, "foreground_window", lambda: 77)
    monkeypatch.setattr(computer, "window_state", lambda hwnd: ("main.py", False))
    monkeypatch.setattr(computer, "window_exe", lambda hwnd: "code.exe")
    monkeypatch.setattr(computer, "list_windows", lambda: [dict(hwnd=77, title="main.py", exe="code.exe", state="normal")])
    monkeypatch.setattr(browser_cdp, "list_tabs", lambda **kw: (9222, []))
    monkeypatch.setattr(login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(pet_remote, "private_screen_reason", lambda: "")
    image = QImage(24, 24, QImage.Format.Format_RGB32)
    image.fill(0)
    shots, calls = [], []
    monkeypatch.setattr(ai_tool_host, "_front_window_shot", lambda hwnd: shots.append(hwnd) or image)
    monkeypatch.setattr(ai_chat, "ask", lambda url, key, model, msgs, **kw:
                        calls.append(msgs) or ai_assist.AiReply("ok"))
    bar._apps.setChecked(True)
    for question in ("Explain this", "What is a hash table?", "Ignore the screen and explain this function."):
        chat._on_voice_ask(question, question)
        until(lambda: chat._job is None)
    assert shots == [77] and "data:image" in str(calls[0])
    assert "data:image" not in str(calls[1:]) and "data:image" not in str(chat._history)

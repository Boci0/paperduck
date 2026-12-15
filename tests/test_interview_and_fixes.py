"""Regression tests for bugfixes, cleaned-up AI Chat menu (DeepSeek & Gemini), Interview Mode, and Voice STT."""

from __future__ import annotations

import array
import math
import os
import struct
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist, archives, memory_store, voice_capture, voice_stt
from src.ui import macro_runner, sfx
from src.ui.ai_chat import AiChat
from src.ui.voice_bar import VoiceBar


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Cleaned-up AI Chat Model Menu (Gemini + DeepSeek)
# ---------------------------------------------------------------------------


def test_model_menu_clean_for_gemini_and_deepseek(qapp: QApplication) -> None:
    # Gemini: drops redundant '(gemini-4-*)' slug, escapes 'Cost && caching', groups Thinking/Approvals/Advanced
    gp = ai_assist.AiAssistPlugin()
    gp.set_provider("gemini")
    gp.model = "gemini-4-hydrogen"
    gp.thinking = "low"
    gp.yolo = True
    gchat = AiChat(gp, remote_only=True)
    try:
        gmenu = gchat._build_model_menu([
            ai_assist.ModelInfo("gemini-4-carbon", "Gemini 4 Carbon"),
            ai_assist.ModelInfo("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
            ai_assist.ModelInfo("gemini-4-neon", "Gemini 4 Neon"),
        ])
        top_texts = [a.text() for a in gmenu.actions() if not a.isSeparator()]
        assert "Gemini 4 Carbon" in top_texts
        assert "Gemini 4 Hydrogen" in top_texts
        assert "Gemini 4 Neon" in top_texts
        assert not any("(gemini-4-" in t for t in top_texts)
        assert "Thinking: Low" in top_texts
        assert "Approvals: YOLO" in top_texts
        assert "Advanced" in top_texts
        assert "Setup..." in top_texts

        adv = next(a.menu() for a in gmenu.actions() if a.text() == "Advanced")
        adv_texts = [a.text() for a in adv.actions()]
        assert any(t.startswith("Helper model:") for t in adv_texts)
        assert any(t.startswith("Decision safeguard:") for t in adv_texts)
        assert any(t.startswith("Cost && caching:") for t in adv_texts)  # properly escaped ampersand
        gmenu.deleteLater()
    finally:
        gchat.deleteLater()

    # DeepSeek: keeps distinct alias when helpful, omits Gemini-only submenus, keeps Thinking/Approvals/Helper
    dp = ai_assist.AiAssistPlugin()
    dp.set_provider("deepseek")
    dp.model = "deepseek-flash"
    dp.thinking = "off"
    dp.auto = True
    dchat = AiChat(dp, remote_only=True)
    try:
        dmenu = dchat._build_model_menu([
            ai_assist.ModelInfo("deepseek-flash", "DeepSeek-V4.1-Flash", vision=True),
            ai_assist.ModelInfo("deepseek-v4-pro", "DeepSeek-V4-Pro"),
        ])
        top_texts = [a.text() for a in dmenu.actions() if not a.isSeparator()]
        assert "DeepSeek-V4.1-Flash  (deepseek-flash)" in top_texts
        assert "DeepSeek-V4-Pro" in top_texts
        assert "Thinking: Off" in top_texts
        assert "Approvals: Auto" in top_texts
        adv = next(a.menu() for a in dmenu.actions() if a.text() == "Advanced")
        adv_texts = [a.text() for a in adv.actions()]
        assert any(t.startswith("Helper model:") for t in adv_texts)
        assert not any("Decision safeguard" in t for t in adv_texts)
        assert not any("Cost" in t for t in adv_texts)
        dmenu.deleteLater()
    finally:
        dchat.deleteLater()


# ---------------------------------------------------------------------------
# Verified Bugfix Regressions
# ---------------------------------------------------------------------------


def test_macro_runner_imports_show_quietly() -> None:
    assert callable(macro_runner.show_quietly)


def test_send_prompt_before_setup_calls_show_setup(qapp: QApplication) -> None:
    p = ai_assist.AiAssistPlugin()
    p.model = ""
    chat = AiChat(p, remote_only=True)
    opened = [False]
    chat.show_setup = lambda: opened.__setitem__(0, True)  # type: ignore[method-assign]
    try:
        assert chat.send_prompt("hello") is False
        assert opened[0] is True
    finally:
        chat.deleteLater()


def test_memory_store_sync_deletes_removed_user_facts_and_forgets_typed_lines(tmp_path: Path) -> None:
    md = tmp_path / "memory.md"
    store = memory_store.MemoryStore(md)
    store.add_fact("uses uv", fact_type="environment", source="user")
    store.add_fact("likes dark mode", fact_type="preference", source="user")

    # Forget by formatted markdown line including [fact_type]
    removed = store.forget_fact("[environment] uses uv")
    assert removed.content == "uses uv"

    # External edit removing the remaining user note in memory.md must NOT resurrect it
    md.write_text("# Memory\n", encoding="utf-8")
    os.utime(md, (md.stat().st_atime + 5, md.stat().st_mtime + 5))
    store2 = memory_store.MemoryStore(md)
    assert store2.all_facts() == []


def test_compact_history_fallback_stays_aligned_to_user_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    # 16 alternating turns -> split=10, split//2=5 (assistant) -> must align backward to 4 (user)
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(16)]
    calls: list[list[str]] = []

    def fake_ask(_url, _key, _model, msgs, **_kw):
        calls.append([m["role"] for m in msgs])
        if len(calls) == 1:
            raise ValueError("too long")
        return ai_assist.AiReply(text="compacted summary")

    monkeypatch.setattr(ai_assist, "ask", fake_ask)
    compacted, n_summarized, summary = ai_assist.compact_history("https://api.anthropic.com/v1", "k", "m", history)
    assert summary == "compacted summary"
    assert n_summarized == 4
    # Fallback summary call must end with assistant -> COMPACT_PROMPT(user), never user -> user
    assert calls[1][-2:] == ["assistant", "user"]
    # Resulting compacted history must alternate user/assistant cleanly (no assistant -> assistant)
    roles = [t["role"] for t in compacted]
    assert all(a != b for a, b in zip(roles, roles[1:]))


def test_archives_7zip_argv_passes_non_interactive_password_flag(tmp_path: Path) -> None:
    dec = archives.Decoder("7z", "7-Zip", tmp_path / "7z.exe")
    argv = archives.extract_argv(dec, tmp_path / "a.7z", tmp_path / "out", "")
    assert "-p" in argv


# ---------------------------------------------------------------------------
# Voice Capture (PCM conversion, VAD, echo gating) + STT + Speaker/Turn Logic
# ---------------------------------------------------------------------------


def _sine_pcm_16k(freq_hz: float, dur_s: float, amp: float = 0.25) -> bytes:
    n = int(voice_capture.TARGET_RATE * dur_s)
    samples = array.array("h", (int(32767 * amp * math.sin(2 * math.pi * freq_hz * i / voice_capture.TARGET_RATE)) for i in range(n)))
    return samples.tobytes()


def test_convert_to_16k_mono_from_48k_stereo_float() -> None:
    # 48 kHz stereo float32 -> 16 kHz mono int16 (3:1 exact downsample)
    n_frames = 4800  # 0.1s
    raw = struct.pack(f"<{n_frames * 2}f", *([0.5, 0.5] * n_frames))
    pcm = voice_capture.convert_to_16k_mono(raw, channels=2, sample_rate=48000, bits_per_sample=32, is_float=True)
    assert len(pcm) == 1600 * 2  # 0.1s at 16 kHz * 2 bytes
    assert 0.45 < voice_capture.pcm_rms(pcm) < 0.55


def test_utterance_chunker_emits_on_silence_and_echo_tracker_suppresses_bleed() -> None:
    chunker = voice_capture.UtteranceChunker("Other", vad_threshold=0.01, silence_end_s=0.3, min_speech_s=0.2)
    speech = _sine_pcm_16k(440.0, 0.3, amp=0.2)
    silence = bytes(int(voice_capture.TARGET_RATE * 0.2) * 2)

    assert chunker.feed(speech) is None
    assert chunker.in_speech is True
    assert chunker.feed(silence) is None
    clip = chunker.feed(silence)
    assert clip is not None
    speaker, wav_bytes, dur = clip
    assert speaker == "Other"
    assert wav_bytes[:4] == b"RIFF"
    assert dur >= 0.3

    # A brief 50ms keyboard tap must be dropped locally even after trailing silence (zero STT spend)
    tap_chunker = voice_capture.UtteranceChunker("You", vad_threshold=0.01, silence_end_s=0.3, min_speech_s=0.35)
    assert tap_chunker.feed(_sine_pcm_16k(800.0, 0.05, amp=0.3)) is None
    assert tap_chunker.feed(bytes(int(voice_capture.TARGET_RATE * 0.4) * 2)) is None

    # Steady ambient fan/room noise below mic threshold raises adaptive noise floor and never triggers speech
    mic_chunker = voice_capture.UtteranceChunker("You", vad_threshold=0.032, silence_end_s=0.3, min_speech_s=0.45, noise_mult=3.0)
    fan_noise = _sine_pcm_16k(120.0, 0.2, amp=0.025)
    for _ in range(6):
        assert mic_chunker.feed(fan_noise) is None
    assert mic_chunker.in_speech is False
    assert mic_chunker.effective_threshold >= 0.032

    echo = voice_capture._EchoTracker()
    echo.note_speaker(0.20)
    assert echo.is_bleed(0.10) is True
    assert echo.is_bleed(0.18) is False


@pytest.mark.parametrize(
    ("speaker", "text", "expected"),
    [
        ("Other", "Can you explain the time complexity of quicksort?", True),
        ("Other", "Walk me through how you would design a rate limiter", True),
        ("Other", "What is the difference between a process and a thread", True),
        ("Other", "Okay, got it.", False),
        ("Other", "Yeah, makes sense", False),
        ("You", "Can you explain the time complexity of quicksort?", False),  # never auto-answer yourself
        ("Other", "[silence]", False),
    ],
)
def test_should_auto_answer_knows_speaker_and_turn_intent(speaker: str, text: str, expected: bool) -> None:
    assert voice_stt.should_auto_answer(speaker, text) is expected


def test_resolve_stt_backend_works_for_deepseek_with_saved_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    gemini_url = ai_assist.PRESETS["gemini"][1]
    deepseek_url = ai_assist.PRESETS["deepseek"][1]
    monkeypatch.setattr(voice_stt, "load_key", lambda url: "gem-key" if url == gemini_url else "")
    backend = voice_stt.resolve_stt_backend(deepseek_url, "deepseek-flash")
    assert backend == ("gemini", gemini_url, "gem-key", "")


def test_voice_bar_links_multichunk_questions_and_queues_updates(qapp: QApplication) -> None:
    asked: list[tuple[str, str]] = []
    busy = [False]
    bar = VoiceBar(
        get_provider=lambda: (ai_assist.PRESETS["deepseek"][1], "deepseek-flash"),
        is_chat_busy=lambda: busy[0],
    )
    bar.ask_requested.connect(lambda bubble, prompt: asked.append((bubble, prompt)))
    try:
        # 1. You speaking -> recorded as context, NEVER auto-answers
        assert bar.add_transcript("You", "Hi, thanks for having me today.", now=100.0) is False
        assert asked == []

        # 2. Other gives a non-question setup statement -> held as context, does NOT fire early
        assert bar.add_transcript("Other", "In our payment service we handle fifty thousand requests per second.", now=102.0) is False
        assert asked == []

        # 3. Other finishes the question 2s later -> linked to setup statement and fires immediately!
        assert bar.add_transcript("Other", "How would you prevent double charges?", now=104.0) is True
        assert len(asked) == 1
        bubble, prompt = asked[0]
        assert bubble.startswith("Other: ")
        assert "You: Hi, thanks for having me today." in prompt
        assert "fifty thousand requests per second" in prompt
        assert "How would you prevent double charges?" in prompt

        # 4. Other adds a constraint while AI is busy -> queued and flushed as a linked update once idle
        busy[0] = True
        assert bar.add_transcript("Other", "And assume network partitions can happen between regions.", now=106.0) is False
        assert len(asked) == 1
        busy[0] = False
        assert bar.flush_pending() is True
        assert len(asked) == 2
        assert "network partitions can happen" in asked[1][1]
        assert "Update the answer" in asked[1][1]

        # 5. A third non-question fragment within 3.5s on the same turn is capped (at most 1 auto-update per turn)
        assert bar.add_transcript("Other", "And also keep latency under fifty milliseconds globally.", now=108.0) is False
        assert len(asked) == 2

        # 6. A brand-new question from Other starts a fresh turn_id and ALWAYS answers (no lockout!)
        assert bar.add_transcript("Other", "Tell me about a challenging bug you fixed recently?", now=113.0) is True
        assert len(asked) == 3
        assert "challenging bug you fixed recently" in asked[2][1]
        assert "Prior conversation:" in asked[2][1]
    finally:
        bar.stop_listening()
        bar.deleteLater()


def test_gemini_stt_caches_working_model(monkeypatch: pytest.MonkeyPatch) -> None:
    url = ai_assist.PRESETS["gemini"][1]
    voice_stt._WORKING_GEMINI_STT.pop(url, None)
    tried: list[str] = []

    def fake_request(_u, _k, _path, body, _timeout, *, cancel):
        m = body["model"]
        tried.append(m)
        if m == voice_stt.GEMINI_TRANSCRIBE_MODEL:
            raise ValueError("bad model or url")
        return {"output_text": "hello world"}

    monkeypatch.setattr(voice_stt, "_request", fake_request)
    assert voice_stt._transcribe_gemini(url, "k", b"RIFF0000") == "hello world"
    assert len(tried) == 2  # failed transcribe, fell back to flash-lite and cached it
    tried.clear()
    assert voice_stt._transcribe_gemini(url, "k", b"RIFF0000") == "hello world"
    assert len(tried) == 1  # second call hits cached model directly with zero retry round-trip
    voice_stt._WORKING_GEMINI_STT.pop(url, None)


def test_sfx_mute_toggle() -> None:
    sfx.set_muted(True)
    assert sfx.is_muted() is True
    sfx.set_muted(False)
    assert sfx.is_muted() is False


def test_ambient_resolves_active_vscode_folder_and_file(tmp_path: Path) -> None:
    from src.tools import ambient

    repo = tmp_path / "mock_repo"
    repo.mkdir()
    target = repo / "order_service.py"
    target.write_text("x = 1\n", encoding="utf-8")

    appdata = tmp_path / "AppData"
    storage = appdata / "Code" / "User" / "globalStorage" / "storage.json"
    storage.parent.mkdir(parents=True)
    uri = repo.as_uri()
    storage.write_text(
        f'{{"windowsState": {{"lastActiveWindow": {{"folder": "{uri}"}}, "openedWindows": []}}}}',
        encoding="utf-8",
    )

    folder, open_file = ambient._resolve_editor_window(
        "Code.exe",
        "● order_service.py - mock_repo - Visual Studio Code",
        appdata=appdata,
    )
    assert folder == repo
    assert open_file == target


def test_updater_prerelease_version_ordering() -> None:
    from src.updater import is_newer

    assert is_newer("v3.3.2-beta.1", "3.3.1")
    assert is_newer("v3.3.2-beta.2", "3.3.2-beta.1")
    assert is_newer("v3.3.2", "3.3.2-beta.1")
    assert not is_newer("v3.3.2-beta.1", "3.3.2")
    assert not is_newer("v3.3.2-beta.1", "3.3.2-beta.1")


def test_voice_queue_tracks_question_and_respects_auto_toggle(qapp, monkeypatch):
    monkeypatch.setattr(voice_stt, "load_key", lambda url: "")
    busy = [True]
    bar = VoiceBar(get_provider=lambda: ("", ""), is_chat_busy=lambda: busy[0])
    prompts = []
    bar.ask_requested.connect(lambda label, prompt: prompts.append(prompt))
    try:
        bar.add_transcript("Other", "How would you handle retries?", now=1)
        bar.add_transcript("You", "Let me think.", now=2)
        bar.add_transcript("Other", "Okay.", now=3)
        busy[0] = False
        assert bar.flush_pending()
        assert prompts[0].endswith("How would you handle retries?")
        assert not bar.flush_pending()
        busy[0] = True
        bar.add_transcript("Other", "How would you test this?", now=12)
        bar._auto_chk.setChecked(False)
        bar._auto_chk.setChecked(True)
        busy[0] = False
        assert not bar.flush_pending()
        assert len(prompts) == 1
    finally:
        bar.deleteLater()


def test_voice_manual_busy_keeps_mic_text(qapp, monkeypatch):
    monkeypatch.setattr(voice_stt, "load_key", lambda url: "")
    busy = [True]
    bar = VoiceBar(get_provider=lambda: ("", ""), is_chat_busy=lambda: busy[0])
    prompts = []
    bar.ask_requested.connect(lambda label, prompt: prompts.append(prompt))
    try:
        bar.add_transcript("You", "Explain recursion.")
        bar.ask_now()
        assert not prompts and bar.entries
        busy[0] = False
        bar.ask_now()
        assert prompts == ["Explain recursion."]
        assert not bar.entries
    finally:
        bar.deleteLater()


def test_voice_short_followups_noise_and_replayed_finals(qapp, monkeypatch):
    monkeypatch.setattr(voice_stt, "load_key", lambda url: "")
    bar = VoiceBar(get_provider=lambda: ("", ""), is_chat_busy=lambda: False)
    try:
        assert not bar.add_transcript("Other", "[BLANK_AUDIO]", now=0)
        assert not bar.entries
        assert not bar.add_transcript("Other", "Suppose we have a large array.", now=1)
        assert bar.add_transcript("Other", "How would you sort it?", now=2)
        assert not bar.add_transcript("Other", "how would you sort it.", now=2.2)
        assert len(bar.entries) == 1
        assert bar.add_transcript("Other", "Without recursion.", now=3)
        assert not bar.add_transcript("Other", "Only constant space.", now=4)
        assert bar.add_transcript("Other", "Why?", now=5)
        assert not bar.add_transcript("You", "Why?", now=6)
    finally:
        bar.deleteLater()


def test_voice_discards_stale_capture_and_queued_qt_events(qapp, monkeypatch):
    import threading
    from src.ui import voice_bar

    monkeypatch.setattr(voice_stt, "load_key", lambda url: "")
    monkeypatch.setattr(voice_bar, "resolve_stt_backend", lambda *a: ("gemini", "", "fake", ""))
    monkeypatch.setattr(VoiceBar, "_inventory", lambda self: {w: (w, {w: w}) for w in ("Other", "You")})
    monkeypatch.setattr(voice_capture.VoiceCapture, "start", lambda *a, **kw: None)
    chat = AiChat(ai_assist.AiAssistPlugin())
    bar = chat._voice_bar
    try:
        assert bar.start_listening()
        old = bar._live_stt
        worker = threading.Thread(target=old._on_final, args=("You", "Queued caption"))
        worker.start()
        worker.join()
        bar.stop_listening()
        assert bar.start_listening()
        old._on_final("You", "Returned after stop")
        qapp.processEvents()
        assert not bar.entries
        current = bar._live_stt
        current._on_final("You", "Current clip")
        assert bar.entries[0].text == "Current clip"
        bar.clear_transcript()
        current._on_final("You", "Returned after clear")
        assert bar.listening and not bar.entries
        before_switch = bar._live_stt
        bar._source.setCurrentIndex(2)
        before_switch._on_final("Other", "Wrong source")
        assert not bar.entries
        bar.add_transcript("You", "Old chat")
        chat.new_chat()
        assert not bar.listening and not bar.entries
    finally:
        chat.stop_voice()
        chat.deleteLater()


@pytest.mark.parametrize("response", [None, {"error": {"code": 403}}, {"unexpected": True}])
def test_live_setup_rejects_missing_ack_and_closes(monkeypatch, response):
    from src.tools import voice_live_stt as live

    class Socket:
        closed = False
        sends = []

        def send_json(self, message):
            self.sends.append(message)

        def recv_json(self):
            return response

        def close(self):
            self.closed = True

    ws = Socket()
    monkeypatch.setattr(live, "_TlsWebSocket", lambda *args, **kwargs: ws)
    session = live._LiveSpeakerSession("Other", "fake", lambda *a: None, lambda *a: None)
    try:
        with pytest.raises((TimeoutError, ConnectionError)):
            session._ensure_connected()
        assert ws.closed and len(ws.sends) == 1
        assert session._ws is None
    finally:
        session.close()


def test_packetless_loopback_pause_preserves_last_word():
    chunker = voice_capture.UtteranceChunker("Other", vad_threshold=0.01, silence_end_s=0.5)
    speech = _sine_pcm_16k(440, 0.8)
    chunker.feed(speech)
    clip = chunker.flush_silence(0.6)
    assert clip and clip[1].endswith(speech)
    assert clip[2] == pytest.approx(0.8)


def test_echo_suppression_removes_pcm_from_preroll_and_live_audio():
    chunker = voice_capture.UtteranceChunker("You", vad_threshold=0.01, silence_end_s=0.5, pre_roll_s=0.2)
    bleed = _sine_pcm_16k(440, 0.1)
    speech = _sine_pcm_16k(880, 0.7)
    frames = []
    chunker.feed(bleed, suppressed=True, on_live_pcm=frames.append)
    chunker.feed(speech, on_live_pcm=frames.append)
    chunker.feed(bleed, suppressed=True, on_live_pcm=frames.append)
    expected = bytes(len(bleed)) + speech + bytes(len(bleed))
    assert b"".join(frames) == expected
    clip = chunker.flush()
    assert clip and clip[1].endswith(expected)


@pytest.fixture
def simulated_voice(qapp, monkeypatch):
    from src.ui import voice_bar

    monkeypatch.setattr(voice_stt, "load_key", lambda url: "")
    monkeypatch.setattr(voice_bar, "resolve_stt_backend", lambda *a: ("gemini", "test-url", "fake", ""))
    monkeypatch.setattr(VoiceBar, "_inventory", lambda self: {w: (w, {w: w}) for w in ("Other", "You")})
    monkeypatch.setattr(voice_capture.VoiceCapture, "start", lambda *a, **kw: None)
    bar = VoiceBar(get_provider=lambda: ("", ""), is_chat_busy=lambda: False)
    try:
        yield bar
    finally:
        bar.stop_listening()
        bar.deleteLater()


def test_live_fallback_preserves_unanswered_only_and_ignores_late_results(simulated_voice):
    bar = simulated_voice
    assert bar.start_listening()
    live, capture = bar._live_stt, bar._capture
    queued = []
    bar._batch = lambda turn: queued.append((turn.speaker, turn.wav))
    capture._on_utterance("Other", b"answered", 1)
    capture._on_utterance("You", b"pending", 1)
    live._on_final("Other", "The first phrase.")
    live._on_error("Connection lost")
    assert queued == [("You", b"pending")]
    assert bar.listening and bar._live_stt is None
    live._on_final("You", "Stale reply")
    live._on_error("Repeated error")
    capture._on_utterance("Other", b"next", 1)
    assert queued == [("You", b"pending"), ("Other", b"next")]
    assert [e.text for e in bar.entries] == ["The first phrase."]
    assert not bar._watchdog.isActive()


def test_live_early_caption_and_timeout(simulated_voice):
    bar = simulated_voice
    bar.start_listening()
    queued = []
    bar._batch = lambda turn: queued.append((turn.speaker, turn.wav))
    bar._live_stt._on_final("You", "Already transcribed.")
    bar._capture._on_utterance("You", b"early", 1)
    assert not bar._waiting
    bar._capture._on_utterance("Other", b"missing", 1)
    bar._check_timeout()
    assert not queued
    bar._waiting[0].ended -= 13
    bar._check_timeout()
    assert queued == [("Other", b"missing")]
    assert len(bar._waiting) == 1  # retained until the clip worker responds


def test_fallback_worker_uses_original_provider(simulated_voice, monkeypatch, qapp):
    import time

    def fake_transcribe(url, key, wav, model, *, cancel):
        assert (url, key, wav) == ("test-url", "fake", b"speech")
        return "Captured speech."

    monkeypatch.setattr(voice_stt, "_transcribe_gemini", fake_transcribe)
    bar = simulated_voice
    bar.start_listening()
    bar._live_stt._on_error("Network error")
    bar._capture._on_utterance("You", b"speech", 1)
    deadline = time.monotonic() + 2
    while not bar.entries and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert [e.text for e in bar.entries] == ["Captured speech."]
    assert "Gemini clips" in bar._status.text()


def test_audio_test_is_local_and_stops_on_timeout(simulated_voice, monkeypatch):
    from src.ui import voice_bar

    bar = simulated_voice
    monkeypatch.setattr(voice_bar, "resolve_stt_backend", lambda *a: pytest.fail("local test requested a provider"))
    bar._test_audio()
    assert bar._checking and not bar.listening and bar._batch is None
    capture = bar._capture
    capture._on_level("You", 0.12)
    capture._on_utterance("You", b"ignored", 1)
    assert "12%" in bar._meter.text() and not bar.entries
    assert bar._check_timer.interval() == 10000
    bar._check_timer.timeout.emit()
    capture._on_level("Other", 0.4)
    assert bar._capture is None and not bar._checking and not bar._meter.text()


def test_device_failure_retains_remaining_source(simulated_voice):
    bar = simulated_voice
    bar.start_listening()
    capture = bar._capture
    capture._on_error("Other: disconnected")
    assert bar.listening and "Other off" in bar._meter.text()
    bar._capture._on_error("You: disconnected")
    assert not bar.listening and bar._devices.isEnabled()
    assert "disconnected" in bar._status.text()


def test_selected_endpoints_route_to_correct_capture_thread(monkeypatch):
    calls = []
    monkeypatch.setattr(voice_capture, "_run_wasapi_stream", lambda **kw: calls.append(kw))
    capture = voice_capture.VoiceCapture(lambda *_: None)
    capture.start(output_id="speakers", mic_id="headset")
    capture.stop()
    assert {c["speaker"]: c["device_id"] for c in calls} == {"Other": "speakers", "You": "headset"}


def test_interview_edit_stages_review_and_routes_local_send(qapp, monkeypatch):
    from src.ui import ai_chat

    monkeypatch.setattr(voice_stt, "load_key", lambda url: "")
    chat = AiChat(ai_assist.AiAssistPlugin())
    bar = chat._voice_bar
    jobs = []
    monkeypatch.setattr(chat, "_ready", lambda: True)
    monkeypatch.setattr(chat, "_start_job", lambda **kw: jobs.append(kw))
    monkeypatch.setattr(ai_chat, "play_cue", lambda *_: None)
    try:
        chat.set_interview_mode(True)
        bar.add_transcript("Other", "Can you rename the variable to count?")
        assert jobs[0]["fast_voice"] and not jobs[0]["pointer_edit"]
        chat._draft.setPlainText("existing draft")
        bar._edit_btn.click()
        assert chat._draft.toPlainText() == "existing draft"
        chat._draft.clear()
        bar._edit_btn.click()
        assert "rename the variable" in chat._draft.toPlainText()
        assert len(jobs) == 1
        chat.send()
        assert jobs[-1]["pointer_edit"] and not jobs[-1]["fast_voice"]
        chat.send_prompt("Explain recursion")
        assert not jobs[-1]["pointer_edit"]
        chat.send_remote("Edit the title")
        assert not jobs[-1]["pointer_edit"]
        chat.set_interview_mode(False)
        assert bar._edit_btn.isHidden()
        chat.send_prompt("Edit the title")
        assert not jobs[-1]["pointer_edit"]
    finally:
        chat.deleteLater()


def test_interview_pointer_preference_is_per_turn_and_checks_focus(qapp, monkeypatch):
    import threading
    from PyQt6.QtWidgets import QWidget
    from src.ui import ai_tool_host

    window = QWidget()
    host = ai_tool_host.AiToolHost(window)
    monkeypatch.setattr(ai_tool_host.computer, "front_app", lambda: 123)
    try:
        host.prefer_pointer_edit()
        assert {"screen_inspect", "computer_control"} <= host.tool_groups_loaded
        guide = host.active_guidance()
        assert "hwnd=123" in guide and "mouse_click" in guide and "Prefer ui_action" not in guide
        monkeypatch.setattr(ai_tool_host.computer, "front_app", lambda: 456)
        assert "target changed" in host._computer("type_text", {"text": "test"})
        host.reset_answer(threading.Event())
        assert "Prefer ui_action" in host.active_guidance()
        monkeypatch.setattr(host, "_plan_mode", lambda: True)
        host.prefer_pointer_edit()
        assert "Interview edit preference" not in host.active_guidance()
    finally:
        window.deleteLater()


def test_interview_pointer_actions_on_temporary_editor(qapp, monkeypatch):
    from PyQt6.QtCore import QPoint, Qt, pyqtSignal
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QLineEdit, QWidget
    from src.ui.ai_tool_host import AiToolHost, computer

    class Editor(QLineEdit):
        clicked = pyqtSignal(int, int)
        typed = pyqtSignal(str)

    editor = Editor("name")
    editor.clicked.connect(lambda x, y: QTest.mouseClick(editor, Qt.MouseButton.LeftButton, pos=QPoint(x, y)))
    editor.typed.connect(lambda text: QTest.keyClicks(editor, text))
    editor.resize(240, 40)
    editor.show()
    editor.setCursorPosition(0)
    window = QWidget()
    window._ai_chat = None
    host = AiToolHost(window)
    current = [123]
    monkeypatch.setattr(computer, "front_app", lambda: current[0])
    monkeypatch.setattr(computer, "focus_front_app", lambda: current[0])
    monkeypatch.setattr(computer, "foreground_window", lambda: current[0])
    monkeypatch.setattr(computer, "front_state", lambda: ("editor", False))
    monkeypatch.setattr(computer, "click", lambda x, y, *_: editor.clicked.emit(x, y))

    def type_into_editor(text, *, stop, guard):
        for i, char in enumerate(text):
            if not guard(i):
                return i
            editor.typed.emit(char)
        return len(text)

    monkeypatch.setattr(computer, "type_text", type_into_editor)
    host.prefer_pointer_edit()

    def perform(name, args):
        results = []
        host._act(results.append, name, args)
        for _ in range(100):
            QTest.qWait(15)
            if results:
                return results[0]
        pytest.fail("Action did not finish")

    try:
        assert perform("mouse_click", {"x": 180, "y": 20}).startswith("clicked")
        assert perform("type_text", {"text": "Suffix"}).startswith("typed")
        assert editor.text() == "nameSuffix"
        current[0] = 456
        assert "lost focus" in perform("type_text", {"text": "oops"})
        assert editor.text() == "nameSuffix"
    finally:
        editor.close()
        editor.deleteLater()
        window.deleteLater()


def test_switch_skips_intermediate_focus_and_typing_stops_on_drift(qapp, monkeypatch):
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget
    from src.ui.ai_tool_host import AiToolHost, computer

    window = QWidget()
    window._ai_chat = None
    host = AiToolHost(window)
    active, handoffs, sent = [101], [], []
    monkeypatch.setattr(computer, "front_app", lambda: active[0])
    monkeypatch.setattr(computer, "foreground_window", lambda: active[0])
    monkeypatch.setattr(computer, "focus_front_app", lambda: handoffs.append(active[0]) or active[0])
    monkeypatch.setattr(computer, "front_state", lambda: ("Test", False))

    def switch(**kwargs):
        active[0] = kwargs["hwnd"]
        return "focused"

    def send(*events):
        sent.append(events)
        active[0] = 303

    monkeypatch.setattr(computer, "focus_window", switch)
    monkeypatch.setattr(computer, "_send", send)

    def perform(name, args):
        results = []
        host._act(results.append, name, args)
        for _ in range(100):
            QTest.qWait(15)
            if results:
                return results[0]
        pytest.fail("Action did not finish")

    try:
        assert perform("focus_window", {"hwnd": 202}).startswith("focused")
        assert not handoffs and active[0] == 202
        assert "interrupted after 1" in perform("type_text", {"text": "abc"})
        assert len(sent) == 1
        monkeypatch.setattr(computer, "focus_front_app", lambda: 202)
        assert "focus changed" in perform("press_key", {"keys": "enter"})
        assert len(sent) == 1
    finally:
        window.deleteLater()

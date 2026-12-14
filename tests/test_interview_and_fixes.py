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

    def fake_request(_u, _k, _path, body, _timeout):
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

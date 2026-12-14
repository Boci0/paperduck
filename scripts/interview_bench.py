"""Sixteen synthetic questions. Default offline UI replay. --live uses paid Gemini calls."""
from __future__ import annotations

import argparse
import json
import os
import statistics
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import interview_smoke as smoke
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist, voice_capture as audio, voice_stt
from src.ui import ai_chat

QUESTIONS = (
    "Tell me about yourself.",
    "What is a linked list?",
    "How would you reverse a linked list?",
    "What is the time complexity?",
    "Explain the difference between a queue and a stack.",
    "Why would you choose a hash table?",
    "What happens if two keys collide?",
    "How would you design a rate limiter?",
    "How would you test it?",
    "Describe a time you found a difficult bug.",
    "What is a race condition?",
    "How could you prevent it?",
    "What is a database transaction?",
    "How would you handle a network timeout?",
    "What would you improve in your last project?",
    "What questions do you have for us?",
)


def replay(folder, waves):
    # Supply known captions only after VAD completes and the waveform matches its source.
    app = QApplication.instance() or QApplication([])
    first, finished = [], []
    calls = []

    def provider(url, key, path, body, timeout, progress):
        n = len(calls) + 1
        calls.append(body)
        assert QUESTIONS[n-1] in body["input"][-1]["content"][0]["text"]
        assert body["model"] == "gemini-4-hydrogen"
        assert "tools" not in body and body["generation_config"]["max_output_tokens"] == 1280

        def events():
            def line(kind, **fields):
                return ("data: " + json.dumps(dict(event_type=kind, index=0, **fields)) + "\n").encode()
            yield line("step.start", step={"type": "model_output", "content": []})
            yield line("step.delta", delta={"type": "text", "text": f"Reply {n}."})
            time.sleep(.15)  # simulate a gap before completion so the preview must render
            yield line("step.delta", delta={"type": "text", "text": " Complete."})
            yield line("step.stop")
            yield line("interaction.completed", interaction={"status": "completed", "model": body["model"]})
        return ai_assist._read_gemini_stream(events(), progress)

    with (patch.dict(os.environ, LOCALAPPDATA=str(folder)),
          patch.object(ai_assist, "_request_once", provider),
          patch.object(ai_assist, "load_key", return_value="fixture"),
          patch.object(ai_chat, "load_key", return_value="fixture"),
          patch.object(voice_stt, "load_key", return_value="fixture"),
          patch.object(ai_chat.AiChat, "_fetch_models", return_value=None)):
        plugin = ai_assist.AiAssistPlugin()
        plugin.set_provider("gemini")
        plugin.model = "gemini-4-hydrogen"
        chat = ai_chat.AiChat(plugin)
        chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        chat.set_interview_mode(True)
        chat.show()
        bar = chat._voice_bar
        bar._listening = True
        try:
            for n, (question, wav) in enumerate(zip(QUESTIONS, waves, strict=True), 1):
                raw = smoke.pcm(wav)
                vad = audio.UtteranceChunker("Other", vad_threshold=audio.DEFAULT_SPEAKER_VAD,
                                             silence_end_s=audio.SPEAKER_SILENCE_S)
                clips = [clip for i in range(0, len(raw), 640) if (clip := vad.feed(raw[i:i+640]))]
                if tail := vad.flush_silence(1):
                    clips.append(tail)
                assert len(clips) == 1, (n, "unexpected clip count", len(clips))
                match = smoke.similarity(smoke.envelope(smoke.pcm(clips[0][1])), smoke.envelope(raw))
                assert match > .5, (n, match)
                assert not bar.add_transcript("You", "Can I clarify that?", now=n*10-1)
                start = time.monotonic()
                assert bar.add_transcript("Other", question, now=n*10), question
                while chat._job is not None and time.monotonic() - start < 5:
                    QTest.qWait(5)
                    if len(first) < n and chat._stream_label and chat._stream_label.toPlainText() == f"Reply {n}.":
                        first.append(time.monotonic() - start)
                finished.append(time.monotonic() - start)
                assert len(first) == n and len(calls) == n and chat._job is None, (n, first, calls[-1]["model"])
                assert chat._history[-1]["content"] == f"Reply {n}. Complete."
                print(f"{n:02}: first UI text {first[-1]*1000:.0f} ms, complete {finished[-1]*1000:.0f} ms")
            assert chat.interview_usage.streamed == chat.interview_usage.completed == len(QUESTIONS)
            print(f"PASS {len(calls)} offline replies. Median preview {statistics.median(first)*1000:.0f} ms, "
                  f"max {max(first)*1000:.0f} ms. Simulated provider, not API latency.")
        finally:
            chat.close()
            app.processEvents()


def run_live(folder, url, key):
    """Exercise the actual voice routing and rendering with only generated audio and an empty profile."""
    app = QApplication.instance() or QApplication([])
    fallbacks = 0
    replies = []
    previews = []

    def observe(base, token, model, messages, **kwargs):
        assert base == url and model == "gemini-4-hydrogen"
        assert kwargs["host"] is None and not kwargs["web"] and not kwargs["google_search"]
        reply = ai_assist.ask(base, token, model, messages, **kwargs)
        replies.append(reply)
        return reply

    with (patch.dict(os.environ, LOCALAPPDATA=str(folder)),
          patch.object(ai_chat, "ask", observe),
          patch.object(ai_chat.AiChat, "_fetch_models", return_value=None)):
        plugin = ai_assist.AiAssistPlugin()
        plugin.set_provider("gemini")
        plugin.model = "gemini-4-hydrogen"
        assert not plugin.helper_model
        chat = ai_chat.AiChat(plugin)
        chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        chat.set_interview_mode(True)
        chat.show()
        try:
            for n, wav in enumerate(smoke.synthesize(folder, QUESTIONS), 1):
                kind, text = smoke.live_caption(url, key, smoke.pcm(wav))
                fallbacks += kind != "live"
                start = time.perf_counter()
                if not chat._voice_bar.add_transcript("Other", text, now=n * 10):
                    raise SystemExit(f"Question {n} failed to trigger.")
                preview = None
                while chat._job is not None and time.perf_counter() - start < 75:
                    QTest.qWait(5)
                    if preview is None and chat._stream_label and chat._stream_label.toPlainText().strip():
                        preview = time.perf_counter() - start
                if chat._job is not None or len(replies) != n:
                    raise SystemExit(f"Question {n} did not complete.")
                reply = replies[-1]
                assert reply.model.removeprefix("models/") == plugin.model and not reply.cut_off
                assert reply.text.strip() and chat._history[-1]["content"] == reply.text
                elapsed = time.perf_counter() - start
                previews.append(preview if preview is not None else elapsed)
                print(f"{n:02}: first UI text {previews[-1]:.2f}s, "
                      f"complete {elapsed:.2f}s. {reply.text}")
            if chat.interview_usage.streamed != len(QUESTIONS):
                raise SystemExit("Expected a streamed reply for every question.")
            print(f"Median UI preview {statistics.median(previews):.2f}s, slowest {max(previews):.2f}s")
        finally:
            print(chat.interview_usage.summary(), f"Batch fallbacks: {fallbacks}. Transcription costs excluded.", sep="\n")
            chat.stop()
            chat.close()
            app.processEvents()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="16 paid synthetic transcription and Hydrogen requests")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="paperduck-bench-") as tmp:
        folder = Path(tmp)
        if args.live:
            smoke.check_connection()
            url = ai_assist.PRESETS["gemini"][1]
            key = ai_assist.load_key(url)
            if not key:
                raise SystemExit("No Gemini key saved.")
            run_live(folder, url, key)
        else:
            replay(folder, smoke.synthesize(folder, QUESTIONS))

"""Windows mock interview. Plays synthetic speech on the default output.

Real Paperduck app, Qt controls, WASAPI loopback, VAD, streaming workers and chat.
The mic is replaced by a synthetic PCM stream. Provider calls are local fixtures.
Default mode needs no credentials. --live sends synthetic speech only and uses paid Gemini requests.
"""
from __future__ import annotations

import argparse
import base64
import io
import os
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import wave
import winsound
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.main import PaperduckApp
from src.storage.storage_manager import StorageManager
from src.tools.interview import InterviewProfile, InterviewUsage, voice_budget
from src.tools import ai_assist, voice_capture as audio, voice_live_stt as live, voice_stt
from src.ui import ai_chat

LINES = [
    "How would you design a rate limiter?",
    "Without a database.",
    "Can you clarify the expected traffic?",
    "What is the time complexity of a hash table lookup?",
]
ANSWERS = [
    "Use a token bucket per client. Refill tokens over time and reject requests when empty.",
    "Keep token counts and timestamps in memory. Route each client to the same worker.",
    "Average lookup takes O(1). A chain of collisions can take O(n).",
]


def synthesize(folder, lines=LINES):
    script = """
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Speech
    $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $s.Rate = 1
    $i = 0
    foreach ($line in (Get-Content -LiteralPath lines.txt)) {
        $s.SetOutputToWaveFile((Join-Path $pwd "$i.wav"))
        $s.Speak($line)
        $s.SetOutputToNull()
        $i++
    }
    $s.Dispose()
    """
    (folder / "lines.txt").write_text("\n".join(lines), encoding="ascii")
    shell = shutil.which("pwsh.exe") or "powershell.exe"
    subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                   cwd=folder, check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    return [(folder / f"{i}.wav").read_bytes() for i in range(len(lines))]


def pcm(wav):
    with wave.open(io.BytesIO(wav)) as f:
        return audio.convert_to_16k_mono(f.readframes(f.getnframes()), f.getnchannels(),
                                         f.getframerate(), f.getsampwidth() * 8, False)


def envelope(samples):
    return [audio.pcm_rms(samples[i:i+640]) for i in range(0, len(samples), 640)]


def similarity(x, y):
    # Match the 20 ms energy envelope despite different leading/trailing silence.
    scale = (sum(a*a for a in x) * sum(b*b for b in y)) ** 0.5
    if not scale:
        return 0.
    return max(sum(a*b for a, b in zip(x[max(i, 0):], y[max(-i, 0):])) / scale
               for i in range(-60, 61))


def run(folder, *, mixed=False):
    lines = [
        "Macam mana nak design a rate limiter?",
        "Tanpa database.",
        "Boleh explain expected traffic?",
        "Boleh you explain time complexity of a hash table lookup?",
    ] if mixed else LINES
    waves = synthesize(folder, lines)
    templates = [envelope(pcm(w)) for w in waves]
    app = QApplication.instance() or QApplication([])
    mic = threading.Event()
    release = threading.Event()
    requests, captions, errors = [], [], []
    real_stream = audio._run_wasapi_stream

    def stream(**kw):
        if kw["loopback"]:
            return real_stream(**kw)
        # Never open the physical microphone.
        stop = kw["stop"]
        while not mic.wait(.05):
            if stop.is_set():
                return
        vad = audio.UtteranceChunker("You", vad_threshold=audio.DEFAULT_MIC_VAD,
                                    silence_end_s=audio.MIC_SILENCE_S)
        data = pcm(waves[2]) + bytes(32000)
        for i in range(0, len(data), 640):
            if stop.wait(.02):
                return
            clip = vad.feed(data[i:i+640], on_live_pcm=lambda frame: kw["on_pcm"]("You", frame))
            if clip:
                kw["on_utterance"](*clip)
                kw["on_turn_end"]("You")

    def identify(data):
        observed = envelope(data)
        scores = [similarity(observed, t) for t in templates]
        index = scores.index(max(scores))
        print(f"PCM {len(data)/32000:.2f}s, match {index+1}, similarity {max(scores):.2f}", flush=True)
        if max(scores) < .50:
            errors.append("Unrecognized audio")
        return index

    class FixtureSocket:
        def __init__(self, *args, **kwargs):
            self.messages = queue.Queue()
            self.data = bytearray()

        def send_json(self, payload):
            if "setup" in payload:
                self.messages.put({"setupComplete": {}})
                return
            event = payload["realtimeInput"]
            if "audio" in event:
                self.data.extend(base64.b64decode(event["audio"]["data"]))
            elif event.get("audioStreamEnd"):
                index = identify(self.data)
                self.data.clear()
                if index == 3:
                    self.messages.put({"error": {"code": 503}})
                else:
                    self.messages.put({"serverContent": {"inputTranscription": {"text": lines[index]}}})

        def recv_json(self):
            try:
                return self.messages.get(timeout=.1)
            except queue.Empty:
                return None

        def close(self):
            pass

    def batch(url, key, data, model, *, cancel):
        return lines[identify(pcm(data))]

    def answer(url, key, model, messages, **kwargs):
        assert model == "gemini-4-hydrogen"
        n = len(requests)
        requests.append(messages[-1]["content"])
        if n == 0:
            release.wait(15)
        return ai_assist.AiReply(text=ANSWERS[n], model=model)

    def wait(condition, label, seconds=6):
        until = time.monotonic() + seconds
        while not condition():
            QTest.qWait(20)
            if errors or time.monotonic() > until:
                raise AssertionError((label, errors, bar._status.text(), captions, len(requests)))
        print("PASS", label, flush=True)

    def click(widget):
        assert widget.isVisible() and widget.isEnabled()
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)

    def speak(i):
        print("Other:", lines[i], flush=True)
        player = threading.Thread(target=winsound.PlaySound,
                                  args=(waves[i], winsound.SND_MEMORY | winsound.SND_NODEFAULT))
        player.start()
        wait(lambda: not player.is_alive(), "playback finished", 12)

    with (patch.dict(os.environ, LOCALAPPDATA=str(folder)),
          patch.object(audio, "_run_wasapi_stream", stream),
          patch.object(live, "_TlsWebSocket", FixtureSocket),
          patch.object(voice_stt, "_transcribe_gemini", batch),
          patch.object(voice_stt, "load_key", return_value="fixture"),
          patch.object(ai_assist, "load_key", return_value="fixture"),
          patch.object(ai_chat, "load_key", return_value="fixture"),
          patch.object(ai_chat.AiChat, "_fetch_models", return_value=None),
          patch.object(ai_chat, "ask", answer)):
        controller = PaperduckApp(app=app, storage=StorageManager(folder / "state.json"), enable_tray=False)
        try:
            window = controller.window
            plugin = controller.state_machine.registry.get_plugin("ai")
            plugin.set_provider("gemini")
            plugin.model = "gemini-4-hydrogen"
            window.show()
            window.trigger_tool_action("pet:toggle_capture_hide")
            chat = window.ensure_ai_chat()
            bar = chat._voice_bar
            QTest.qWait(250)
            assert chat.isVisible() and bar.isVisible() and chat._ready()
            bar.ask_requested.connect(lambda label, prompt: captions.append(label))
            click(bar._listen_btn)
            wait(lambda: bar.listening and bar._capture.running, "Listen started")
            QTest.qWait(500)
            speak(0)
            wait(lambda: len(requests) == 1, "first question triggered an answer")
            speak(1)
            wait(lambda: bar._pending_auto is not None, "follow-up queued while busy")
            release.set()
            wait(lambda: len(requests) == 2 and chat._job is None, "linked answer finished")
            assert lines[0] in requests[0] and lines[0] in requests[1]
            assert "Update the answer" in requests[1] and lines[1] in requests[1]
            mic.set()
            wait(lambda: any(e.speaker == "You" for e in bar.entries), "candidate speech captured", 10)
            assert len(requests) == 2 and bar._pending_auto is None
            speak(3)
            wait(lambda: len(requests) == 3 and chat._job is None, "fallback answer finished")
            assert bar._clip_fallback and lines[2] in requests[2] and lines[3] in requests[2]
            assert [t["content"] for t in chat._history if t["role"] == "assistant"] == ANSWERS
            def rendered():
                visible = [w.toPlainText().strip() for w in chat.findChildren(ai_chat.ChatText)
                           if w.isVisible() and w.width() > 0 and w.height() > 0]
                return all(visible.count(text) == 1 for text in ANSWERS)

            wait(rendered, "all three replies rendered exactly once")
            assert not errors
            click(bar._listen_btn)
            QTest.qWait(350)
            assert not bar.listening and bar._capture is None and len(captions) == 3
            click(chat._new_btn)
            assert not bar.entries and not chat._history
            print("PASS three replies, no self-answer, stop and fresh chat", flush=True)
        finally:
            release.set()
            controller.shutdown()
            app.processEvents()


def check_connection():
    """Check the same endpoint as live transcription before loading a key."""
    host = "generativelanguage.googleapis.com"
    print(f"Connecting to {host} on port 443...")
    try:
        with socket.create_connection((host, 443), timeout=8) as sock:
            print("DNS and TCP passed. Checking TLS...")
            with ssl.create_default_context().wrap_socket(sock, server_hostname=host):
                print("TLS passed.")
    except socket.gaierror:
        raise SystemExit("DNS failed. Windows cannot resolve the Gemini host in this session. "
                         "No API request sent.") from None
    except ssl.SSLError:
        raise SystemExit("TLS verification failed. Check the system clock and network certificate settings.") from None
    except OSError:
        raise SystemExit("Connection failed. Check whether this network permits HTTPS to Gemini.") from None


def run_live(folder):
    """Real service probe with no system capture, chat history, tools or microphone."""
    check_connection()
    print("Checking Paperduck configuration...")
    url = ai_assist.PRESETS["gemini"][1]
    key = ai_assist.load_key(url)
    if not key:
        raise SystemExit("No Gemini key configured in Paperduck.")
    print("Generating synthetic speech...")
    try:
        data = pcm(synthesize(folder)[0])
    except (OSError, subprocess.SubprocessError, wave.Error):
        raise SystemExit("Speech synthesis failed. Check Windows speech voices and PowerShell.") from None
    usage = InterviewUsage()
    kind, text = live_turn(url, key, data, usage)
    print(usage.summary())
    if "rate limiter" not in text.lower().replace("-", " "):
        raise SystemExit("Expected rate limiter question missing.")
    if kind != "live":
        raise SystemExit("Transcription used batch fallback.")


def live_caption(url, key, data):
    print(f"Testing {live.LIVE_TRANSCRIBE_MODEL}...")
    results = queue.Queue()
    stream = live.GeminiLiveTranscriber(
        key, on_interim=lambda *_: None, on_final=lambda _, text: results.put(("live", text)),
        on_error=lambda _: results.put(("error", "")),
    )
    try:
        for start in range(0, len(data), 3200):
            stream.feed_pcm("Other", data[start:start + 3200])
            time.sleep(.1)
        start = time.monotonic()
        stream.end_turn("Other")
        try:
            kind, text = results.get(timeout=12)
            elapsed = time.monotonic() - start
        except queue.Empty:
            kind, text = "timeout", ""
    finally:
        stream.close()
    if kind != "live":
        print("Live failed. Testing batch fallback.")
        text = voice_stt._transcribe_gemini(url, key, audio.encode_wav(data, audio.TARGET_RATE))
        elapsed = time.monotonic() - start
    print(f"Transcription after speech: {elapsed:.2f}s. Transcript: {text}")
    if not text.strip():
        raise SystemExit("Empty transcript.")
    return kind, text


def live_turn(url, key, data, usage):
    kind, text = live_caption(url, key, data)
    first = None
    shown = ""

    def progress(_status):
        pass

    def show(full):
        nonlocal first, shown
        if first is None and full.strip():
            first = time.monotonic() - start
            print(f"First text after {first:.2f}s")
        print(full.removeprefix(shown), end="", flush=True)
        shown = full

    progress.on_text = show
    transcript = [voice_stt.TranscriptEntry("Other", text, time.monotonic())]
    prompt = voice_stt.format_interview_prompt(transcript)
    start = time.monotonic()
    print("Testing Gemini 4 Hydrogen...")
    reply = ai_assist.ask(url, key, "gemini-4-hydrogen",
                          [{"role": "system", "content": InterviewProfile().answer_prompt()},
                           {"role": "user", "content": prompt}],
                          web=False, host=None, google_search=False, thinking="low",
                          progress=progress, voice_budget=voice_budget("Adaptive"))
    usage.add(reply, time.monotonic() - start, first_text=first)
    print(reply.text.removeprefix(shown))
    if not reply.text.strip() or reply.cut_off:
        raise SystemExit("Missing or incomplete reply.")
    return kind, text


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Use paid Gemini calls with synthetic speech only")
    mode.add_argument("--mixed", action="store_true", help="Play English/Malay phrases with offline caption fixtures")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="paperduck-interview-") as tmp:
        if options.live:
            try:
                run_live(Path(tmp))
            except ValueError as exc:
                reason = str(exc)
                known = {"bad key", "forbidden", "bad model or url", "bad request", "no balance", "rate limited",
                         "timeout", "network", "bad reply"}
                raise SystemExit("Gemini request failed: " + (reason if reason in known else "provider error")) from None
        else:
            run(Path(tmp), mixed=options.mixed)

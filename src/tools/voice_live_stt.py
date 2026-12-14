"""Stdlib-only WebSocket client for Gemini Live Transcription (`gemini-transcribe-live-1`).

Streams 16 kHz mono Int16 PCM directly while speech is active (zero bytes during silence)
and receives real-time interim captions + sub-second finalized transcripts.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import socket
import ssl
import struct
import threading
from collections.abc import Callable
from typing import Any

from src.tools.voice_stt import clean_transcript

LIVE_TRANSCRIBE_MODEL = "gemini-transcribe-live-1"
_GEMINI_WS_HOST = "generativelanguage.googleapis.com"
_GEMINI_WS_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
_CONNECT_TIMEOUT_S = 8.0


class _TlsWebSocket:
    """Minimal RFC 6455 TLS WebSocket client using Python stdlib only."""

    def __init__(self, host: str, path: str, headers: dict[str, str], timeout: float = _CONNECT_TIMEOUT_S) -> None:
        self._lock = threading.Lock()
        self._closed = False
        raw = socket.create_connection((host, 443), timeout=timeout)
        ctx = ssl.create_default_context()
        self._sock = ctx.wrap_socket(raw, server_hostname=host)
        self._sock.settimeout(timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            *(f"{k}: {v}" for k, v in headers.items()),
            "",
            "",
        ]
        self._sock.sendall("\r\n".join(lines).encode("ascii"))
        hdr = bytearray()
        while b"\r\n\r\n" not in hdr:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed early")
            hdr.extend(chunk)
            if len(hdr) > 16384:
                raise ConnectionError("WebSocket handshake header too large")
        status_line = bytes(hdr).split(b"\r\n", 1)[0].decode("ascii", "replace")
        if "101" not in status_line:
            self.close()
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line}")
        # Preserve any bytes received immediately after the HTTP header
        sep = hdr.index(b"\r\n\r\n") + 4
        self._buf = bytearray(hdr[sep:])
        self._sock.settimeout(2.0)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", n))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", n))
        head.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        with self._lock:
            if self._closed:
                raise ConnectionError("WebSocket closed")
            self._sock.sendall(bytes(head) + masked)

    def send_json(self, obj: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(obj, separators=(",", ":")).encode("utf-8"))

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket EOF")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_json(self) -> dict[str, Any] | None:
        """Read one JSON message (returns None on socket timeout so callers can poll stop events)."""
        while not self._closed:
            try:
                b1, b2 = self._recv_exact(2)
            except TimeoutError:
                return None
            op = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(ln)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if op == 0x9:  # ping -> pong
                try:
                    self._send_frame(0xA, payload)
                except OSError:
                    pass
                continue
            if op == 0xA:  # pong
                continue
            if op == 0x8:  # close
                raise EOFError("WebSocket closed by server")
            if op in (0x1, 0x2):
                return json.loads(payload.decode("utf-8", "replace"))
        raise EOFError("WebSocket closed")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.sendall(b"\x88\x80\x00\x00\x00\x00")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass


class _LiveSpeakerSession:
    """One persistent Live Transcribe WebSocket stream for a single speaker ('Other' or 'You')."""

    def __init__(
        self,
        speaker: str,
        api_key: str,
        on_interim: Callable[[str, str], None],
        on_final: Callable[[str, str], None],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._speaker = speaker
        self._api_key = api_key
        self._on_interim = on_interim
        self._on_final = on_final
        self._on_error = on_error
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._ws: _TlsWebSocket | None = None
        self._reader: threading.Thread | None = None
        self._pcm_buf = bytearray()
        self._first_packet = True
        self._last_interim = ""
        self._out_q: queue.Queue[bytes | str | None] = queue.Queue(maxsize=80)
        self._sender = threading.Thread(
            target=self._send_loop, name=f"paperduck-live-tx-{speaker.lower()}", daemon=True
        )
        self._sender.start()

    def _ensure_connected(self) -> _TlsWebSocket:
        with self._lock:
            if self._ws is not None:
                return self._ws
        ws = _TlsWebSocket(
            _GEMINI_WS_HOST,
            _GEMINI_WS_PATH,
            headers={"x-goog-api-key": self._api_key},
        )
        try:
            ws.send_json({
                "setup": {
                    "model": f"models/{LIVE_TRANSCRIBE_MODEL}",
                    "generationConfig": {"responseModalities": ["TEXT"]},
                    "inputAudioTranscription": {"languageCodes": []},
                }
            })
            for _ in range(5):
                if self._stop.is_set():
                    raise ConnectionError("stopped")
                ack = ws.recv_json()
                if ack is None:
                    continue
                if "error" in ack:
                    raise ConnectionError("Live transcription rejected. Check model access and quota.")
                if "setupComplete" in ack:
                    break
            else:
                raise TimeoutError("Live transcription setup timed out.")
        except Exception:
            ws.close()
            raise
        with self._lock:
            if self._stop.is_set():
                ws.close()
                raise ConnectionError("stopped")
            self._ws = ws
            self._reader = threading.Thread(
                target=self._read_loop, args=(ws,), name=f"paperduck-live-stt-{self._speaker.lower()}", daemon=True
            )
            self._reader.start()
        return ws

    def _read_loop(self, ws: _TlsWebSocket) -> None:
        try:
            while not self._stop.is_set():
                msg = ws.recv_json()
                if msg is None:
                    continue
                with self._lock:
                    if self._ws is not ws:
                        return
                if "error" in msg:
                    if self._on_error and not self._stop.is_set():
                        self._stop.set()
                        self._on_error("Live transcription interrupted. Check model access and quota.")
                    break
                sc = msg.get("serverContent")
                if not isinstance(sc, dict):
                    continue
                interim = sc.get("interimInputTranscription")
                if isinstance(interim, dict):
                    txt = clean_transcript(str(interim.get("text") or ""))
                    if txt and txt != self._last_interim:
                        self._last_interim = txt
                        self._on_interim(self._speaker, txt)
                final = sc.get("inputTranscription")
                if isinstance(final, dict):
                    txt = clean_transcript(str(final.get("text") or ""))
                    self._last_interim = ""
                    if txt:
                        self._on_final(self._speaker, txt)
        except (EOFError, OSError, json.JSONDecodeError):
            with self._lock:
                current = self._ws is ws
            if current and not self._stop.is_set():
                self._stop.set()
                if self._on_error:
                    self._on_error("Live transcription disconnected.")
        finally:
            ws.close()
            with self._lock:
                if self._ws is ws:
                    self._ws = None

    def _enqueue(self, item: bytes | str | None) -> None:
        if self._out_q.full() and not self._stop.is_set() and self._on_error:
            self._on_error("Live audio queue full.")
            return
        while self._out_q.full():
            try:
                self._out_q.get_nowait()
            except queue.Empty:
                break
        try:
            self._out_q.put_nowait(item)
        except queue.Full:
            pass

    def send_pcm(self, pcm_16k: bytes) -> None:
        if self._stop.is_set() or not pcm_16k:
            return
        self._pcm_buf.extend(pcm_16k)
        # Start the WebSocket handshake as soon as speech arrives, even with a short pre-roll.
        if not self._first_packet and len(self._pcm_buf) < 3200:
            return
        self._first_packet = False
        chunk = bytes(self._pcm_buf)
        self._pcm_buf.clear()
        self._enqueue(chunk)

    def _send_loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._out_q.get(timeout=0.3)
            except queue.Empty:
                continue
            if item is None or self._stop.is_set():
                break
            if item == "END":
                with self._lock:
                    ws = self._ws
                if ws is not None:
                    try:
                        ws.send_json({"realtimeInput": {"audioStreamEnd": True}})
                    except Exception:
                        self._drop_ws()
                        if not self._stop.is_set() and self._on_error:
                            self._on_error("Live audio stream ended unexpectedly.")
            elif isinstance(item, bytes):
                self._send_audio_chunk(item)

    def _send_audio_chunk(self, chunk: bytes) -> None:
        payload = {
            "realtimeInput": {
                "audio": {
                    "data": base64.b64encode(chunk).decode("ascii"),
                    "mimeType": "audio/pcm;rate=16000",
                }
            }
        }
        if self._stop.is_set():
            return
        try:
            ws = self._ensure_connected()
            if not self._stop.is_set():
                ws.send_json(payload)
        except Exception:
            # A new socket would only receive the tail of this utterance. Let
            # VoiceBar replay the whole WAV and retry Live between turns.
            self._drop_ws()
            if not self._stop.is_set():
                self._stop.set()
                if self._on_error:
                    self._on_error("Live audio send failed.")

    def end_turn(self) -> None:
        if self._stop.is_set():
            return
        if self._pcm_buf:
            chunk = bytes(self._pcm_buf)
            self._pcm_buf.clear()
            self._enqueue(chunk)
        self._enqueue("END")

    def _drop_ws(self) -> None:
        with self._lock:
            ws, self._ws = self._ws, None
        if ws is not None:
            ws.close()

    def close(self) -> None:
        self._stop.set()
        self._enqueue(None)
        self._drop_ws()
        for t in (self._sender, self._reader):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=1.0)
        self._reader = None


class GeminiLiveTranscriber:
    """Routes per-speaker PCM streams ('Other' / 'You') to dedicated Gemini Live Transcribe WebSockets."""

    def __init__(
        self,
        api_key: str,
        *,
        on_interim: Callable[[str, str], None],
        on_final: Callable[[str, str], None],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._on_interim = on_interim
        self._on_final = on_final
        self._on_error = on_error
        self._lock = threading.Lock()
        self._sessions: dict[str, _LiveSpeakerSession] = {}
        self._closed = False

    def _session_for(self, speaker: str) -> _LiveSpeakerSession | None:
        with self._lock:
            if self._closed:
                return None
            sess = self._sessions.get(speaker)
            if sess is None:
                sess = _LiveSpeakerSession(
                    speaker,
                    self._api_key,
                    self._on_interim,
                    self._on_final,
                    self._on_error,
                )
                self._sessions[speaker] = sess
            return sess

    def feed_pcm(self, speaker: str, pcm_16k: bytes) -> None:
        sess = self._session_for(speaker)
        if sess is not None:
            sess.send_pcm(pcm_16k)

    def end_turn(self, speaker: str) -> None:
        with self._lock:
            sess = self._sessions.get(speaker)
        if sess is not None:
            sess.end_turn()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            sess.close()

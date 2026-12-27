"""Pure-Python Windows WASAPI audio capture (speaker loopback + microphone) with VAD and echo gating.

Captures system/meeting playback audio via WASAPI loopback (`eRender` + `AUDCLNT_STREAMFLAGS_LOOPBACK`)
and/or the local microphone (`eCapture`), converts to 16 kHz mono 16-bit PCM WAV clips, and emits
complete speech utterances via callback. Zero third-party dependencies.
"""

from __future__ import annotations

import array
import ctypes
import io
import logging
import math
import queue
import struct
import sys
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

logger = logging.getLogger(__name__)

TARGET_RATE = 16_000
CHANNELS_OUT = 1
SAMPLE_WIDTH = 2  # 16-bit signed PCM

# VAD tuning (RMS in normalized 0..1 amplitude) with adaptive noise floor
DEFAULT_SPEAKER_VAD = 0.014  # loopback speaker audio: ignores faint hum / quiet background music
DEFAULT_MIC_VAD = 0.032      # laptop microphone: ignores fan, AC, and ambient room noise
SPEAKER_NOISE_MULT = 2.5
MIC_NOISE_MULT = 3.0
PRE_ROLL_S = 0.25
MIN_SPEECH_S = 0.45
SPEAKER_SILENCE_S = 0.65     # fast end-of-phrase cut; multi-part turns are linked in voice_stt
MIC_SILENCE_S = 0.75
MAX_UTTERANCE_S = 8.0        # stream long speaker monologues incrementally instead of waiting 16s
ECHO_WINDOW_S = 0.55         # suppress speaker bleed into laptop mic while Other is talking
ECHO_RATIO = 0.75

# WASAPI / COM constants
_COINIT_MULTITHREADED = 0x0
_CLSCTX_ALL = 0x17
_E_RENDER = 0
_E_CAPTURE = 1
_E_CONSOLE = 0
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> _GUID:
        raw = text.strip("{}").replace("-", "")
        d1 = int(raw[0:8], 16)
        d2 = int(raw[8:12], 16)
        d3 = int(raw[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(raw[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)

    def matches(self, other: _GUID) -> bool:
        return (
            self.Data1 == other.Data1
            and self.Data2 == other.Data2
            and self.Data3 == other.Data3
            and bytes(self.Data4) == bytes(other.Data4)
        )


_CLSID_MMDEVICE_ENUMERATOR = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDEVICE_ENUMERATOR = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAUDIO_CLIENT = _GUID.from_str("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
_IID_IAUDIO_CAPTURE_CLIENT = _GUID.from_str("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
_SUBTYPE_PCM = _GUID.from_str("{00000001-0000-0010-8000-00aa00389b71}")
_SUBTYPE_IEEE_FLOAT = _GUID.from_str("{00000003-0000-0010-8000-00aa00389b71}")


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", wintypes.WORD),
        ("dwChannelMask", wintypes.DWORD),
        ("SubFormat", _GUID),
    ]


def _vtable_fn(ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Any:
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _com_release(ptr: ctypes.c_void_p | None) -> None:
    if ptr and ptr.value:
        try:
            _vtable_fn(ptr, 2, ctypes.c_ulong)(ptr)
        except Exception:
            pass


def encode_wav(pcm_i16: bytes, sample_rate: int = TARGET_RATE) -> bytes:
    """Wrap raw mono 16-bit little-endian PCM into a standard WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS_OUT)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_i16)
    return buf.getvalue()


def pcm_rms(pcm_i16: bytes) -> float:
    """Normalized RMS energy in [0.0, 1.0] for mono Int16 PCM bytes."""
    n = len(pcm_i16) // 2
    if n <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_i16[: n * 2])
    acc = 0.0
    for s in samples:
        acc += s * s
    return math.sqrt(acc / n) / 32768.0


def convert_to_16k_mono(
    raw: bytes,
    channels: int,
    sample_rate: int,
    bits_per_sample: int,
    is_float: bool,
) -> bytes:
    """Convert raw interleaved WASAPI audio frames into 16 kHz mono Int16 PCM."""
    if not raw or channels <= 0 or sample_rate <= 0:
        return b""
    bytes_per_sample = bits_per_sample // 8
    frame_bytes = channels * bytes_per_sample
    if frame_bytes <= 0:
        return b""
    n_frames = len(raw) // frame_bytes
    if n_frames <= 0:
        return b""

    # Decode interleaved channels to mono float [-1.0, 1.0]
    mono: list[float]
    if is_float and bits_per_sample == 32:
        floats = array.array("f")
        floats.frombytes(raw[: n_frames * frame_bytes])
        if channels == 1:
            mono = list(floats)
        elif channels == 2:
            mono = [(floats[i] + floats[i + 1]) * 0.5 for i in range(0, len(floats), 2)]
        else:
            inv = 1.0 / channels
            mono = [sum(floats[i : i + channels]) * inv for i in range(0, len(floats), channels)]
    elif not is_float and bits_per_sample == 16:
        ints = array.array("h")
        ints.frombytes(raw[: n_frames * frame_bytes])
        scale = 1.0 / 32768.0
        if channels == 1:
            mono = [s * scale for s in ints]
        elif channels == 2:
            mono = [(ints[i] + ints[i + 1]) * 0.5 * scale for i in range(0, len(ints), 2)]
        else:
            inv = scale / channels
            mono = [sum(ints[i : i + channels]) * inv for i in range(0, len(ints), channels)]
    elif not is_float and bits_per_sample == 32:
        ints32 = array.array("i")
        ints32.frombytes(raw[: n_frames * frame_bytes])
        scale = 1.0 / 2147483648.0
        inv = scale / channels
        mono = [sum(ints32[i : i + channels]) * inv for i in range(0, len(ints32), channels)]
    elif not is_float and bits_per_sample == 24:
        scale = 1.0 / 8388608.0
        inv = scale / channels
        mono = []
        mv = memoryview(raw)
        for f in range(n_frames):
            base = f * frame_bytes
            total = 0
            for c in range(channels):
                off = base + c * 3
                b0, b1, b2 = mv[off], mv[off + 1], mv[off + 2]
                val = b0 | (b1 << 8) | (b2 << 16)
                if val & 0x800000:
                    val -= 0x1000000
                total += val
            mono.append(total * inv)
    else:
        return b""

    # Resample to TARGET_RATE (boxcar averaging for integer ratios like 48k -> 16k, linear otherwise)
    if sample_rate == TARGET_RATE:
        resampled = mono
    elif sample_rate % TARGET_RATE == 0:
        step = sample_rate // TARGET_RATE
        inv_step = 1.0 / step
        usable = (len(mono) // step) * step
        resampled = [sum(mono[i : i + step]) * inv_step for i in range(0, usable, step)]
    else:
        out_len = max(1, int(len(mono) * TARGET_RATE / sample_rate))
        ratio = (len(mono) - 1) / max(1, out_len - 1) if out_len > 1 else 0.0
        resampled = []
        last = len(mono) - 1
        for i in range(out_len):
            pos = i * ratio
            idx = int(pos)
            frac = pos - idx
            s0 = mono[idx]
            s1 = mono[min(last, idx + 1)]
            resampled.append(s0 + (s1 - s0) * frac)

    out = array.array("h", (max(-32768, min(32767, int(s * 32767.0))) for s in resampled))
    return out.tobytes()


class UtteranceChunker:
    """Stateful VAD chunker that turns 16 kHz mono Int16 PCM frames into speech WAV clips."""

    def __init__(
        self,
        speaker: str,
        *,
        vad_threshold: float,
        silence_end_s: float,
        min_speech_s: float = MIN_SPEECH_S,
        max_utterance_s: float = MAX_UTTERANCE_S,
        pre_roll_s: float = PRE_ROLL_S,
        noise_mult: float = 2.5,
    ) -> None:
        self.speaker = speaker
        self.vad_threshold = vad_threshold
        self.silence_end_s = silence_end_s
        self.min_speech_s = min_speech_s
        self.max_utterance_s = max_utterance_s
        self.noise_mult = noise_mult
        self._noise_floor = vad_threshold * 0.3
        self._pre_roll_bytes = int(TARGET_RATE * SAMPLE_WIDTH * pre_roll_s)
        self._pre_roll: deque[bytes] = deque()
        self._pre_roll_len = 0
        self._speech_chunks: list[bytes] = []
        self._speech_bytes = 0
        self._in_speech = False
        self._silence_s = 0.0
        self._silent_bytes = 0
        self._voiced_s = 0.0
        self._peak_rms = 0.0

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    @property
    def effective_threshold(self) -> float:
        return max(self.vad_threshold, self._noise_floor * self.noise_mult)

    def _reset_speech(self) -> None:
        self._speech_chunks.clear()
        self._speech_bytes = 0
        self._in_speech = False
        self._silence_s = 0.0
        self._silent_bytes = 0
        self._voiced_s = 0.0
        self._peak_rms = 0.0

    def _emit_if_valid(self) -> tuple[str, bytes, float] | None:
        if not self._speech_chunks:
            self._reset_speech()
            return None
        pcm = b"".join(self._speech_chunks)
        # Trim excess trailing silence beyond 0.20s so we never bill API audio tokens for dead air
        # Loopback can stop delivering packets completely. Elapsed time without
        # samples ends the turn but must never trim actual speech from the WAV.
        if self._silent_bytes:
            trim_bytes = self._silent_bytes - int(0.20 * TARGET_RATE) * SAMPLE_WIDTH
            if 0 < trim_bytes < len(pcm):
                pcm = pcm[:-trim_bytes]
        dur = len(pcm) / (TARGET_RATE * SAMPLE_WIDTH)
        voiced_s = self._voiced_s
        peak = self._peak_rms
        thresh = self.effective_threshold
        self._reset_speech()
        if voiced_s < self.min_speech_s or dur < self.min_speech_s or peak < thresh * 1.25:
            return None
        return self.speaker, encode_wav(pcm, TARGET_RATE), dur

    def feed(
        self,
        pcm_i16: bytes,
        *,
        suppressed: bool = False,
        on_live_pcm: Callable[[bytes], None] | None = None,
    ) -> tuple[str, bytes, float] | None:
        """Feed one 16 kHz mono Int16 chunk; returns (speaker, wav_bytes, duration_s) on turn completion.

        When `on_live_pcm` is provided, streams voiced PCM chunks (including pre-roll on speech start)
        immediately while speech is active so a Live WebSocket transcriber has sub-second latency.
        """
        if not pcm_i16:
            return None
        dur = len(pcm_i16) / (TARGET_RATE * SAMPLE_WIDTH)
        if suppressed:
            pcm_i16 = bytes(len(pcm_i16))  # keep timing without retaining speaker bleed
        rms = 0.0 if suppressed else pcm_rms(pcm_i16)
        thresh = self.effective_threshold
        voiced = rms >= thresh

        if not self._in_speech:
            if not voiced and not suppressed:
                # Slowly track steady ambient noise (fans, AC, hum) so it stays below effective_threshold
                alpha = 0.08 if rms > self._noise_floor else 0.15
                self._noise_floor = min(0.15, (1.0 - alpha) * self._noise_floor + alpha * rms)
            if voiced:
                self._in_speech = True
                self._speech_chunks = [*self._pre_roll, pcm_i16]
                self._speech_bytes = self._pre_roll_len + len(pcm_i16)
                self._pre_roll.clear()
                self._pre_roll_len = 0
                self._silence_s = 0.0
                self._voiced_s = dur
                self._peak_rms = rms
                if on_live_pcm is not None:
                    on_live_pcm(b"".join(self._speech_chunks))
                return None
            self._pre_roll.append(pcm_i16)
            self._pre_roll_len += len(pcm_i16)
            while self._pre_roll and self._pre_roll_len > self._pre_roll_bytes:
                dropped = self._pre_roll.popleft()
                self._pre_roll_len -= len(dropped)
            return None

        self._speech_chunks.append(pcm_i16)
        self._speech_bytes += len(pcm_i16)
        if on_live_pcm is not None:
            on_live_pcm(pcm_i16)
        if voiced:
            self._silence_s = 0.0
            self._silent_bytes = 0
            self._voiced_s += dur
            if rms > self._peak_rms:
                self._peak_rms = rms
        else:
            self._silence_s += dur
            self._silent_bytes += len(pcm_i16)

        total_s = self._speech_bytes / (TARGET_RATE * SAMPLE_WIDTH)
        if self._silence_s >= self.silence_end_s or total_s >= self.max_utterance_s:
            return self._emit_if_valid()
        return None

    def flush_silence(self, elapsed_s: float) -> tuple[str, bytes, float] | None:
        """Advance silence timer when WASAPI loopback yields no packets (audio paused)."""
        if not self._in_speech or elapsed_s <= 0:
            return None
        self._silence_s += elapsed_s
        if self._silence_s >= self.silence_end_s:
            return self._emit_if_valid()
        return None

    def flush(self) -> tuple[str, bytes, float] | None:
        """Force-emit any pending speech when stopping capture."""
        return self._emit_if_valid()


class _EchoTracker:
    """Tracks recent speaker loopback level so laptop speaker bleed is not misheard as 'You'."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rms = 0.0
        self._at = 0.0

    def note_speaker(self, rms: float) -> None:
        if rms >= DEFAULT_SPEAKER_VAD:
            with self._lock:
                self._rms = rms
                self._at = time.monotonic()

    def is_bleed(self, mic_rms: float) -> bool:
        with self._lock:
            age = time.monotonic() - self._at
            spk = self._rms
        return age <= ECHO_WINDOW_S and mic_rms < max(DEFAULT_MIC_VAD, spk * ECHO_RATIO)


def _decode_wave_format(fmt_ptr: ctypes.c_void_p) -> tuple[int, int, int, bool]:
    wfx = ctypes.cast(fmt_ptr, ctypes.POINTER(_WAVEFORMATEX)).contents
    tag = int(wfx.wFormatTag)
    ch = int(wfx.nChannels)
    rate = int(wfx.nSamplesPerSec)
    bits = int(wfx.wBitsPerSample)
    if tag == _WAVE_FORMAT_IEEE_FLOAT:
        return ch, rate, bits, True
    if tag == _WAVE_FORMAT_PCM:
        return ch, rate, bits, False
    if tag == _WAVE_FORMAT_EXTENSIBLE:
        ext = ctypes.cast(fmt_ptr, ctypes.POINTER(_WAVEFORMATEXTENSIBLE)).contents
        if ext.SubFormat.matches(_SUBTYPE_IEEE_FLOAT):
            return ch, rate, bits, True
        if ext.SubFormat.matches(_SUBTYPE_PCM):
            return ch, rate, bits, False
    raise RuntimeError(f"Unsupported WASAPI format tag {tag:#x} ({bits}-bit)")


def _run_wasapi_stream(
    *,
    loopback: bool,
    speaker: str,
    stop: threading.Event,
    on_utterance: Callable[[str, bytes, float], None],
    on_pcm: Callable[[str, bytes], None] | None,
    on_turn_end: Callable[[str], None] | None,
    on_level: Callable[[str, float], None] | None,
    on_error: Callable[[str], None] | None,
    echo: _EchoTracker | None,
    device_id: str = "",
    cuts: queue.SimpleQueue[Callable[[], None]] | None = None,
) -> None:
    if sys.platform != "win32":
        if on_error is not None:
            on_error("Voice capture requires Windows.")
        return

    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoUninitialize.argtypes = []

    hr_init = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    co_inited = hr_init in (0, 1)  # S_OK or S_FALSE

    enum_ptr = ctypes.c_void_p()
    dev_ptr = ctypes.c_void_p()
    client_ptr = ctypes.c_void_p()
    cap_ptr = ctypes.c_void_p()
    fmt_ptr = ctypes.c_void_p()
    started = False

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_MMDEVICE_ENUMERATOR),
            None,
            _CLSCTX_ALL,
            ctypes.byref(_IID_IMMDEVICE_ENUMERATOR),
            ctypes.byref(enum_ptr),
        )
        if hr < 0 or not enum_ptr.value:
            raise OSError(f"MMDeviceEnumerator failed (0x{hr & 0xFFFFFFFF:08X})")

        if device_id:
            get_device = _vtable_fn(enum_ptr, 5, ctypes.c_long, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p))
            hr = get_device(enum_ptr, device_id, ctypes.byref(dev_ptr))
        else:
            get_default = _vtable_fn(enum_ptr, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
            flow = _E_RENDER if loopback else _E_CAPTURE
            hr = get_default(enum_ptr, flow, _E_CONSOLE, ctypes.byref(dev_ptr))
        if hr < 0 or not dev_ptr.value:
            raise OSError(f"Device unavailable (0x{hr & 0xFFFFFFFF:08X}). Choose another device.")

        activate = _vtable_fn(
            dev_ptr, 3, ctypes.c_long,
            ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )
        hr = activate(dev_ptr, ctypes.byref(_IID_IAUDIO_CLIENT), _CLSCTX_ALL, None, ctypes.byref(client_ptr))
        if hr < 0 or not client_ptr.value:
            raise OSError(f"IAudioClient Activate failed (0x{hr & 0xFFFFFFFF:08X})")

        get_mix = _vtable_fn(client_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        hr = get_mix(client_ptr, ctypes.byref(fmt_ptr))
        if hr < 0 or not fmt_ptr.value:
            raise OSError(f"GetMixFormat failed (0x{hr & 0xFFFFFFFF:08X})")
        ch, rate, bits, is_float = _decode_wave_format(fmt_ptr)

        initialize = _vtable_fn(
            client_ptr, 3, ctypes.c_long,
            ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p,
        )
        flags = _AUDCLNT_STREAMFLAGS_LOOPBACK if loopback else 0
        hr = initialize(client_ptr, _AUDCLNT_SHAREMODE_SHARED, flags, 10_000_000, 0, fmt_ptr, None)
        if hr < 0:
            raise OSError(f"IAudioClient Initialize failed (0x{hr & 0xFFFFFFFF:08X})")

        get_service = _vtable_fn(
            client_ptr, 14, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
        )
        hr = get_service(client_ptr, ctypes.byref(_IID_IAUDIO_CAPTURE_CLIENT), ctypes.byref(cap_ptr))
        if hr < 0 or not cap_ptr.value:
            raise OSError(f"IAudioCaptureClient failed (0x{hr & 0xFFFFFFFF:08X})")

        start_fn = _vtable_fn(client_ptr, 10, ctypes.c_long)
        if stop.is_set():
            return
        hr = start_fn(client_ptr)
        if hr < 0:
            raise OSError(f"IAudioClient Start failed (0x{hr & 0xFFFFFFFF:08X})")
        started = True

        get_next_pkt = _vtable_fn(cap_ptr, 5, ctypes.c_long, ctypes.POINTER(wintypes.UINT))
        get_buffer = _vtable_fn(
            cap_ptr, 3, ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        )
        release_buffer = _vtable_fn(cap_ptr, 4, ctypes.c_long, wintypes.UINT)

        chunker = UtteranceChunker(
            speaker,
            vad_threshold=DEFAULT_SPEAKER_VAD if loopback else DEFAULT_MIC_VAD,
            silence_end_s=SPEAKER_SILENCE_S if loopback else MIC_SILENCE_S,
            noise_mult=SPEAKER_NOISE_MULT if loopback else MIC_NOISE_MULT,
        )
        live_cb = (lambda b: on_pcm(speaker, b)) if on_pcm is not None else None
        bytes_per_frame = ch * (bits // 8)
        last_level_at = 0.0
        last_pkt_at = time.monotonic()

        def deliver(clip: tuple[str, bytes, float]) -> None:
            # Keep one completed clip available until its live caption arrives.
            if not stop.is_set():
                on_utterance(*clip)
                if on_turn_end is not None:
                    on_turn_end(speaker)

        while not stop.is_set():
            # Only this worker touches the detector. Post the clip before acknowledging.
            if cuts is not None and not cuts.empty():
                done = cuts.get_nowait()
                speaking = chunker.in_speech
                clip = chunker.flush()
                if clip:
                    deliver(clip)
                elif speaking and on_turn_end is not None:
                    on_turn_end(speaker)
                done()
            pkt_frames = wintypes.UINT(0)
            hr = get_next_pkt(cap_ptr, ctypes.byref(pkt_frames))
            if hr < 0:
                raise OSError(f"Device disconnected (0x{hr & 0xFFFFFFFF:08X}). Reconnect and retry.")
            if pkt_frames.value == 0:
                now = time.monotonic()
                elapsed = now - last_pkt_at
                last_pkt_at = now
                speaking = chunker.in_speech
                clip = chunker.flush_silence(elapsed)
                if clip is not None:
                    deliver(clip)
                elif speaking and not chunker.in_speech and on_turn_end is not None:
                    on_turn_end(speaker)
                if on_level is not None and now - last_level_at >= 0.12:
                    last_level_at = now
                    on_level(speaker, 0.0)
                stop.wait(0.015)
                continue

            while pkt_frames.value > 0 and not stop.is_set():
                data_ptr = ctypes.c_void_p()
                n_frames = wintypes.UINT(0)
                buf_flags = wintypes.DWORD(0)
                hr = get_buffer(
                    cap_ptr, ctypes.byref(data_ptr), ctypes.byref(n_frames), ctypes.byref(buf_flags), None, None
                )
                if hr < 0:
                    raise OSError(f"Audio read failed (0x{hr & 0xFFFFFFFF:08X}).")
                try:
                    n = int(n_frames.value)
                    if n > 0:
                        if buf_flags.value & _AUDCLNT_BUFFERFLAGS_SILENT or not data_ptr.value:
                            pcm = bytes(int(n * TARGET_RATE / rate) * SAMPLE_WIDTH)
                        else:
                            raw = ctypes.string_at(data_ptr.value, n * bytes_per_frame)
                            pcm = convert_to_16k_mono(raw, ch, rate, bits, is_float)
                    else:
                        pcm = b""
                finally:
                    release_buffer(cap_ptr, n_frames.value)

                last_pkt_at = time.monotonic()
                if pcm:
                    rms = pcm_rms(pcm)
                    if loopback and echo is not None:
                        echo.note_speaker(rms)
                    suppressed = (not loopback) and echo is not None and echo.is_bleed(rms)
                    if on_level is not None and last_pkt_at - last_level_at >= 0.12:
                        last_level_at = last_pkt_at
                        on_level(speaker, 0.0 if suppressed else rms)
                    speaking = chunker.in_speech
                    clip = chunker.feed(pcm, suppressed=suppressed, on_live_pcm=live_cb)
                    if clip is not None:
                        deliver(clip)
                    elif speaking and not chunker.in_speech and on_turn_end is not None:
                        on_turn_end(speaker)

                pkt_frames = wintypes.UINT(0)
                if get_next_pkt(cap_ptr, ctypes.byref(pkt_frames)) < 0:
                    raise OSError("Audio device disconnected. Reconnect and retry.")

        tail = chunker.flush()
        if tail is not None:
            deliver(tail)
    except Exception as exc:
        logger.warning("WASAPI capture (%s) stopped: %s", speaker, exc)
        if on_error is not None and not stop.is_set():
            on_error(f"{speaker}: {exc}")
    finally:
        if started and client_ptr.value:
            try:
                _vtable_fn(client_ptr, 11, ctypes.c_long)(client_ptr)  # Stop
            except Exception:
                pass
        if fmt_ptr.value:
            ole32.CoTaskMemFree(fmt_ptr)
        _com_release(cap_ptr)
        _com_release(client_ptr)
        _com_release(dev_ptr)
        _com_release(enum_ptr)
        if co_inited:
            ole32.CoUninitialize()


class VoiceCapture:
    """Manages speaker loopback ('Other'), microphone ('You'), or both capture threads."""

    SOURCES = ("both", "meeting", "mic")

    def __init__(
        self,
        on_utterance: Callable[[str, bytes, float], None],
        on_level: Callable[[str, float], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_pcm: Callable[[str, bytes], None] | None = None,
        on_turn_end: Callable[[str], None] | None = None,
    ) -> None:
        self._on_utterance = on_utterance
        self._on_level = on_level
        self._on_error = on_error
        self._on_pcm = on_pcm
        self._on_turn_end = on_turn_end
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._cuts: list[queue.SimpleQueue[Callable[[], None]]] = []
        self._source: str = "both"

    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    @property
    def source(self) -> str:
        return self._source

    def start(self, source: str = "both", *, streaming: bool = False,
              output_id: str = "", mic_id: str = "") -> None:
        self.stop()
        if source not in self.SOURCES:
            raise ValueError("Unknown audio source")
        src = source
        self._source = src
        self._stop = threading.Event()
        echo = _EchoTracker() if src == "both" else None
        specs: list[tuple[bool, str]] = []
        if src in ("both", "meeting"):
            specs.append((True, "Other"))
        if src in ("both", "mic"):
            specs.append((False, "You"))
        for loopback, speaker in specs:
            cuts = queue.SimpleQueue()
            self._cuts.append(cuts)
            t = threading.Thread(
                target=_run_wasapi_stream,
                kwargs={
                    "cuts": cuts,
                    "loopback": loopback,
                    "device_id": output_id if loopback else mic_id,
                    "speaker": speaker,
                    "stop": self._stop,
                    "on_utterance": self._on_utterance,
                    "on_pcm": self._on_pcm if streaming else None,
                    "on_turn_end": self._on_turn_end if streaming else None,
                    "on_level": self._on_level,
                    "on_error": self._on_error,
                    "echo": echo,
                },
                name=f"paperduck-wasapi-{speaker.lower()}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)

    def request_flush(self, done: Callable[[], None]) -> int:
        """Finish speech on each running source without stopping either stream."""
        count = 0
        for thread, cuts in zip(self._threads, self._cuts):
            if thread.is_alive():
                cuts.put(done)
                count += 1
        return count

    def stop(self) -> None:
        self._stop.set()
        self._cuts.clear()
        for t in self._threads:
            t.join(timeout=1.5)
        self._threads.clear()

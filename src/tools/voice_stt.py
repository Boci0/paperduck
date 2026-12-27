"""Speech-to-text transcription and fast speaker/turn-linking intelligence for Interview Mode.

- Choose a speech provider independently of the chat model. DeepSeek ASR and Whisper
  transcribe complete turns. Gemini also supports interim captions.
- Links consecutive chunks from the same speaker into coherent multi-sentence turns, detects
  questions/prompts immediately, and links follow-up clarifications to the active question.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from src.tools.ai_assist import (
    PRESETS,
    _OPENER,
    _request,
    cached_gemini_helpers,
    is_gemini,
    load_key,
    validate_base_url,
)

logger = logging.getLogger(__name__)

GEMINI_TRANSCRIBE_MODEL = "gemini-transcribe-1"
GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-4-hydrogen")
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OPENAI_WHISPER_MODEL = "whisper-1"
GROQ_WHISPER_MODEL = "whisper-large-v3-turbo"
STT_TIMEOUT_S = 20.0
TURN_LINK_WINDOW_S = 5.0    # merge unanswered consecutive chunks from the same speaker within 5s
UPDATE_LINK_WINDOW_S = 3.5  # merge quick follow-up clarifications onto an answered turn only within 3.5s

_WORKING_GEMINI_STT: dict[str, str] = {}

_TRANSCRIBE_PROMPT = (
    "Transcribe verbatim with normal punctuation. Preserve English and Malay code-switching and identifiers. "
    "If there is only silence, noise, filler clicks, or music with no clear speech, return an empty string. "
    "Return only the transcription, no timestamps, no speaker labels, no commentary."
)

# Short acknowledgements, greetings, and logistics checks that should never auto-trigger an answer
_BACKCHANNEL_RE = re.compile(
    r"^(?:ok(?:ay)?|yeah|yep|yes|no|nope|nah|uh[- ]?huh|mm[- ]?hmm|hmm+|mhm|right|sure|got it|"
    r"i see|makes sense|cool|great|awesome|nice|thanks?|thank you|alright|all right|perfect|"
    r"good|sounds good|interesting|true|exactly|indeed|hello|hi|hey|bye|goodbye|"
    r"baik(?:lah)?|okey|faham|betul|ya|terima kasih|boleh dengar(?: saya)?|boleh nampak skrin(?: saya)?|"
    r"welcome|of course|no problem|fair enough|understood|"
    r"is that okay|does that sound (?:good|okay|fair)|can you hear me|can you see my screen|"
    r"are you ready|how are you(?: doing)?(?: today)?|ready to (?:begin|start))[.!?\s]*$",
    re.I,
)

_MEETING_CHECK = re.compile(
    r"^(?:(?:hey|hello|hi|okay|okey|so|jadi|baik)[,! .]+)*(?:boleh(?:kah)?(?: (?:awak|anda|kamu|you))? "
    r"(?:dengar(?: saya| suara saya| me)?|nampak (?:skrin|screen)(?: saya)?|hear me|see my screen)|"
    r"can you (?:hear me|see my screen|dengar saya|nampak skrin saya))(?: (?:tak|now|sekarang))?[.!?\s]*$",
    re.I,
)
_MALAY_PROMPT = re.compile(
    r"^(?:(?:so|jadi|okey|okay|baik|sekarang)[, ]+)*(?:apa(?:kah)?|kenapa|mengapa|bagaimana(?:kah)?|"
    r"macam mana|bila(?:kah)?|mana(?:kah)?|siapa(?:kah)?|berapa(?:kah)?|adakah|"
    r"boleh(?:kah)? (?:awak|anda|kamu|you|terangkan|jelaskan|explain|ceritakan|tunjukkan)|"
    r"terangkan|jelaskan|ceritakan|huraikan|bandingkan|tuliskan|cuba (?:jelaskan|terangkan|explain))\b", re.I
)

# Explicit question / task / interview prompt cues even when STT omits '?'
_QUESTION_START_RE = re.compile(
    r"^(?:what|how|why|when|where|which|who|whom|whose|can you|could you|would you|will you|"
    r"do you|did you|have you|are you|is there|are there|tell me|explain|describe|walk me through|"
    r"compare|implement|write|design|solve|optimize|debug|give me|talk about|elaborate|"
    r"share|what if)\b",
    re.I,
)
_QUESTION_PHRASE_RE = re.compile(
    r"\b(?:what(?:'s| is| are| would| do| did| was| were)|how (?:do|does|would|can|did|many|much|long|have)|"
    r"why (?:do|does|did|is|are|would|should)|can you|could you|would you|tell me about|walk me through|"
    r"describe a time|give me an example|explain (?:how|why|what|the)|difference between|"
    r"time complexity|space complexity|how would you|what happens (?:if|when)|trade[- ]?offs?|"
    r"strengths? and weakness|greatest weakness|tell me about yourself|your background|your experience|"
    r"your approach to)\b",
    re.I,
)

_EMPTY_TRANSCRIPT_RE = re.compile(
    r"^(?:\[?(?:silence|no speech|inaudible|music|noise|applause|blank_audio)\]?\.?\s*)+$",
    re.I,
)


@dataclass
class TranscriptEntry:
    speaker: str  # "Other" (meeting speaker) or "You" (microphone)
    text: str
    at: float
    turn_id: int = 0


def clean_transcript(text: str) -> str:
    """Strip whitespace and discard model noise tokens like '[silence]' or '[BLANK_AUDIO]'."""
    cleaned = " ".join((text or "").strip().split())
    if not cleaned or _EMPTY_TRANSCRIPT_RE.match(cleaned):
        return ""
    return cleaned


def append_linked_entry(
    entries: list[TranscriptEntry],
    speaker: str,
    text: str,
    now: float | None = None,
    *,
    max_entries: int = 30,
    answered_turn_id: int = 0,
) -> tuple[TranscriptEntry, bool]:
    """Append or link `text` onto `entries`.

    - Unanswered consecutive chunks from the same speaker within TURN_LINK_WINDOW_S merge together
      so multi-sentence setup statements link onto the question that follows.
    - Once a turn has been answered (`prev.turn_id == answered_turn_id`), a new question OR a chunk
      after UPDATE_LINK_WINDOW_S always starts a fresh turn_id so new questions are never blocked.
    """
    ts = time.time() if now is None else now
    clean = clean_transcript(text)
    if entries and entries[-1].speaker == speaker:
        prev = entries[-1]
        gap = ts - prev.at
        was_answered = answered_turn_id > 0 and prev.turn_id == answered_turn_id
        can_merge = (
            (not was_answered and gap <= TURN_LINK_WINDOW_S)
            or (was_answered and gap <= UPDATE_LINK_WINDOW_S and not should_auto_answer(speaker, clean)
                and not (_unfinished(clean) and (_QUESTION_START_RE.match(clean) or _MALAY_PROMPT.match(clean))))
        )
        if can_merge:
            prev.text = f"{prev.text} {clean}".strip()
            prev.at = ts
            return prev, True
    next_id = (entries[-1].turn_id + 1) if entries else 1
    entry = TranscriptEntry(speaker=speaker, text=clean, at=ts, turn_id=next_id)
    entries.append(entry)
    if len(entries) > max_entries:
        del entries[:-max_entries]
    return entry, False


def _unfinished(text: str) -> bool:
    return bool(re.search(
        r"(?:\.\.\.|\u2026|,|\b(?:how would you|can you|could you|what if|what is|tell me about|"
        r"the|a|an|using|without|and|or|because|such as|boleh(?:kah)? (?:awak|anda|kamu|you)|"
        r"macam mana nak|tanpa|dengan menggunakan|dan|atau|sebab)\.?)$", text, re.I
    ))


def _commentary(text: str) -> bool:
    return "?" not in text and bool(re.match(
        r"^(?:we|i|you) (?:already |just )?(?:discussed|covered|mentioned|explained|talked about)\b", text, re.I
    ))


_ASIDE = re.compile(
    r"\b(?:while you(?:'re| are) (?:looking at|working on|thinking about) (?:that|it|this)|"
    r"(?:the )?funny (?:thing|story) (?:is|about)|on (?:a|an) (?:side|unrelated) note|"
    r"speaking of which|off topic|i digress)\b", re.I,
)
_CONSTRAINT = re.compile(
    r"^(?:(?:and|but|tapi|dan|also|please)[, ]+)*(?:(?:tanpa|guna|gunakan|hanya|jangan|without|"
    r"no|only|use|assume|keep|avoid|must|don't|do not|make sure|you (?:must|cannot|can only))\s+\w|"
    r"in place\b|in O\()", re.I,
)


def task_fragment(text: str) -> str:
    """Keep constraints before an aside. Leave the transcript itself untouched."""
    text = _ASIDE.split(text, maxsplit=1)[0]
    return re.sub(r"(?:^|(?<=[.!?]))\s*(?:oh,? )?(?:and|by the way)[, ]*$", "", text, flags=re.I).strip()


def is_constraint(text: str) -> bool:
    return bool(_CONSTRAINT.match(text))


def should_auto_answer(speaker: str, text: str) -> bool:
    """True when `Other` finished a real question or prompt worth answering automatically.

    Never triggers on `You` (your own speech is recorded as context) or short backchannels.
    """
    if speaker != "Other":
        return False
    cleaned = task_fragment(clean_transcript(text))
    if not cleaned:
        return False
    if _BACKCHANNEL_RE.match(cleaned) or _MEETING_CHECK.match(cleaned):
        return False
    # A greeting plus a screen check can share a caption with the setup.
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    cleaned = " ".join(line for line in sentences if not _MEETING_CHECK.fullmatch(line))
    if not cleaned:
        return False
    # "When I run this..." describes an observation, not a request for timing.
    if re.match(r"^when (?:I|we|you|they)\b", cleaned, re.I) and "?" not in cleaned:
        return bool(_QUESTION_PHRASE_RE.search(cleaned))
    if _unfinished(cleaned) or _commentary(cleaned):
        return False
    words = cleaned.split()
    if _MALAY_PROMPT.match(cleaned) and len(words) >= 3:
        return True
    if re.fullmatch(r"(?:kenapa|mengapa|macam mana|why|how|why not|what else|what next|(?:time|space) complexity|"
                    r"any alternatives|an example|contohnya|contoh lain|apa lagi|kenapa pula|why so|then what)[?.]?", cleaned, re.I):
        return True
    if re.match(r"^(?:(?:and|but|so)[, ]+)?(?:what about|how about|bagaimana pula|macam mana pula)\s+\S", cleaned, re.I):
        return True
    if cleaned.endswith("?") and len(words) >= 3:
        return True
    if len(words) >= 4 and (_QUESTION_START_RE.search(cleaned) or _QUESTION_PHRASE_RE.search(cleaned)):
        return True
    return False


def classify_turn(
    speaker: str,
    full_turn_text: str,
    latest_chunk_text: str,
    *,
    already_answered_turn: bool,
) -> str:
    """Decide what to do with a new chunk: 'answer', 'update', or 'context'.

    - 'You' always returns 'context' (recorded so answers reflect what you already said).
    - Short backchannels from 'Other' return 'context'.
    - First question/prompt in a turn returns 'answer'.
    - A new constraint added to an already-answered 'Other' turn returns 'update'.
    """
    if speaker != "Other":
        return "context"
    chunk = clean_transcript(latest_chunk_text)
    if not chunk or _BACKCHANNEL_RE.match(chunk) or _MEETING_CHECK.match(chunk) or _unfinished(chunk) or _commentary(chunk):
        return "context"
    if not already_answered_turn:
        if should_auto_answer(speaker, chunk) or should_auto_answer(speaker, full_turn_text):
            return "answer"
        return "context"
    # Length alone is a poor signal: a long anecdote is not a clarification.
    if should_auto_answer(speaker, chunk) or is_constraint(task_fragment(chunk)):
        return "update"
    return "context"


def format_interview_prompt(entries: list[TranscriptEntry], max_entries: int = 10, *, is_update: bool = False) -> str:
    """Format speaker-attributed transcript with prior context linked to Other's latest turn."""
    recent = entries[-max_entries:]
    if not recent:
        return ""
    latest_idx = next((i for i in range(len(recent) - 1, -1, -1) if recent[i].speaker == "Other"), len(recent) - 1)
    prior = recent[:latest_idx]
    latest = recent[latest_idx]
    parts: list[str] = []
    if prior:
        parts.append("Prior conversation:\n" + "\n".join(f"{e.speaker}: {e.text}" for e in prior))
    if is_update:
        parts.append(f"Other added more detail to their question:\nOther: {latest.text}")
        parts.append("Update the answer concisely to incorporate the new detail.")
    else:
        parts.append(f"Current question from Other:\nOther: {latest.text}")
    return "\n\n".join(parts)


def latest_other_preview(entries: list[TranscriptEntry], max_chars: int = 140) -> str:
    """Compact user-bubble summary of Other's latest linked turn."""
    latest = next((e.text for e in reversed(entries) if e.speaker == "Other"), "")
    if not latest:
        latest = entries[-1].text if entries else ""
    if len(latest) > max_chars:
        latest = latest[: max_chars - 3].rstrip() + "..."
    return f"Other: {latest}" if latest else ""


def _extract_gemini_text(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"].strip()
    out: list[str] = []
    for step in data.get("steps") or data.get("outputs") or ():
        if not isinstance(step, dict):
            continue
        if isinstance(step.get("text"), str) and step.get("type") in (None, "text", "model_output"):
            out.append(step["text"])
        content = step.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    out.append(block["text"])
    return " ".join(p.strip() for p in out if p and p.strip()).strip()


def _transcribe_gemini(base_url: str, key: str, wav_bytes: bytes, active_model: str = "",
                       *, cancel: threading.Event | None = None) -> str:
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    candidates: list[str] = []
    if cached := _WORKING_GEMINI_STT.get(base_url):
        candidates.append(cached)
    if GEMINI_TRANSCRIBE_MODEL not in candidates:
        candidates.append(GEMINI_TRANSCRIBE_MODEL)
    for helper in cached_gemini_helpers(base_url):
        if helper.id not in candidates:
            candidates.append(helper.id)
    for fb in GEMINI_FALLBACK_MODELS:
        if fb not in candidates:
            candidates.append(fb)
    if active_model and is_gemini(base_url) and active_model not in candidates:
        candidates.append(active_model)

    last_err: Exception | None = None
    for model in candidates:
        t0 = time.monotonic()
        if model == GEMINI_TRANSCRIBE_MODEL:
            body: dict[str, Any] = {
                "model": model,
                "input": [{"type": "audio", "data": b64, "mime_type": "audio/wav"}],
                "generation_config": {"transcription_config": {"language_codes": []}},
            }
        else:
            body = {
                "model": model,
                "input": [
                    {"type": "text", "text": _TRANSCRIBE_PROMPT},
                    {"type": "audio", "data": b64, "mime_type": "audio/wav"},
                ],
                "generation_config": {"temperature": 0.0, "max_output_tokens": 256},
            }
        try:
            data = _request(base_url, key, "/interactions", body, STT_TIMEOUT_S, cancel=cancel)
            _WORKING_GEMINI_STT[base_url] = model
            text = clean_transcript(_extract_gemini_text(data))
            logger.info("voice STT %s: %.2fs (%d chars)", model, time.monotonic() - t0, len(text))
            return text
        except ValueError as exc:
            last_err = exc
            if _WORKING_GEMINI_STT.get(base_url) == model:
                _WORKING_GEMINI_STT.pop(base_url, None)
            if str(exc) in ("bad model or url", "bad request", "forbidden"):
                continue
            raise
    if last_err is not None:
        raise last_err
    return ""


def _multipart_audio_body(wav_bytes: bytes, model: str, boundary: str) -> bytes:
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\n"
            "Content-Disposition: form-data; name=\"file\"; filename=\"clip.wav\"\r\n"
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8"),
        wav_bytes,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts if model else parts[2:])  # DeepSeek accepts the file alone


def _transcribe_clip(base_url: str, key: str, model: str, wav_bytes: bytes, *, deepseek: bool) -> str:
    url = validate_base_url(base_url).rstrip("/") + ("/tools/asr" if deepseek else "/audio/transcriptions")
    boundary = f"paperduck-{uuid.uuid4().hex}"
    payload = _multipart_audio_body(wav_bytes, model, boundary)
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "Paperduck/3.3",
        },
    )
    t0 = time.monotonic()
    try:
        with _OPENER.open(req, timeout=STT_TIMEOUT_S) as resp:
            raw = resp.read(256 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise ValueError("bad key") from exc
        if exc.code == 429:
            raise ValueError("rate limited") from exc
        raise ValueError(f"http {exc.code}") from exc
    except OSError as exc:
        raise ValueError("network") from exc
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("text"), str):
            raise ValueError("missing transcription")
        text = clean_transcript(parsed["text"])
    except json.JSONDecodeError as exc:
        raise ValueError("invalid transcription") from exc
    logger.info("voice STT %s: %.2fs (%d chars)", model or "DeepSeek ASR", time.monotonic() - t0, len(text))
    return text


def resolve_stt_backend(active_base_url: str = "", active_model: str = "",
                        provider: str = "auto") -> tuple[str, str, str, str] | None:
    """Return (kind, URL, key, model). An explicit choice never sends audio to another service."""
    gemini = is_gemini(active_base_url)
    options = {
        "gemini": ("gemini", active_base_url if gemini else PRESETS["gemini"][1], active_model if gemini else ""),
        "groq": ("whisper", GROQ_BASE_URL, GROQ_WHISPER_MODEL),
        "openai": ("whisper", PRESETS["openai"][1], OPENAI_WHISPER_MODEL),
        "deepseek": ("deepseek", PRESETS["deepseek"][1], ""),
    }
    # Prefer the active service in Auto, then keep the established fallback order.
    # Never send a saved key or a clip to a custom chat endpoint.
    # Keys are per host. A root chat URL and its /v1 preset share a provider.
    active_host = urlsplit(active_base_url).netloc.lower()
    for name, (kind, url, model) in sorted(options.items(), key=lambda item: urlsplit(item[1][1]).netloc.lower() != active_host):
        if provider in ("auto", name) and (key := load_key(url)):
            return kind, url, key, model
    return None


def speech_label(backend: tuple[str, str, str, str]) -> str:
    kind, url, _, _ = backend
    if kind == "gemini":
        return "Gemini Live"
    if kind == "deepseek":
        return "DeepSeek clips"
    return "Groq Whisper" if url == GROQ_BASE_URL else "OpenAI Whisper"


def stt_status_label(active_base_url: str = "", active_model: str = "", provider: str = "auto") -> str:
    backend = resolve_stt_backend(active_base_url, active_model, provider)
    if backend is None:
        return "Add a speech key in Setup." if provider == "auto" else "Key missing. Check Setup."
    return "Voice: " + speech_label(backend)


def transcribe_wav(wav_bytes: bytes, active_base_url: str = "", active_model: str = "",
                   *, backend: tuple[str, str, str, str] | None = None, cancel: threading.Event | None = None) -> str:
    """Use the listening session provider, or resolve one for a standalone clip."""
    backend = backend or resolve_stt_backend(active_base_url, active_model)
    if backend is None:
        raise ValueError("no voice key")
    kind, url, key, model = backend
    if kind == "gemini":
        return _transcribe_gemini(url, key, wav_bytes, model, cancel=cancel)
    if cancel is not None and cancel.is_set():
        return ""
    return _transcribe_clip(url, key, model, wav_bytes, deepseek=kind == "deepseek")

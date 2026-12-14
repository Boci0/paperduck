"""Silent live-meeting voice capture & transcript panel embedded in AI Chat for Interview Mode."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from src.tools.voice_capture import DEFAULT_MIC_VAD, DEFAULT_SPEAKER_VAD, VoiceCapture
from src.tools.voice_live_stt import GeminiLiveTranscriber
from src.tools.voice_stt import (
    TranscriptEntry,
    append_linked_entry,
    classify_turn,
    format_interview_prompt,
    latest_other_preview,
    resolve_stt_backend,
    stt_status_label,
    transcribe_wav,
)
from src.ui.theme import (
    ACCENT_HEX,
    DANGER_HEX,
    FONT_FAMILY,
    GLASS_RAISED_RGBA,
    HOVER_RGBA,
    ON_ACCENT_HEX,
    OUTLINE_RGBA,
    TEXT_DIM_HEX,
    TEXT_HEX,
    rgba_css,
    ui_font,
)

logger = logging.getLogger(__name__)

MAX_TRANSCRIPT_ENTRIES = 30
MAX_STT_QUEUE = 6


class VoiceBar(QWidget):
    """Compact silent voice bar: listens to meeting audio (Other) and/or mic (You), links turns, and asks AI fast."""

    ask_requested = pyqtSignal(str, str)  # (short bubble label, full linked prompt)
    resized = pyqtSignal()
    listening_changed = pyqtSignal(bool)

    _level_sig = pyqtSignal(str, float)
    _interim_sig = pyqtSignal(str, str)
    _transcript_sig = pyqtSignal(str, str)
    _status_sig = pyqtSignal(str, bool)

    def __init__(
        self,
        *,
        get_provider: Callable[[], tuple[str, str]],
        is_chat_busy: Callable[[], bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_provider = get_provider
        self._is_chat_busy = is_chat_busy
        self._entries: list[TranscriptEntry] = []
        self._answered_turn_id: int = 0
        self._turn_updates: int = 0
        self._pending_auto: bool | None = None  # None: idle, False: new answer, True: linked update
        self._listening = False
        self._live_stt: GeminiLiveTranscriber | None = None
        self._stt_queue: queue.Queue[tuple[str, bytes] | None] = queue.Queue()
        self._stt_thread: threading.Thread | None = None
        self._stt_stop = threading.Event()
        self._capture = VoiceCapture(
            on_utterance=self._on_utterance_worker,
            on_level=self._on_level_worker,
            on_error=self._on_error_worker,
            on_pcm=self._on_pcm_worker,
            on_turn_end=self._on_turn_end_worker,
        )

        self._level_sig.connect(self._on_level_ui)
        self._interim_sig.connect(self._on_interim_ui)
        self._transcript_sig.connect(self._on_transcript_ui)
        self._status_sig.connect(self._on_status_ui)

        self._build_ui()
        self.refresh_status()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(4)

        btn_css = (
            f"QPushButton {{ color: {TEXT_HEX}; background: transparent; border: 1px solid {rgba_css(OUTLINE_RGBA)};"
            f" border-radius: 5px; padding: 2px 8px; font-family: \"{FONT_FAMILY}\"; font-size: 8.5pt; }}"
            f" QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; }}"
            f" QPushButton:disabled {{ color: {TEXT_DIM_HEX}; }}"
        )
        self._btn_idle_css = btn_css
        self._btn_live_css = (
            f"QPushButton {{ color: {ON_ACCENT_HEX}; background: {ACCENT_HEX}; border: 1px solid {ACCENT_HEX};"
            f" border-radius: 5px; padding: 2px 8px; font-family: \"{FONT_FAMILY}\"; font-size: 8.5pt; font-weight: 600; }}"
        )
        combo_css = (
            f"QComboBox {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};"
            f" border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 5px; padding: 2px 6px;"
            f" font-family: \"{FONT_FAMILY}\"; font-size: 8.5pt; }}"
            f" QComboBox QAbstractItemView {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX}; }}"
        )

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)

        self._listen_btn = QPushButton("Listen", self)
        self._listen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._listen_btn.setStyleSheet(self._btn_idle_css)
        self._listen_btn.clicked.connect(self.toggle_listening)
        top.addWidget(self._listen_btn)

        self._source = QComboBox(self)
        self._source.addItem("Other + You", "both")
        self._source.addItem("Meeting only", "meeting")
        self._source.addItem("Mic only", "mic")
        self._source.setStyleSheet(combo_css)
        self._source.setToolTip("Other = meeting speaker audio (WASAPI loopback); You = your microphone")
        self._source.currentIndexChanged.connect(self._on_source_changed)
        top.addWidget(self._source)

        self._auto_chk = QCheckBox("Auto", self)
        self._auto_chk.setChecked(True)
        self._auto_chk.setFont(ui_font(8.5))
        self._auto_chk.setStyleSheet(f"QCheckBox {{ color: {TEXT_HEX}; spacing: 4px; background: transparent; }}")
        self._auto_chk.setToolTip("Immediately answers when Other asks a question and links follow-up context (never triggers on You)")
        top.addWidget(self._auto_chk)

        top.addStretch(1)

        self._ask_btn = QPushButton("Ask", self)
        self._ask_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ask_btn.setStyleSheet(btn_css)
        self._ask_btn.setEnabled(False)
        self._ask_btn.setToolTip("Send the linked transcript to AI Chat now")
        self._ask_btn.clicked.connect(self.ask_now)
        top.addWidget(self._ask_btn)

        self._clear_btn = QPushButton("Clear", self)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setStyleSheet(btn_css)
        self._clear_btn.setEnabled(False)
        self._clear_btn.clicked.connect(self.clear_transcript)
        top.addWidget(self._clear_btn)

        root.addLayout(top)

        self._status = QLabel("", self)
        self._status.setFont(ui_font(8.0))
        self._status.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: transparent;")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self._status)

        self._transcript = QPlainTextEdit(self)
        self._transcript.setReadOnly(True)
        self._transcript.setFont(ui_font(8.5))
        self._transcript.setMaximumHeight(82)
        self._transcript.setPlaceholderText("Live transcript (Other / You) appears here...")
        self._transcript.setStyleSheet(
            f"QPlainTextEdit {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};"
            f" border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 4px 6px; }}"
        )
        self._transcript.hide()
        root.addWidget(self._transcript)

    @property
    def listening(self) -> bool:
        return self._listening

    @property
    def entries(self) -> list[TranscriptEntry]:
        return list(self._entries)

    def refresh_status(self) -> None:
        if self._listening:
            return
        url, model = self._get_provider()
        self._status.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: transparent;")
        self._status.setText(stt_status_label(url, model))

    def _on_source_changed(self) -> None:
        if self._listening:
            src = str(self._source.currentData() or "both")
            self._capture.start(src, streaming=self._live_stt is not None)

    def toggle_listening(self) -> None:
        if self._listening:
            self.stop_listening()
        else:
            self.start_listening()

    def start_listening(self) -> bool:
        if self._listening:
            return True
        url, model = self._get_provider()
        backend = resolve_stt_backend(url, model)
        if backend is None:
            self._set_status("Save a Gemini or OpenAI key in Setup to transcribe voice.", error=True)
            return False
        kind, _burl, key, _bmodel = backend
        self._stt_stop.clear()
        use_live = kind == "gemini"
        if use_live:
            self._live_stt = GeminiLiveTranscriber(
                key,
                on_interim=self._on_interim_worker,
                on_final=self._on_final_worker,
                on_error=self._on_error_worker,
            )
        else:
            self._live_stt = None
            self._stt_queue = queue.Queue()
            self._stt_thread = threading.Thread(target=self._stt_worker, name="paperduck-stt", daemon=True)
            self._stt_thread.start()
        src = str(self._source.currentData() or "both")
        self._capture.start(src, streaming=use_live)
        self._listening = True
        self._listen_btn.setText("Stop")
        self._listen_btn.setStyleSheet(self._btn_live_css)
        self._transcript.show()
        self._set_status("Listening (live)..." if use_live else "Listening...", error=False)
        self.listening_changed.emit(True)
        self.resized.emit()
        return True

    def stop_listening(self) -> None:
        was = self._listening
        self._listening = False
        self._pending_auto = None
        self._capture.stop()
        self._stt_stop.set()
        if self._live_stt is not None:
            self._live_stt.close()
            self._live_stt = None
        try:
            self._stt_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._stt_thread is not None and self._stt_thread.is_alive():
            self._stt_thread.join(timeout=1.0)
        self._stt_thread = None
        self._listen_btn.setText("Listen")
        self._listen_btn.setStyleSheet(self._btn_idle_css)
        self.refresh_status()
        if was:
            self.listening_changed.emit(False)
            self.resized.emit()

    def clear_transcript(self) -> None:
        self._entries.clear()
        self._answered_turn_id = 0
        self._turn_updates = 0
        self._pending_auto = None
        self._transcript.clear()
        self._ask_btn.setEnabled(False)
        self._clear_btn.setEnabled(False)
        if not self._listening:
            self._transcript.hide()
            self.resized.emit()

    def _emit_interview_ask(self, *, is_update: bool) -> bool:
        if not self._entries:
            return False
        has_other = any(e.speaker == "Other" for e in self._entries)
        if has_other:
            prompt = format_interview_prompt(self._entries, is_update=is_update)
            bubble = latest_other_preview(self._entries)
            latest_other = next((e for e in reversed(self._entries) if e.speaker == "Other"), None)
            if latest_other is not None:
                if latest_other.turn_id != self._answered_turn_id:
                    self._answered_turn_id = latest_other.turn_id
                    self._turn_updates = 0
                elif is_update:
                    self._turn_updates += 1
        else:
            prompt = " ".join(e.text for e in self._entries).strip()
            bubble = prompt
        if not prompt:
            return False
        self._pending_auto = None
        self.ask_requested.emit(bubble, prompt)
        if not has_other:
            self.clear_transcript()
        return True

    def ask_now(self) -> None:
        self._emit_interview_ask(is_update=False)

    def flush_pending(self) -> bool:
        """Called when AI Chat becomes idle: sends any linked follow-up that arrived mid-answer."""
        if self._pending_auto is None or not self._auto_chk.isChecked() or self._is_chat_busy():
            return False
        return self._emit_interview_ask(is_update=bool(self._pending_auto))

    # ------------------------------------------------------------------ worker callbacks

    def _on_pcm_worker(self, speaker: str, pcm_16k: bytes) -> None:
        live = self._live_stt
        if live is not None and not self._stt_stop.is_set():
            live.feed_pcm(speaker, pcm_16k)

    def _on_turn_end_worker(self, speaker: str) -> None:
        live = self._live_stt
        if live is not None and not self._stt_stop.is_set():
            live.end_turn(speaker)

    def _on_interim_worker(self, speaker: str, text: str) -> None:
        if not self._stt_stop.is_set():
            try:
                self._interim_sig.emit(speaker, text)
            except RuntimeError:
                pass

    def _on_final_worker(self, speaker: str, text: str) -> None:
        if not self._stt_stop.is_set():
            try:
                self._transcript_sig.emit(speaker, text)
            except RuntimeError:
                pass

    def _on_utterance_worker(self, speaker: str, wav_bytes: bytes, _dur: float) -> None:
        if self._stt_stop.is_set():
            return
        while self._stt_queue.qsize() >= MAX_STT_QUEUE:
            try:
                self._stt_queue.get_nowait()
            except queue.Empty:
                break
        self._stt_queue.put((speaker, wav_bytes))

    def _on_level_worker(self, speaker: str, rms: float) -> None:
        if not self._stt_stop.is_set():
            try:
                self._level_sig.emit(speaker, rms)
            except RuntimeError:
                pass

    def _on_error_worker(self, err: str) -> None:
        if not self._stt_stop.is_set():
            try:
                self._status_sig.emit(f"Audio error: {err}", True)
            except RuntimeError:
                pass

    def _stt_worker(self) -> None:
        while not self._stt_stop.is_set():
            try:
                item = self._stt_queue.get(timeout=0.3)
            except queue.Empty:
                continue
            if item is None or self._stt_stop.is_set():
                break
            speaker, wav_bytes = item
            try:
                self._status_sig.emit(f"Transcribing {speaker}...", False)
            except RuntimeError:
                break
            url, model = self._get_provider()
            try:
                text = transcribe_wav(wav_bytes, url, model)
            except ValueError as exc:
                try:
                    self._status_sig.emit(f"Voice error ({exc})", True)
                except RuntimeError:
                    break
                continue
            except Exception as exc:
                logger.warning("STT failed: %s", exc)
                continue
            if text and not self._stt_stop.is_set():
                try:
                    self._transcript_sig.emit(speaker, text)
                except RuntimeError:
                    break
            elif not self._stt_stop.is_set():
                try:
                    self._status_sig.emit("Listening...", False)
                except RuntimeError:
                    break

    # ------------------------------------------------------------------ Qt thread handlers

    def _set_status(self, text: str, *, error: bool = False) -> None:
        self._status.setStyleSheet(f"color: {DANGER_HEX if error else TEXT_DIM_HEX}; background: transparent;")
        self._status.setText(text)

    def _on_status_ui(self, text: str, error: bool) -> None:
        if self._listening or error:
            self._set_status(text, error=error)

    def _on_interim_ui(self, speaker: str, text: str) -> None:
        if not self._listening:
            return
        preview = text if len(text) <= 72 else "..." + text[-69:]
        self._set_status(f"{speaker}: {preview}", error=False)

    def _on_level_ui(self, speaker: str, rms: float) -> None:
        if not self._listening or self._live_stt is not None:
            return  # live streaming mode shows real-time interim captions instead of generic level text
        thresh = DEFAULT_SPEAKER_VAD if speaker == "Other" else DEFAULT_MIC_VAD
        if rms >= thresh:
            self._set_status(f"Listening ({speaker} speaking...)", error=False)

    def _on_transcript_ui(self, speaker: str, text: str) -> None:
        self.add_transcript(speaker, text)

    def _render_transcript(self) -> None:
        self._transcript.setPlainText("\n".join(f"{e.speaker}: {e.text}" for e in self._entries))
        sb = self._transcript.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def add_transcript(self, speaker: str, text: str, *, now: float | None = None) -> bool:
        """Append or link one transcribed chunk and trigger/queue auto-answer when Other asks a question."""
        clean = " ".join((text or "").strip().split())
        if not clean:
            return False
        entry, _merged = append_linked_entry(
            self._entries,
            speaker,
            clean,
            now=now,
            max_entries=MAX_TRANSCRIPT_ENTRIES,
            answered_turn_id=self._answered_turn_id,
        )
        self._render_transcript()
        if not self._transcript.isVisible():
            self._transcript.show()
            self.resized.emit()
        self._ask_btn.setEnabled(True)
        self._clear_btn.setEnabled(True)
        if self._listening:
            self._set_status("Listening...", error=False)
        if not self._auto_chk.isChecked():
            return False
        action = classify_turn(
            speaker,
            entry.text,
            clean,
            already_answered_turn=(entry.turn_id == self._answered_turn_id),
        )
        if action == "context":
            return False
        if action == "update" and self._turn_updates >= 1:
            return False  # cap to at most 1 auto-update per turn to avoid cascading spend
        is_update = action == "update"
        if self._is_chat_busy():
            # Queue the linked update/question so it fires the instant the current fast reply lands
            self._pending_auto = is_update if self._pending_auto is None else (self._pending_auto and is_update)
            return False
        return self._emit_interview_ask(is_update=is_update)

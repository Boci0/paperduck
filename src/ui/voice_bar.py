"""Silent live-meeting voice capture & transcript panel embedded in AI Chat for Interview Mode."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from src.tools.voice_capture import VoiceCapture
from src.tools.voice_live_stt import GeminiLiveTranscriber
from src.tools.voice_stt import (
    TranscriptEntry,
    append_linked_entry,
    classify_turn,
    clean_transcript,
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
LIVE_TIMEOUT_S = 12.0


class VoiceBar(QWidget):
    """Compact silent voice bar: listens to meeting audio (Other) and/or mic (You), links turns, and asks AI fast."""

    ask_requested = pyqtSignal(str, str)  # (short bubble label, full linked prompt)
    edit_requested = pyqtSignal(str)
    new_question = pyqtSignal()
    settings_requested = pyqtSignal()
    resized = pyqtSignal()
    listening_changed = pyqtSignal(bool)

    _event = pyqtSignal(object, str, str, object)  # session, event, speaker, value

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
        self._last_final: dict[str, tuple[str, float]] = {}
        self._answered_turn_id: int = 0
        self._turn_updates: int = 0
        self._pending_auto: tuple[int, bool] | None = None  # target turn, linked update
        self._listening = False
        self._live_stt: GeminiLiveTranscriber | None = None
        self._capture: VoiceCapture | None = None
        self._session: threading.Event | None = None
        self._device_ids = {"Other": "", "You": ""}
        self._levels: dict[str, int] = {}
        self._failed_sources: set[str] = set()
        self._checking = False
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.timeout.connect(self.stop_listening)
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(500)
        self._watchdog.timeout.connect(self._check_timeout)
        self._waiting: list[tuple[str, bytes, float]] = []
        self._early_final: set[str] = set()
        self._batch: Callable[[str, bytes], None] | None = None
        self._clip_fallback = False
        self._live_enabled = threading.Event()
        self._event.connect(self._receive)

        self._build_ui()
        self.refresh_status()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(4)

        btn_css = (
            f"QPushButton {{ color: {TEXT_HEX}; background: transparent; border: 1px solid {rgba_css(OUTLINE_RGBA)};"
            f" border-radius: 5px; padding: 3px 6px; font-family: \"{FONT_FAMILY}\"; font-size: 12px; }}"
            f" QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; }}"
            f" QPushButton:disabled {{ color: {TEXT_DIM_HEX}; }}"
        )
        self._btn_idle_css = btn_css
        self._btn_live_css = (
            f"QPushButton {{ color: {ON_ACCENT_HEX}; background: {ACCENT_HEX}; border: 1px solid {ACCENT_HEX};"
            f" border-radius: 5px; padding: 3px 6px; font-family: \"{FONT_FAMILY}\"; font-size: 12px; font-weight: 600; }}"
        )
        combo_css = (
            f"QComboBox {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};"
            f" border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 5px; padding: 2px 6px;"
            f" font-family: \"{FONT_FAMILY}\"; font-size: 12px; }}"
            f" QComboBox QAbstractItemView {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX}; }}"
        )

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)

        self._listen_btn = QPushButton("Listen", self)
        self._listen_btn.setToolTip("Listen sends selected audio to your transcription provider. Stop ends capture.")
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
        top.addWidget(self._source, 1)

        self._auto_chk = QCheckBox("Auto", self)
        self._auto_chk.setChecked(True)
        self._auto_chk.setFont(ui_font(8.5))
        self._auto_chk.setStyleSheet(f"QCheckBox {{ color: {TEXT_HEX}; spacing: 4px; background: transparent; }}")
        self._auto_chk.setToolTip("Immediately answers when Other asks a question and links follow-up context (never triggers on You)")
        self._auto_chk.toggled.connect(self._auto_changed)
        top.addWidget(self._auto_chk)
        self._options = QPushButton("Interview", self)
        self._options.setStyleSheet(btn_css)
        self._options.setToolTip("Answer style, profile, mock interview and usage")
        self._options.clicked.connect(lambda: self.settings_requested.emit())
        top.addWidget(self._options)


        self._ask_btn = QPushButton("Ask", self)
        self._ask_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ask_btn.setStyleSheet(btn_css)
        self._ask_btn.setEnabled(False)
        self._ask_btn.setToolTip("Send the linked transcript to AI Chat now")
        self._ask_btn.clicked.connect(self.ask_now)

        self._clear_btn = QPushButton("Clear", self)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setStyleSheet(btn_css)
        self._clear_btn.setEnabled(False)
        self._clear_btn.setToolTip("Clear the live transcript and queued question. Sent chat messages remain.")
        self._clear_btn.clicked.connect(self.clear_transcript)

        root.addLayout(top)

        audio = QHBoxLayout()
        audio.setContentsMargins(0, 0, 0, 0)
        self._devices = QPushButton("Devices", self)
        self._devices.setStyleSheet(btn_css)
        self._devices.clicked.connect(self._choose_devices)
        audio.addWidget(self._devices)
        self._check = QPushButton("Test audio", self)
        self._check.setStyleSheet(btn_css)
        self._check.setToolTip("Check local audio levels for 10 seconds. No audio is sent or saved.")
        self._check.clicked.connect(self._test_audio)
        audio.addWidget(self._check)
        self._meter = QLabel("", self)
        self._meter.setToolTip("Current audio level as a percentage of full scale. Off means the device failed.")
        self._meter.setFont(ui_font(8.0))
        self._meter.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: transparent;")
        levels = QHBoxLayout()
        levels.setSpacing(8)
        levels.addWidget(self._meter)
        self._gauges = {}
        for speaker in ("Other", "You"):
            gauge = QProgressBar(self)
            gauge.setAccessibleName(f"{speaker} audio level")
            gauge.setToolTip(f"{speaker} speech activity")
            gauge.setTextVisible(False)
            gauge.setFixedHeight(5)
            gauge.setStyleSheet(
                f"QProgressBar {{ background: {rgba_css(OUTLINE_RGBA)}; border: none; border-radius: 2px; }}"
                f"QProgressBar::chunk {{ background: {ACCENT_HEX}; border-radius: 2px; }}"
            )
            gauge.hide()
            levels.addWidget(gauge, 1)
            self._gauges[speaker] = gauge
        root.addLayout(levels)
        audio.addStretch(1)
        self._toggle = QPushButton("Transcript", self)
        self._toggle.setCheckable(True)
        self._toggle.setStyleSheet(btn_css + f" QPushButton:checked {{ color: {ACCENT_HEX}; border-color: {ACCENT_HEX}; }}")
        self._toggle.setToolTip("Show or hide the transcript without stopping capture")
        self._toggle.toggled.connect(self._toggle_transcript)
        audio.addWidget(self._toggle)
        self._edit_btn = QPushButton("Edit", self)
        self._edit_btn.setStyleSheet(btn_css)
        self._edit_btn.setToolTip("Draft a mouse edit from the latest spoken request. Review it before sending.")
        self._edit_btn.setEnabled(False)
        self._edit_btn.hide()
        self._edit_btn.clicked.connect(self._draft_edit)
        audio.addWidget(self._edit_btn)
        audio.addWidget(self._ask_btn)
        audio.addWidget(self._clear_btn)
        root.addLayout(audio)
        self._meter.hide()
        self._window = QCheckBox("Window", self)
        self._window.setFont(ui_font(8))
        self._window.setStyleSheet(f"QCheckBox {{ spacing: 3px; color: {TEXT_HEX}; background: transparent; }}")
        self._window.setToolTip("Share the current app with your provider only for questions about visible content.")
        self._window.hide()
        audio.insertWidget(2, self._window)

        self._status = QLabel("", self)
        self._status.setWordWrap(True)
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

    def _toggle_transcript(self, visible: bool) -> None:
        self._transcript.setVisible(visible)
        if visible:
            self._render_transcript()
        self.resized.emit()

    def refresh_status(self) -> None:
        if self._listening or self._checking:
            return
        self._status.setToolTip("")
        url, model = self._get_provider()
        self._status.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: transparent;")
        self._status.setText(stt_status_label(url, model))

    def _choose_devices(self) -> None:
        # Load QtMultimedia only when requested. Re-enumerate after hot-plug.
        from PyQt6.QtMultimedia import QMediaDevices

        menu = QMenu(self)
        choices = {}
        for who, title, devices in (("Other", "Meeting output", QMediaDevices.audioOutputs()),
                                    ("You", "Microphone", QMediaDevices.audioInputs())):
            sub = menu.addMenu(title)
            endpoints = [("", "Windows default")]
            endpoints.extend((bytes(d.id()).decode("utf-8"), d.description()) for d in devices)
            for endpoint, label in endpoints:
                action = sub.addAction(label.replace("&", "&&"))
                action.setCheckable(True)
                action.setChecked(endpoint == self._device_ids[who])
                choices[action] = (who, endpoint, label)
        chosen = menu.exec(self._devices.mapToGlobal(self._devices.rect().bottomLeft()))
        if chosen in choices:
            who, endpoint, label = choices[chosen]
            self._device_ids[who] = endpoint
            self._set_status(f"{who}: {label}")
        menu.deleteLater()

    def _start_capture(self, streaming: bool) -> None:
        assert self._capture is not None
        src = str(self._source.currentData() or "both")
        self._failed_sources.clear()
        self._levels = {who: 0 for who in ("Other", "You")
                        if src == "both" or who == ("Other" if src == "meeting" else "You")}
        self._meter.setFixedWidth(self._meter.fontMetrics().horizontalAdvance("Other 100%   You 100%") + 4)
        self._meter.show()
        self._window.setVisible(not self._checking)
        self._render_levels()
        self._devices.hide()
        self._check.setVisible(self._checking)
        self._devices.setEnabled(False)
        self._check.setEnabled(self._checking)
        self._capture.start(src, streaming=streaming, output_id=self._device_ids["Other"],
                            mic_id=self._device_ids["You"])

    def _render_levels(self) -> None:
        for speaker, gauge in self._gauges.items():
            gauge.setVisible(speaker in self._levels and speaker not in self._failed_sources)
            # Square root scaling keeps quiet speech visible. The text gives the raw percentage.
            gauge.setValue(round(10 * self._levels.get(speaker, 0) ** .5))
        self._meter.setText("  ".join(
            f"{who} {'off' if who in self._failed_sources else str(level) + '%'}"
            for who, level in self._levels.items()
        ))

    def hideEvent(self, event) -> None:
        if self._checking:
            self.stop_listening()
        super().hideEvent(event)

    def _test_audio(self) -> None:
        if self._checking:
            self.stop_listening()
            return
        if self._listening:
            return
        self._checking = True
        self._session = stop = threading.Event()
        self._check.setText("End test")
        self._listen_btn.setEnabled(False)
        self._set_status("Local test for 10 seconds. Speak or play meeting audio.")
        self._capture = VoiceCapture(
            on_utterance=lambda *_: None,
            on_level=lambda who, rms: self._post(stop, "level", who, rms),
            on_error=lambda msg: self._post(stop, "device_error", "", msg),
        )
        self._check_timer.start(10000)
        self._start_capture(False)
        self.resized.emit()

    def _post(self, stop: threading.Event, kind: str, speaker: str, value: object) -> None:
        if not stop.is_set():
            try:
                self._event.emit(stop, kind, speaker, value)
            except RuntimeError:
                stop.set()

    def _on_source_changed(self) -> None:
        if self._checking:
            self.stop_listening()
        elif self._listening:
            self.stop_listening()
            self.start_listening()

    def _auto_changed(self, enabled: bool) -> None:
        if not enabled:
            self.cancel_pending()

    def cancel_pending(self) -> None:
        if self._pending_auto is not None:
            self._pending_auto = None
            self._ask_btn.setText("Ask")

    def toggle_listening(self) -> None:
        if self._listening:
            self.stop_listening()
        else:
            self.start_listening()

    def start_listening(self) -> bool:
        if self._checking:
            self.stop_listening()
        if self._listening:
            return True
        url, model = self._get_provider()
        backend = resolve_stt_backend(url, model)
        if backend is None:
            self._set_status("Save a Gemini, Groq or OpenAI key in Setup to transcribe voice.", error=True)
            return False
        # Capture callbacks and queued Qt deliveries both belong to this Listen cycle.
        stop = threading.Event()
        self._last_final.clear()
        self._session = stop
        self._listening = True

        def post(kind: str, speaker: str, value: object) -> None:
            self._post(stop, kind, speaker, value)

        clips: queue.Queue[tuple[str, bytes]] = queue.Queue(maxsize=MAX_STT_QUEUE)
        worker = threading.Thread(target=self._stt_worker, args=(stop, clips, backend, post),
                                  name="paperduck-stt", daemon=True)

        def enqueue(speaker: str, wav: bytes) -> None:
            if worker.ident is None:
                worker.start()
            try:
                clips.put_nowait((speaker, wav))
            except queue.Full:
                post("error", "", "Transcription is behind. One clip was skipped.")

        self._batch = enqueue
        self._live_enabled = enabled = threading.Event()
        live = None
        if backend[0] == "gemini":
            enabled.set()
            live = GeminiLiveTranscriber(
                backend[2],
                on_interim=lambda who, text: post("interim", who, text),
                on_final=lambda who, text: post("live_final", who, text),
                on_error=lambda msg: post("fallback", "", msg),
            )
            self._watchdog.start()
        self._live_stt = live
        self._capture = VoiceCapture(
            on_utterance=lambda who, wav, dur: post("clip", who, wav),
            on_level=lambda who, rms: post("level", who, rms),
            on_error=lambda msg: post("device_error", "", msg),
            on_pcm=lambda who, pcm: live.feed_pcm(who, pcm) if live and enabled.is_set() else None,
            on_turn_end=lambda who: live.end_turn(who) if live and enabled.is_set() else None,
        )
        self._start_capture(live is not None)
        self._listen_btn.setText("Pause" if not self._edit_btn.isHidden() else "Stop")
        self._listen_btn.setToolTip("Stop audio capture. The transcript remains available until you clear it.")
        self._listen_btn.setStyleSheet(self._btn_live_css)
        self._transcript.setVisible(self._toggle.isChecked())
        self._set_status("Listening (live)..." if live else "Listening...", error=False)
        self.listening_changed.emit(True)
        self.resized.emit()
        return True

    def stop_listening(self) -> None:
        was = self._listening
        checking = self._checking
        self._listening = False
        self._checking = False
        self._check_timer.stop()
        self._watchdog.stop()
        self._clip_fallback = False
        self._live_enabled.clear()
        self._waiting.clear()
        self._early_final.clear()
        self._batch = None
        self._window.setChecked(False)
        self._window.hide()
        self._meter.hide()
        self._meter.clear()
        for gauge in self._gauges.values():
            gauge.hide()
        self._levels.clear()
        self._failed_sources.clear()
        self._check.setText("Test audio")
        self._devices.show()
        self._check.show()
        self._check.setEnabled(True)
        self._devices.setEnabled(True)
        self._listen_btn.setEnabled(True)
        self.cancel_pending()
        if self._session is not None:
            self._session.set()
            self._session = None
        if self._capture is not None:
            self._capture.stop()
            self._capture = None
        self._close_live()
        self._listen_btn.setText("Resume" if self._entries and not self._edit_btn.isHidden() else "Listen")
        self._listen_btn.setToolTip("Listen sends selected audio to your transcription provider.")
        self._listen_btn.setStyleSheet(self._btn_idle_css)
        self.refresh_status()
        if was:
            self.listening_changed.emit(False)
        if was or checking:
            self.resized.emit()

    def _close_live(self) -> None:
        self._live_enabled.clear()
        live, self._live_stt = self._live_stt, None
        if live is not None:
            threading.Thread(target=live.close, name="paperduck-live-close", daemon=True).start()

    def _check_timeout(self) -> None:
        if self._waiting and time.monotonic() - self._waiting[0][2] >= LIVE_TIMEOUT_S:
            self._fallback("No final caption within 12 seconds.")

    def _fallback(self, reason: str) -> None:
        if self._live_stt is None or self._batch is None:
            return
        self._watchdog.stop()
        self._close_live()
        self._set_status("Live unavailable. Using Gemini audio clips.")
        self._clip_fallback = True
        self._status.setToolTip(reason)
        for who, wav, _ in self._waiting:
            self._batch(who, wav)
        self._waiting.clear()
        self._early_final.clear()

    def clear_transcript(self) -> None:
        restart = self._listening
        if restart:
            self.stop_listening()
        self._entries.clear()
        self._listen_btn.setText("Listen")
        self._last_final.clear()
        self._answered_turn_id = 0
        self._turn_updates = 0
        self.cancel_pending()
        self._transcript.clear()
        self._ask_btn.setEnabled(False)
        self._clear_btn.setEnabled(False)
        self._edit_btn.setEnabled(False)
        if restart:
            self.start_listening()
        else:
            self._toggle.setChecked(False)
            self.resized.emit()

    def _emit_interview_ask(self, *, is_update: bool, turn_id: int | None = None) -> bool:
        entries = self._entries
        if turn_id is not None:
            entries = [e for e in entries if e.turn_id <= turn_id]
        if not entries:
            return False
        latest_other = next((e for e in reversed(entries) if e.speaker == "Other"), None)
        if latest_other is not None:
            prompt = format_interview_prompt(entries, is_update=is_update)
            bubble = latest_other_preview(entries)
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
        self.cancel_pending()
        self.ask_requested.emit(bubble, prompt)
        if latest_other is None:
            self._entries.clear()
            self._transcript.clear()
            self._ask_btn.setEnabled(False)
            self._clear_btn.setEnabled(False)
            self._edit_btn.setEnabled(False)
        return True

    def show_edit_action(self, enabled: bool) -> None:
        self._edit_btn.setVisible(enabled)
        self._options.setText("Settings" if enabled else "Interview")
        self._toggle.setChecked(not enabled and bool(self._entries))

    def _draft_edit(self) -> None:
        if not self._entries:
            return
        latest = next((e for e in reversed(self._entries) if e.speaker == "Other"), self._entries[-1])
        self.edit_requested.emit(latest.text)

    def ask_now(self) -> None:
        if self._is_chat_busy():
            self._set_status("Chat is busy. Try Ask again when the reply finishes.")
            return
        self._emit_interview_ask(is_update=False)

    def flush_pending(self) -> bool:
        """Called when AI Chat becomes idle: sends any linked follow-up that arrived mid-answer."""
        if self._pending_auto is None or not self._auto_chk.isChecked() or self._is_chat_busy():
            return False
        turn_id, is_update = self._pending_auto
        self.cancel_pending()
        return self._emit_interview_ask(is_update=is_update, turn_id=turn_id)

    @staticmethod
    def _stt_worker(stop: threading.Event, clips: queue.Queue[tuple[str, bytes]],
                    backend: tuple[str, str, str, str], post: Callable[[str, str, object], None]) -> None:
        while not stop.is_set():
            try:
                speaker, wav = clips.get(timeout=0.3)
            except queue.Empty:
                continue
            if stop.is_set():
                return
            post("status", speaker, f"Transcribing {speaker}...")
            try:
                text = transcribe_wav(wav, backend=backend)
            except ValueError as exc:
                post("error", speaker, f"Voice error ({exc})")
            except Exception:
                logger.exception("STT failed")
                post("error", speaker, "Transcription failed. Check your connection.")
            else:
                if text:
                    post("final", speaker, text)
                else:
                    post("status", speaker, "Listening...")

    def _receive(self, session: threading.Event, kind: str, speaker: str, value: object) -> None:
        if session is not self._session or session.is_set():
            return
        if kind == "device_error":
            who = str(value).partition(":")[0]
            self._failed_sources.update([who] if who in self._levels else self._levels)
            self._render_levels()
            if self._failed_sources.issuperset(self._levels):
                self.stop_listening()
            self._set_status(str(value), error=True)
        elif kind == "level" and isinstance(value, (float, int)):
            level = max(0, min(100, round(100 * value)))
            if self._levels.get(speaker) == level:
                return
            self._levels[speaker] = level
            self._render_levels()
        elif kind == "clip" and isinstance(value, bytes) and self._batch:
            if self._live_stt is None:
                self._batch(speaker, value)
            elif speaker in self._early_final:
                self._early_final.remove(speaker)
            else:
                self._waiting.append((speaker, value, time.monotonic()))
                if len(self._waiting) >= MAX_STT_QUEUE:
                    self._fallback("Live transcription fell behind.")
        elif kind == "fallback":
            self._fallback(str(value))
        elif kind == "live_final":
            if self._live_stt is None:
                return
            for i, (who, _, _) in enumerate(self._waiting):
                if who == speaker:
                    self._waiting.pop(i)
                    break
            else:
                self._early_final.add(speaker)
            self.add_transcript(speaker, str(value))
        elif kind == "final":
            self.add_transcript(speaker, str(value))
        elif kind == "interim":
            if self._live_stt is not None:
                self._on_interim_ui(speaker, str(value))
        else:
            self._set_status(str(value), error=kind == "error")

    def _set_status(self, text: str, *, error: bool = False) -> None:
        style = f"color: {DANGER_HEX if error else TEXT_DIM_HEX}; background: transparent;"
        if self._status.styleSheet() != style:
            self._status.setStyleSheet(style)
        if self._clip_fallback:
            text = f"Gemini clips | {text}"
        self._status.setText(text)

    def _on_interim_ui(self, speaker: str, text: str) -> None:
        if not self._listening:
            return
        preview = text if len(text) <= 72 else "..." + text[-69:]
        self._set_status(f"{speaker}: {preview}", error=False)

    def _render_transcript(self) -> None:
        sb = self._transcript.verticalScrollBar()
        position = sb.value()
        follow = position == sb.maximum()
        self._transcript.setPlainText("\n".join(f"{e.speaker}: {e.text}" for e in self._entries))
        if follow:
            sb.setValue(sb.maximum())
        else:
            sb.setValue(position)

    def add_transcript(self, speaker: str, text: str, *, now: float | None = None) -> bool:
        """Append or link one transcribed chunk and trigger/queue auto-answer when Other asks a question."""
        clean = clean_transcript(text)
        if not clean:
            return False
        now = time.time() if now is None else now
        # A reconnect can replay the last final caption with revised punctuation.
        key = clean.casefold().rstrip(".!?")
        previous, at = self._last_final.get(speaker, ("", 0.0))
        if key == previous and 0 <= now - at <= 1.5:
            return False
        self._last_final[speaker] = (key, now)
        entry, _merged = append_linked_entry(
            self._entries,
            speaker,
            clean,
            now=now,
            max_entries=MAX_TRANSCRIPT_ENTRIES,
            answered_turn_id=self._answered_turn_id,
        )
        if self._toggle.isChecked():
            self._render_transcript()
        if len(self._entries) == 1 and not _merged and self._edit_btn.isHidden():
            self._toggle.setChecked(True)
        self._ask_btn.setEnabled(True)
        self._clear_btn.setEnabled(True)
        self._edit_btn.setEnabled(True)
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
        if not is_update and self._is_chat_busy():
            self.new_question.emit()
        if self._is_chat_busy():
            # Queue the linked update/question so it fires the instant the current fast reply lands
            self._pending_auto = (entry.turn_id, is_update)
            self._ask_btn.setText("Queued")
            return False
        return self._emit_interview_ask(is_update=is_update)

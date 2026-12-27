"""Silent live-meeting voice capture & transcript panel embedded in AI Chat for Interview Mode."""

from __future__ import annotations

import ctypes
import queue
import re
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field, replace

from PyQt6.QtCore import QAbstractNativeEventFilter, QCoreApplication, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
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
    is_constraint,
    latest_other_preview,
    should_auto_answer,
    task_fragment,
    resolve_stt_backend,
    speech_label,
    stt_status_label,
    transcribe_wav,
)
from src.ui.theme import (
    PaperCombo,
    PaperCheckBox,
    ACCENT_HEX,
    DANGER_HEX,
    FONT_FAMILY,
    GLASS_RAISED_RGBA,
    HOVER_RGBA,
    ON_YOLK,
    YOLK,
    OUTLINE_RGBA,
    TEXT_DIM_HEX,
    TEXT_HEX,
    rgba_css,
    ui_font,
)

MAX_TRANSCRIPT_ENTRIES = 30
MAX_STT_QUEUE = 6
LIVE_TIMEOUT_S = 12.0
RETRY_SECONDS = (5, 15, 45)


@dataclass
class _Turn:
    speaker: str
    wav: bytes
    ended: float
    captured_at: float = field(default_factory=time.time)
    text: str | None = None
    latency: float | None = None


class _PowerEvents(QAbstractNativeEventFilter):
    def __init__(self, pause: Callable[[], None]) -> None:
        super().__init__()
        self.pause = pause

    def nativeEventFilter(self, event_type, message):
        if event_type == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            # WM_POWERBROADCAST: suspend, critical resume, user resume, automatic resume.
            if msg.message == 0x218 and msg.wParam in (4, 6, 7, 18):
                self.pause()
        return False, 0


# Direct requests from meeting audio. Mic prompts can be free-form.
_ACTION = re.compile(
    r"^(?:(?:please|now|okay|okey|jadi|so|then|just|can you|could you|would you|let['’]s|"
    r"boleh(?:kah)?(?: (?:awak|anda|kamu|you))?|tolong|sila)[, ]+)*"
    r"(?:click|select|type|enter|fill|replace|rename|change|edit|fix|add|insert|write|implement|"
    r"refactor|update|format|move|drag|open|scroll|highlight|remove|delete|copy|paste|"
    r"save|close|switch|simpan|tutup|klik|pilih|taip|isi|ubah|tukar|betulkan|tambah|tulis|buka|padam|salin|tampal|pindah|seret)\b", re.I,
)


_CORRECTION = re.compile(r"^(?:actually|no[, ]+instead|sorry[, ]+i mean|correction|i mean|maksud saya|bukan[, ]+maksud saya|sebenarnya|silap|sorry[, ]+instead)[, :]+(.+)$", re.I)
_NEXT_STEP = re.compile(r"^(?:and then|then|next|after that|selepas itu|lepas tu terus|lepas tu|lepas itu|kemudian|seterusnya|pastu|dan kemudian|and also)[, :]+(.+)$", re.I)
_CANCEL_OFFER = re.compile(r"(?:cancel that|cancel the request|never mind|nevermind|batalkan(?: itu| semua)?|tak jadi|tak payah|cancel all|stop that|berhenti)[.!?]*", re.I)


class VoiceBar(QWidget):
    """Compact silent voice bar: listens to meeting audio (Other) and/or mic (You), links turns, and asks AI fast."""

    ask_requested = pyqtSignal(str, str)  # (short bubble label, full linked prompt)
    edit_requested = pyqtSignal(str)
    prompt_requested = pyqtSignal(str)
    action_requested = pyqtSignal(str, str)  # reviewed request, scope
    new_question = pyqtSignal()
    keep_answer = pyqtSignal()
    settings_requested = pyqtSignal()
    resized = pyqtSignal()
    listening_changed = pyqtSignal(bool)

    _event = pyqtSignal(object, str, str, object)  # session, event, speaker, value

    def __init__(
        self,
        *,
        get_provider: Callable[[], tuple[str, str]],
        is_chat_busy: Callable[[], bool],
        speech_provider: str = "auto",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_provider = get_provider
        self._is_chat_busy = is_chat_busy
        self._entries: list[TranscriptEntry] = []
        # Linked entries mutate in place. Freeze a bounded copy at the actual question.
        self._focused: list[TranscriptEntry] = []
        self._last_question: tuple[str, float] = ("", 0.)
        self._offer = ""
        self._offer_steps: list[str] = []
        self._offer_speaker = ""
        self._action_running = False
        self._pressed_offer = None
        self._last_final: dict[str, tuple[str, float]] = {}
        self._answered_turn_id: int = 0
        self._turn_updates: int = 0
        self._pending_auto: tuple[int, bool] | None = None  # target turn, linked update
        self._cut: object | None = None
        self._cut_remaining = 0
        self._cut_target: _Turn | None = None
        self._manual_active = False
        self._listening = False
        self._live_stt: GeminiLiveTranscriber | None = None
        self._capture: VoiceCapture | None = None
        self._session: threading.Event | None = None
        self._device_ids = {"Other": "", "You": ""}
        self._power = _PowerEvents(self.power_pause)
        self._media = None
        self._active_ids: dict[str, str] = {}
        self._pinned_mic: str | None = None
        self._device_labels: dict[str, str] = {}
        self._mode = "Idle"
        self._reason = ""
        self._stt_seconds: float | None = None
        self._visible_seconds: float | None = None
        self._complete_seconds: float | None = None
        self._served = ""
        self._levels: dict[str, int] = {}
        self._test_peaks: dict[str, int] = {}
        self._failed_sources: set[str] = set()
        self._checking = False
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.timeout.connect(self._finish_audio_test)
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(500)
        self._watchdog.timeout.connect(self._check_timeout)
        self._waiting: list[_Turn] = []
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.timeout.connect(self._retry_live)
        self._attempt = 0
        self._make_live: Callable[[], GeminiLiveTranscriber] | None = None
        self._route_lock = threading.Lock()
        self._speaking: set[str] = set()
        self._queued_clips = 0
        self._early_final: set[str] = set()
        self._batch: Callable[[_Turn], None] | None = None
        self._clip_fallback = False
        self._event.connect(self._receive)

        self._build_ui()
        self._speech.setCurrentIndex(max(0, self._speech.findData(speech_provider)))
        self._speech.currentIndexChanged.connect(self.refresh_status)
        # Chat refreshes on open and when Setup changes. Hidden panels need no key lookup.

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(7)

        btn_css = (
            f"QPushButton {{ color: {TEXT_HEX}; background: transparent; border: 1px solid transparent;"
            f" border-radius: 6px; padding: 4px 5px; font-family: \"{FONT_FAMILY}\"; font-size: 12px; }}"
            f" QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; }}"
            f" QPushButton:focus {{ border-color: {ACCENT_HEX}; }}"
            f" QPushButton:disabled {{ color: {TEXT_DIM_HEX}; }}"
        )
        self._btn_idle_css = btn_css + (
            f" QPushButton {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {ACCENT_HEX};"
            f" border-color: {ACCENT_HEX}; font-weight: 600; padding: 4px 8px; }}")
        self._btn_live_css = (
            f"QPushButton {{ color: {ON_YOLK}; background: {YOLK}; border: 1px solid {YOLK};"
            f" border-radius: 6px; padding: 4px 9px; font-family: \"{FONT_FAMILY}\"; font-size: 12px; font-weight: 600; }}"
            f" QPushButton:hover {{ border-color: {TEXT_DIM_HEX}; }}"
            f" QPushButton:focus {{ border-color: {TEXT_HEX}; }}"
            f" QPushButton:pressed {{ background: {ON_YOLK}; color: {YOLK}; }}"
        )
        combo_css = (
            f"QComboBox {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};"
            f" border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 4px 6px;"
            f" font-family: \"{FONT_FAMILY}\"; font-size: 12px; }}"
            "QComboBox::drop-down { width: 20px; border: none; } QComboBox::down-arrow { image: none; }"
            f"QComboBox:focus {{ border-color: {ACCENT_HEX}; }}"
            f" QComboBox QAbstractItemView {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX}; }}"
        )

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)

        self._listen_btn = QPushButton("Listen", self)
        self._listen_btn.setToolTip("Listen sends selected audio to your transcription provider.")
        self._listen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._listen_btn.setStyleSheet(self._btn_idle_css)
        self._listen_btn.clicked.connect(self.toggle_listening)
        top.addWidget(self._listen_btn)

        self._source = PaperCombo(self)
        self._source.addItem("Meeting + mic", "both")
        self._source.addItem("Meeting only", "meeting")
        self._source.addItem("Mic only", "mic")
        self._source.setStyleSheet(combo_css)
        self._source.setToolTip("Meeting captures computer audio. Mic captures your voice.")
        self._source.currentIndexChanged.connect(self._on_source_changed)
        top.addWidget(self._source, 1)

        self._auto_chk = PaperCheckBox("Auto reply", self)
        self._auto_chk.setChecked(True)
        self._auto_chk.setFont(ui_font(8.5))
        self._auto_chk.setStyleSheet(f"QCheckBox {{ color: {TEXT_HEX}; spacing: 4px; background: transparent; }}")
        self._auto_chk.setToolTip("Answer questions from meeting audio automatically. Your mic never triggers auto reply.")
        self._auto_chk.toggled.connect(self._auto_changed)
        top.addWidget(self._auto_chk)
        self._options = QPushButton("Interview", self)
        self._options.setStyleSheet(btn_css)
        self._options.setToolTip("Answer style, profile, mock interview and usage")
        self._options.clicked.connect(lambda: self.settings_requested.emit())
        self._more = QPushButton("More", self)
        self._more.setCheckable(True)
        self._more.setStyleSheet(btn_css)
        self._more.setToolTip("Audio settings, interview preferences, transcript tools and stats")
        top.addWidget(self._more)


        self._ask_btn = QPushButton("Answer now", self)
        self._ask_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ask_btn.setStyleSheet(self._btn_live_css +
            f" QPushButton:disabled {{ background: transparent; border-color: {rgba_css(OUTLINE_RGBA)}; color: {TEXT_DIM_HEX}; }}")
        self._ask_btn.setEnabled(False)
        self._ask_btn.setToolTip("Finish the current phrase and answer what was heard so far. Listening continues.")
        self._ask_btn.clicked.connect(self.ask_now)

        self._clear_btn = QPushButton("Clear transcript", self)
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setStyleSheet(btn_css)
        self._clear_btn.setEnabled(False)
        self._clear_btn.setToolTip("Clear the live transcript and queued question. Sent chat messages remain.")
        self._clear_btn.clicked.connect(self.clear_transcript)

        root.addLayout(top)

        audio = QHBoxLayout()
        audio.setContentsMargins(0, 0, 0, 0)
        audio.setSpacing(2)
        self._devices = QPushButton("Devices", self)
        self._devices.setStyleSheet(btn_css)
        self._source.setAccessibleName("Audio source")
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
        self._extra = QWidget(self)
        extras = QVBoxLayout(self._extra)
        extras.setContentsMargins(0, 0, 0, 0)
        extras.setSpacing(4)
        tools = QHBoxLayout()
        tools.setSpacing(3)
        tools.addWidget(self._options)
        self._toggle = QPushButton("Transcript", self)
        self._toggle.setCheckable(True)
        self._toggle.setStyleSheet(btn_css + f" QPushButton:checked {{ color: {ACCENT_HEX}; border-color: {ACCENT_HEX}; }}")
        self._toggle.setToolTip("Show or hide the transcript without stopping capture")
        self._toggle.toggled.connect(self._toggle_transcript)
        self._edit_btn = QPushButton("Edit", self)
        self._edit_btn.setStyleSheet(btn_css)
        self._edit_btn.setToolTip("Draft a mouse edit from the latest spoken request. Review it before sending.")
        self._edit_btn.setEnabled(False)
        self._edit_btn.hide()
        self._edit_btn.clicked.connect(self._draft_edit)
        tools.addWidget(self._edit_btn)
        tools.addWidget(self._clear_btn)
        tools.addStretch(1)
        self._meter.hide()
        self._sharing = QWidget(self)
        share = QHBoxLayout(self._sharing)
        share.setContentsMargins(4, 0, 4, 0)
        share.setSpacing(14)
        label = QLabel("Share")
        label.setStyleSheet(f"color: {TEXT_DIM_HEX};")
        share.addWidget(label)
        self._window = PaperCheckBox("This window", self)
        self._apps = PaperCheckBox("Open apps", self)
        for option in (self._window, self._apps):
            option.setFont(ui_font(9))
            option.setStyleSheet(f"QCheckBox {{ spacing: 5px; color: {TEXT_HEX}; background: transparent; }}")
            share.addWidget(option)
        self._window.setToolTip("Share the current app with your provider only for questions about visible content.")
        self._apps.setToolTip("Use a relevant open app or attached browser tab for this listening session.")
        share.addStretch(1)
        self._sharing.hide()
        root.addWidget(self._sharing)

        self._status = QLabel("", self)
        self._status.setWordWrap(True)
        self._status.setFont(ui_font(8.0))
        self._status.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: transparent;")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setFixedHeight(self._status.fontMetrics().lineSpacing() * 2 + 4)
        status_row = QHBoxLayout()
        self._speech = PaperCombo(self)
        self._speech.setAccessibleName("Transcription provider")
        self._speech.setToolTip("Auto prefers the current provider with a speech key. Gemini offers live captions. "
                                "Other providers transcribe each finished phrase.")
        for name, code in (("Auto speech", "auto"), ("DeepSeek", "deepseek"), ("Gemini", "gemini"),
                           ("Groq", "groq"), ("OpenAI", "openai")):
            self._speech.addItem(name, code)
        self._speech.setStyleSheet(combo_css)
        audio.addWidget(self._speech, 1)
        status_row.addWidget(self._status, 1)
        self._details = QPushButton("Stats", self)
        self._details.setAccessibleName("Audio diagnostics")
        self._details.setToolTip("Local audio diagnostics and last timings")
        self._details.setStyleSheet(btn_css)
        self._details.setCheckable(True)
        self._details.toggled.connect(self._toggle_details)
        status_row.addWidget(self._toggle)
        status_row.addWidget(self._ask_btn)
        tools.addWidget(self._details)
        root.addLayout(status_row)
        extras.addLayout(audio)
        extras.addLayout(tools)
        self._extra.hide()
        self._more.toggled.connect(self._show_more)
        root.addWidget(self._extra)
        self._stats = QLabel(self)
        self._stats.setTextFormat(Qt.TextFormat.PlainText)
        self._stats.setFont(ui_font(8))
        self._stats.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: transparent;")
        self._stats.setMinimumWidth(0)
        self._stats.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._stats.setToolTip("Last caption from speech end. Visible and Done from answer request.")
        self._stats.setFixedHeight(self._stats.fontMetrics().lineSpacing() * 6 + 6)
        self._stats.hide()
        root.addWidget(self._stats)

        self._actions = QWidget(self)
        request = QVBoxLayout(self._actions)
        request.setContentsMargins(0, 0, 0, 2)
        request.setSpacing(4)
        self._heard = QPlainTextEdit(self._actions)
        self._heard.setReadOnly(True)
        self._heard.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._heard.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._heard.setAccessibleName("Spoken request for review")
        self._heard.setFont(ui_font(9.5))
        self._heard.setFixedHeight(self._heard.fontMetrics().lineSpacing() * 2 + 15)
        self._heard.setStyleSheet(
            f"QPlainTextEdit {{ color: {TEXT_HEX}; background: {rgba_css(GLASS_RAISED_RGBA)};"
            " border: none; border-radius: 7px; padding: 1px 4px; }"
        )
        request.addWidget(self._heard)
        actions = QHBoxLayout()
        actions.setSpacing(4)
        request.addLayout(actions)
        self._mode_picker = PaperCombo(self._actions)
        self._mode_picker.setAccessibleName("Action scope")
        self._mode_picker.addItem("Auto · All apps", "auto")
        self._mode_picker.addItem("Window only", "window")
        self._mode_picker.setStyleSheet(combo_css)
        actions.addWidget(self._mode_picker)
        self._running_label = QLabel(self._actions)
        self._running_label.setStyleSheet(f"color: {TEXT_HEX};")
        self._running_label.hide()
        actions.addWidget(self._running_label)
        actions.addStretch()
        self._prompt_btn = QPushButton("Draft", self._actions)
        self._run_btn = QPushButton(self._actions)
        self._dismiss_btn = QPushButton("×", self._actions)
        self._dismiss_btn.setAccessibleName("Dismiss spoken request")
        self._prompt_btn.setToolTip("Put this request in the chat box for review")
        for button in (self._prompt_btn, self._run_btn, self._dismiss_btn):
            button.setStyleSheet(btn_css)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            actions.addWidget(button)
        self._prompt_btn.clicked.connect(lambda: self.prompt_requested.emit(self._offer))
        self._run_btn.pressed.connect(self._remember_offer)
        self._run_btn.clicked.connect(self._run_offer)
        self._dismiss_btn.clicked.connect(self.dismiss_offer)
        self._run_btn.setStyleSheet(self._btn_live_css)
        self._mode_picker.currentIndexChanged.connect(self._render_offer)
        self._render_offer()
        self._actions.hide()
        root.addWidget(self._actions)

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

    def _show_more(self, visible: bool) -> None:
        self._more.setText("Less" if visible else "More")
        self._extra.setVisible(visible)
        if not visible:
            self._details.setChecked(False)
        self.resized.emit()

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
        self._status.setText(stt_status_label(url, model, self._speech.currentData()))

    def _toggle_details(self, show: bool) -> None:
        self._stats.setVisible(show)
        self._render_stats()
        self.resized.emit()

    def answer_stats(self, model: str = "", *, visible: float | None = None,
                     complete: float | None = None) -> None:
        # Only a model identifier and numeric durations enter this view.
        safe_id = re.fullmatch(r"[a-zA-Z0-9._:/-]{1,96}", model)
        self._served = model if safe_id and not model.startswith(("AIza", "sk-", "ghp_")) else ""
        self._visible_seconds = visible
        self._complete_seconds = complete
        self._render_stats()

    def _render_stats(self) -> None:
        if not self._details.isChecked():
            return

        def seconds(value):
            return "-" if value is None else f"{value:.2f}s"

        lines = []
        for who in ("Other", "You"):
            state = "unavailable" if who in self._failed_sources else (
                f"{self._levels[who]}%" if who in self._levels else "off")
            label = self._device_labels.get(who, "Default")
            lines.append(f"{who} {state}  |  {label}")
        lines.extend([
            self._mode + (f"  |  {self._reason}" if self._reason else ""),
            f"Answer  {self._served or '-'}",
            f"Transcription  {seconds(self._stt_seconds)}",
            f"Visible {seconds(self._visible_seconds)}   "
            f"Done {seconds(self._complete_seconds)}",
        ])
        metrics = self._stats.fontMetrics()
        width = max(1, self.width() - 6)
        self._stats.setText("\n".join(metrics.elidedText(line, Qt.TextElideMode.ElideRight, width)
                                        for line in lines))

    def _offer_key(self):
        return self._session, self._offer_speaker, self._offer, self._mode_picker.currentData(), self._action_running

    def _remember_offer(self) -> None:
        self._pressed_offer = self._offer_key()

    def _run_offer(self) -> None:
        # A new final caption may arrive between mouse down and release.
        if self._pressed_offer != self._offer_key():
            self._set_status("Request changed. Review it again.")
            return
        self.action_requested.emit(self._offer, self._mode_picker.currentData())

    def _render_offer(self) -> None:
        window = self._mode_picker.currentData() == "window"
        tip = ("Confirm the current window and use only the mouse and keyboard there." if window else
               "Run the displayed request with normal chat tools across apps. Approval settings stay the same.")
        self._mode_picker.setToolTip(tip)
        if self._action_running:
            self._running_label.setText("Using current window" if window else "Working across apps")
            self._run_btn.setText("Stop cursor" if window else "Stop")
            self._run_btn.setToolTip("Stop this action")
        else:
            self._run_btn.setText("Use cursor" if window else "Run")
            self._run_btn.setToolTip(tip + " Listening will pause.")

    def dismiss_offer(self) -> None:
        self._mode_picker.setEnabled(True)
        self._offer = self._offer_speaker = ""
        self._pressed_offer = None
        self._offer_steps.clear()
        self._heard.clear()
        if not self._action_running and not self._actions.isHidden():
            self._actions.hide()
            self.resized.emit()

    def action_running(self, active: bool) -> None:
        self._action_running = active
        self.dismiss_offer()
        for widget in (self._prompt_btn, self._dismiss_btn, self._mode_picker, self._heard):
            widget.setVisible(not active)
        self._running_label.setVisible(active)
        self._actions.setVisible(active)
        self._speech.setVisible(not active)
        self._source.setEnabled(not active)
        self._listen_btn.setEnabled(not active)
        self._check.setEnabled(not active)
        self._render_offer()
        self.resized.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._render_stats()

    def _inventory(self):
        from PyQt6.QtMultimedia import QMediaDevices

        if self._media is None:
            self._media = QMediaDevices(self)
            self._media.audioOutputsChanged.connect(self._devices_changed)
            self._media.audioInputsChanged.connect(self._devices_changed)
        return {
            who: (bytes(default.id()).decode(), {bytes(d.id()).decode(): d.description() for d in devices})
            for who, default, devices in (
                ("Other", self._media.defaultAudioOutput(), self._media.audioOutputs()),
                ("You", self._media.defaultAudioInput(), self._media.audioInputs()),
            )
        }

    def _selected(self) -> dict[str, str]:
        inventory = self._inventory()
        source = self._source.currentData()
        result = {}
        for who, kind in (("Other", "meeting"), ("You", "mic")):
            if source not in ("both", kind):
                continue
            default, devices = inventory[who]
            endpoint = self._device_ids[who]
            if not endpoint and who == "You":
                # Resolve once, even across Clear, Pause and automatic output changes.
                if self._pinned_mic is None:
                    self._pinned_mic = default if default in devices else ""
                endpoint = self._pinned_mic
            elif not endpoint:
                endpoint = default
            self._device_labels[who] = devices.get(endpoint, "Disconnected")
            result[who] = endpoint if endpoint and endpoint in devices else ""
        return result

    def _devices_changed(self) -> None:
        if not (self._listening or self._checking):
            return
        selected = self._selected()
        # Never enable a previously missing microphone just because a device appeared.
        if not self._active_ids.get("You") and selected.get("You"):
            selected["You"] = ""
        if selected == self._active_ids:
            self._render_stats()
            return
        checking = self._checking
        self.stop_listening()
        if not any(selected.values()):
            self._unavailable(selected)
        elif checking:
            self._set_status("Audio changed. Test again.")
        else:
            self.start_listening(selected=selected)

    def power_pause(self) -> None:
        if self._listening or self._checking:
            self.stop_listening()
            self._set_status("Audio paused for sleep. Check Devices, then listen again.")

    def _choose_devices(self) -> None:
        # Load QtMultimedia only when requested. Re-enumerate after hot-plug.
        from PyQt6.QtMultimedia import QMediaDevices

        menu = QMenu(self)
        choices = {}
        for who, title, devices in (("Other", "Meeting output", QMediaDevices.audioOutputs()),
                                    ("You", "Microphone", QMediaDevices.audioInputs())):
            sub = menu.addMenu(title)
            endpoints = [("", "Pin current Windows default" if who == "You" else "Follow Windows default")]
            endpoints.extend((bytes(d.id()).decode("utf-8"), d.description()) for d in devices)
            for endpoint, label in endpoints:
                action = sub.addAction(label.replace("&", "&&"))
                action.setCheckable(True)
                pinned = self._pinned_mic if who == "You" else ""
                action.setChecked(endpoint == (self._device_ids[who] or pinned))
                choices[action] = (who, endpoint, label)
        chosen = menu.exec(self._devices.mapToGlobal(self._devices.rect().bottomLeft()))
        if chosen in choices:
            who, endpoint, label = choices[chosen]
            self._device_ids[who] = endpoint
            self._failed_sources.discard(who)
            self._device_labels[who] = label
            if who == "You":
                self._pinned_mic = None if endpoint else bytes(QMediaDevices.defaultAudioInput().id()).decode()
            self._render_stats()
            self._set_status(f"{who}: {label}")
        menu.deleteLater()

    def _start_capture(self, streaming: bool, selected: dict[str, str]) -> None:
        assert self._capture is not None
        QCoreApplication.instance().installNativeEventFilter(self._power)
        self._active_ids = selected
        self._failed_sources = {who for who, endpoint in selected.items() if not endpoint}
        self._levels = dict.fromkeys(selected, 0)
        src = "both" if all(selected.values()) and len(selected) == 2 else (
            "meeting" if selected.get("Other") else "mic")
        self._meter.setFixedWidth(self._meter.fontMetrics().horizontalAdvance("Other 100%   You 100%") + 4)
        self._meter.show()
        self._sharing.setVisible(not self._checking)
        self._render_levels()
        self._devices.hide()
        self._check.setVisible(self._checking)
        self._devices.setEnabled(False)
        self._check.setEnabled(self._checking)
        self._speech.hide()
        self._capture.start(src, streaming=streaming, output_id=selected.get("Other", ""),
                            mic_id=selected.get("You", ""))

    def _render_levels(self) -> None:
        self._render_stats()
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

    def _finish_audio_test(self) -> None:
        if not self._checking:
            return
        results = []
        for who in self._levels:
            peak = self._test_peaks.get(who)
            if who in self._failed_sources:
                result = "unavailable"
            elif peak is None:
                result = "no data"
            else:
                result = f"{peak}%" if peak else "quiet"
            results.append(f"{who}: {result}")
        self.stop_listening()
        self._set_status("Test peaks: " + "  |  ".join(results))

    def _test_audio(self) -> None:
        if self._checking:
            self._finish_audio_test()
            return
        if self._listening:
            return
        selected = self._selected()
        if not any(selected.values()):
            self._unavailable(selected)
            return
        self._reason = ""
        self._mode = "Local test"
        self._checking = True
        self._session = stop = threading.Event()
        self._check.setText("End test")
        self._listen_btn.setEnabled(False)
        self._set_status("Local levels only for 10 seconds.")
        self._capture = VoiceCapture(
            on_utterance=lambda *_: None,
            on_level=lambda who, rms: self._post(stop, "level", who, rms),
            on_error=lambda msg: self._post(stop, "device_error", "", msg),
        )
        self._check_timer.start(10000)
        self._start_capture(False, selected)
        if self._failed_sources:
            self._set_status("Source unavailable. End test and check Devices.", error=True)
        self.resized.emit()

    def _post(self, stop: threading.Event, kind: str, speaker: str, value: object) -> None:
        if not stop.is_set():
            try:
                self._event.emit(stop, kind, speaker, value)
            except RuntimeError:
                stop.set()

    def _on_source_changed(self) -> None:
        self.dismiss_offer()
        if self._checking:
            self.stop_listening()
        elif self._listening:
            self.stop_listening()
            self.start_listening()

    def _auto_changed(self, enabled: bool) -> None:
        if not enabled:
            self._pending_auto = None

    def cancel_pending(self) -> None:
        self._pending_auto = None
        self._cut = self._cut_target = None
        self._refresh_answer()

    def _refresh_answer(self) -> None:
        busy = self._cut is not None or self._manual_active
        self._ask_btn.setText("Finishing..." if self._cut else "Answering..." if busy else "Answer now")
        self._ask_btn.setEnabled(not busy and (self._listening or bool(self._entries)))

    def keep_current_answer(self) -> None:
        self._manual_active = True
        self._refresh_answer()

    def answer_finished(self) -> None:
        self._manual_active = False
        self._refresh_answer()

    def toggle_listening(self) -> None:
        if self._listening:
            self.stop_listening()
        else:
            self.start_listening()

    def _unavailable(self, selected: dict[str, str]) -> None:
        self._failed_sources = set(selected)
        self._render_stats()
        self._set_status("Audio unavailable. Reconnect or choose Devices, then retry.", error=True)

    def start_listening(self, *, selected: dict[str, str] | None = None) -> bool:
        if self._action_running:
            return False
        if self._checking:
            self.stop_listening()
        if self._listening:
            return True
        url, model = self._get_provider()
        backend = resolve_stt_backend(url, model, self._speech.currentData())
        if backend is None:
            self._set_status("Speech key missing. Check Setup.", error=True)
            return False
        if selected is None:
            selected = self._selected()
            self._last_final.clear()
        if not any(selected.values()):
            self._unavailable(selected)
            return False
        self.dismiss_offer()
        self._mode = speech_label(backend)
        self._reason = ""
        # Capture callbacks and queued Qt deliveries both belong to this Listen cycle.
        stop = threading.Event()
        self._session = stop
        self._listening = True
        self._refresh_answer()

        def post(kind: str, speaker: str, value: object) -> None:
            self._post(stop, kind, speaker, value)

        clips: queue.Queue[_Turn] = queue.Queue(maxsize=MAX_STT_QUEUE)
        worker = threading.Thread(target=self._stt_worker, args=(stop, clips, backend, post),
                                  name="paperduck-stt", daemon=True)

        def enqueue(turn: _Turn) -> None:
            if worker.ident is None:
                worker.start()
            clips.put_nowait(turn)  # bounded by _waiting, including the in-flight request

        def make_live() -> GeminiLiveTranscriber:
            # Tag queued signals with this exact connection, including across retries.
            live = GeminiLiveTranscriber(
                backend[2],
                on_interim=lambda who, text: post("interim", who, (live, text)),
                on_final=lambda who, text: post("live_final", who, (live, text)),
                on_error=lambda msg: post("fallback", "", (live, msg)),
            )
            return live

        def pcm(who: str, data: bytes) -> None:
            with self._route_lock:
                if stop.is_set():
                    return
                self._speaking.add(who)
                live = self._live_stt
            if live:
                live.feed_pcm(who, data)

        def clip(who: str, wav: bytes, duration: float) -> None:
            with self._route_lock:
                if stop.is_set():
                    return
                if self._queued_clips >= MAX_STT_QUEUE:
                    return
                self._queued_clips += 1
            post("clip", who, _Turn(who, wav, time.monotonic()))

        def end(who: str) -> None:
            with self._route_lock:
                if stop.is_set():
                    return
                self._speaking.discard(who)
                live = self._live_stt
            post("boundary", who, None)
            if live:
                live.end_turn(who)

        self._batch = enqueue
        self._attempt = 0
        self._make_live = make_live if backend[0] == "gemini" else None
        self._live_stt = live = make_live() if self._make_live else None
        if live:
            self._watchdog.start()
        self._capture = VoiceCapture(
            on_utterance=clip,
            on_level=lambda who, rms: post("level", who, rms),
            on_error=lambda msg: post("device_error", "", msg),
            on_pcm=pcm, on_turn_end=end,
        )
        self._start_capture(live is not None, selected)
        self._listen_btn.setText("Pause" if not self._edit_btn.isHidden() else "Stop")
        self._listen_btn.setToolTip("Stop audio capture. The transcript remains available until you clear it.")
        self._listen_btn.setStyleSheet(self._btn_live_css)
        self._transcript.setVisible(self._toggle.isChecked())
        self._set_status(f"Listening · {self._mode}", error=False)
        if self._failed_sources:
            self._set_status("Source unavailable. Pause and check Devices.", error=True)
        self.listening_changed.emit(True)
        self.resized.emit()
        return True

    def stop_listening(self) -> None:
        QCoreApplication.instance().removeNativeEventFilter(self._power)
        was = self._listening
        checking = self._checking
        self._listening = False
        self._checking = False
        self._check_timer.stop()
        self._watchdog.stop()
        self._clip_fallback = False
        self._retry.stop()
        self._make_live = None
        with self._route_lock:
            if self._session is not None:
                self._session.set()
                self._session = None
            self._speaking.clear()
            self._queued_clips = 0
        self._waiting.clear()
        self._early_final.clear()
        self._batch = None
        self._window.setChecked(False)
        self._apps.setChecked(False)
        self._sharing.hide()
        self._meter.hide()
        self._meter.clear()
        for gauge in self._gauges.values():
            gauge.hide()
        self._mode = "Paused"
        self._active_ids.clear()
        self._levels.clear()
        self._test_peaks.clear()
        self._failed_sources.clear()
        self._render_stats()
        self._check.setText("Test audio")
        self._devices.show()
        self._speech.show()
        self._check.show()
        self._check.setEnabled(True)
        self._devices.setEnabled(True)
        self._listen_btn.setEnabled(True)
        self.cancel_pending()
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
        with self._route_lock:
            live, self._live_stt = self._live_stt, None
        if live is not None:
            threading.Thread(target=live.close, name="paperduck-live-close", daemon=True).start()

    def _check_timeout(self) -> None:
        if self._waiting and time.monotonic() - self._waiting[0].ended >= LIVE_TIMEOUT_S:
            self._fallback("Caption timeout")

    def _fallback(self, reason: str) -> None:
        if self._live_stt is None or self._batch is None:
            return
        self._watchdog.stop()
        self._close_live()
        self._clip_fallback = True
        self._mode = "Gemini clips"
        self._reason = reason
        self._render_stats()
        if self._attempt < len(RETRY_SECONDS):
            self._retry.start(RETRY_SECONDS[self._attempt] * 1000)
            self._set_status("Live interrupted. Retrying between turns.")
        else:
            self._set_status("Pause and listen again to retry Live.")
        for turn in self._waiting:
            if turn.text is None:
                self._batch(turn)

    def _retry_live(self) -> None:
        if not self._listening or not self._make_live or not self._clip_fallback:
            return
        with self._route_lock:
            if self._waiting or self._speaking or self._queued_clips:
                self._retry.start(500)
                return
            self._live_stt = self._make_live()
        self._retry.stop()
        self._early_final.clear()
        self._attempt += 1
        self._clip_fallback = False
        self._mode = "Live retry"
        self._render_stats()
        self._watchdog.start()
        self._set_status("Trying Live on the next turn.")

    def _finish_turn(self, turn: _Turn, text: str) -> None:
        turn.text = text
        turn.latency = max(0., time.monotonic() - turn.ended)
        # Separate speaker sockets can finish out of order. Release only a ready prefix.
        while self._waiting and self._waiting[0].text is not None:
            ready = self._waiting.pop(0)
            if ready.text:
                self._stt_seconds = ready.latency
                self._render_stats()
                # Queue delay must not change which phrases form a single request.
                self.add_transcript(ready.speaker, ready.text, now=ready.captured_at)
            if ready is self._cut_target:
                self._answer_snapshot()

    def clear_transcript(self) -> None:
        # Clearing text must not activate a source that came back after a disconnect.
        active = self._active_ids.copy() if self._listening else None
        if active is not None:
            self.stop_listening()
        self.dismiss_offer()
        self._entries.clear()
        self._focused.clear()
        self._last_question = ("", 0.)
        self._stt_seconds = None
        self._reason = ""
        self.answer_stats()
        self._listen_btn.setText("Listen")
        self._last_final.clear()
        self._answered_turn_id = 0
        self._turn_updates = 0
        self.cancel_pending()
        self._transcript.clear()
        self._ask_btn.setEnabled(False)
        self._clear_btn.setEnabled(False)
        self._edit_btn.setEnabled(False)
        if active is not None:
            self.start_listening(selected=active)
        else:
            self._toggle.setChecked(False)
            self.resized.emit()

    def _emit_interview_ask(self, *, is_update: bool, turn_id: int | None = None) -> bool:
        entries = self._focused or self._entries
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
            self.dismiss_offer()
            self._entries.clear()
            self._transcript.clear()
            self._refresh_answer()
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
        latest = self._focused[-1] if self._focused else next(
            (e for e in reversed(self._entries) if e.speaker == "Other"), self._entries[-1])
        self.edit_requested.emit(latest.text)

    def ask_now(self) -> None:
        if self._cut or self._manual_active:
            return
        if self._is_chat_busy():
            self.keep_answer.emit()
            if not self._manual_active:
                self._set_status("Chat is busy. Try again when it finishes.")
            return
        self._pending_auto = None
        self._cut = token = object()
        self._refresh_answer()
        session = self._session
        if self._listening and self._capture and session:
            self._cut_remaining = self._capture.request_flush(
                lambda: self._post(session, "cut", "", token))
            if self._cut_remaining:
                return
        self._wait_for_snapshot()

    def _wait_for_snapshot(self) -> None:
        # Later speech cannot move this boundary or indefinitely delay the answer.
        if self._waiting:
            self._cut_target = self._waiting[-1]
        else:
            self._answer_snapshot()

    def _answer_snapshot(self) -> None:
        self.cancel_pending()
        if self._is_chat_busy():
            self._set_status("Chat is busy. Try again when it finishes.")
        elif not self._emit_interview_ask(is_update=False):
            self._set_status("No speech heard yet.")
        elif self._is_chat_busy():
            self.keep_current_answer()

    def flush_pending(self) -> bool:
        """Called when AI Chat becomes idle: sends any linked follow-up that arrived mid-answer."""
        if self._pending_auto is None or not self._auto_chk.isChecked() or self._is_chat_busy():
            return False
        turn_id, is_update = self._pending_auto
        self.cancel_pending()
        return self._emit_interview_ask(is_update=is_update, turn_id=turn_id)

    @staticmethod
    def _stt_worker(stop: threading.Event, clips: queue.Queue[_Turn],
                    backend: tuple[str, str, str, str], post: Callable[[str, str, object], None]) -> None:
        while not stop.is_set():
            try:
                turn = clips.get(timeout=0.3)
            except queue.Empty:
                continue
            if stop.is_set():
                return
            post("status", turn.speaker, f"Transcribing {turn.speaker}...")
            try:
                text = transcribe_wav(turn.wav, backend=backend, cancel=stop)
            except Exception as exc:
                message = {
                    "bad key": "Speech key rejected. Check Setup.",
                    "rate limited": "Speech rate limit reached. Try again shortly.",
                    "network": "Speech service unreachable. Check your connection.",
                }.get(str(exc), "Transcription failed. Check connection and Setup.")
                post("error", turn.speaker, message)
                text = ""
            post("final", turn.speaker, (turn, text))
            del turn

    def _receive(self, session: threading.Event, kind: str, speaker: str, value: object) -> None:
        if session is not self._session or session.is_set():
            return
        if kind == "cut":
            if value is self._cut:
                self._cut_remaining -= 1
                if not self._cut_remaining:
                    self._wait_for_snapshot()
            return
        if kind in ("fallback", "interim", "live_final"):
            live, value = value
            if live is not self._live_stt:
                return
        if kind == "clip":
            with self._route_lock:
                self._queued_clips -= 1
        if speaker and (speaker not in self._levels or speaker in self._failed_sources) and kind != "final":
            return
        if kind == "device_error":
            who = str(value).partition(":")[0]
            failed = {who} if who in self._levels else set(self._levels)
            selected = self._active_ids.copy()
            for name in failed:
                selected[name] = ""
            # A WASAPI failure can precede the Qt topology notification.
            if "Other" in failed and not self._device_ids["Other"]:
                replacement = self._selected().get("Other")
                if replacement and replacement != self._active_ids.get("Other"):
                    selected["Other"] = replacement
            checking = self._checking
            self.stop_listening()
            if not checking and any(selected.values()):
                self.start_listening(selected=selected)
            else:
                self._failed_sources = {name for name, endpoint in selected.items() if not endpoint}
                self._render_stats()
                self._set_status("Audio disconnected. Check Devices and retry.", error=True)
        elif kind == "level" and isinstance(value, (float, int)):
            level = max(0, min(100, round(100 * value)))
            if self._checking:
                self._test_peaks[speaker] = max(level, self._test_peaks.get(speaker, 0))
            if self._levels.get(speaker) == level:
                return
            self._levels[speaker] = level
            self._render_levels()
        elif kind == "clip" and isinstance(value, _Turn) and self._batch:
            if speaker in self._early_final:
                self._early_final.remove(speaker)
            elif len(self._waiting) >= MAX_STT_QUEUE:
                self._set_status("Transcription is behind. One clip was skipped.", error=True)
            else:
                self._waiting.append(value)
                if self._live_stt is None:
                    self._batch(value)
                elif len(self._waiting) >= MAX_STT_QUEUE:
                    self._fallback("Queue full")
        elif kind == "boundary":
            # VAD may reject a short burst after Live already produced a final.
            self._early_final.discard(speaker)
        elif kind == "fallback":
            reasons = {
                "Live audio queue full.": "Queue full",
                "Live transcription interrupted. Check model access and quota.": "Provider error",
                "Live audio send failed.": "Send failed",
            }
            self._fallback(reasons.get(str(value), "Connection lost"))
        elif kind == "live_final":
            key = clean_transcript(str(value)).casefold().rstrip(".!?")
            previous, at = self._last_final.get(speaker, ("", 0.0))
            self._attempt = 0
            self._mode = "Gemini Live"
            self._reason = ""
            for turn in self._waiting:
                if turn.speaker == speaker and turn.text is None:
                    self._finish_turn(turn, str(value))
                    break
            else:
                # Only discard unsolicited replays here. A queued clip must
                # drain even if add_transcript suppresses its duplicate text.
                if key == previous and 0 <= time.time() - at <= 1.5:
                    return
                self._early_final.add(speaker)
                early = _Turn(speaker, b"", time.monotonic())
                self._waiting.append(early)
                self._finish_turn(early, str(value))
                if len(self._waiting) >= MAX_STT_QUEUE:
                    self._fallback("Queue full")
        elif kind == "final":
            turn, text = value
            self._finish_turn(turn, text)
        elif kind == "interim":
            self._on_interim_ui(speaker, str(value))
        else:
            if kind == "error" and self._cut:
                # Never answer a previous question when the requested clip failed.
                self.cancel_pending()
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

    def _update_offer(self, speaker: str, clean: str, merged: bool, recent: bool) -> None:
        """Edit only the review card. Preserve the verbatim transcript and require a fresh click."""
        if self._offer_speaker == "Cursor edit":
            if _CANCEL_OFFER.fullmatch(clean):
                self.dismiss_offer()
            return  # No live speech may silently change a staged edit.
        linked = recent and self._offer_speaker == speaker and bool(self._offer_steps)
        correction = _CORRECTION.match(clean)
        step = _NEXT_STEP.match(clean)
        if _CANCEL_OFFER.fullmatch(clean):
            if self._offer_speaker == speaker:
                self.dismiss_offer()
            return
        if linked and re.fullmatch(r"(?:undo last step|remove last step|buang langkah terakhir|batal langkah terakhir)[.!?]*", clean, re.I):
            self._offer_steps.pop()
            if not self._offer_steps:
                self.dismiss_offer()
                return
        elif linked and correction and _ACTION.match(correction[1]):
            self._offer_steps[-1] = correction[1]
        elif linked and (merged or (step and _ACTION.match(step[1]))):
            self._offer_steps.append(clean)
        elif speaker == "You" or _ACTION.match(clean):
            self._offer_steps = [clean]
        else:
            if self._offer_speaker == "Other":
                self.dismiss_offer()
            return
        self._show_steps(speaker)

    def review_cursor_edit(self, request: str) -> None:
        """Stage a visible review only. Use cursor still needs a click and target confirmation."""
        if self._action_running or not self._entries or not request:
            return
        self._mode_picker.setCurrentIndex(self._mode_picker.findData("window"))
        self._mode_picker.setEnabled(False)
        self._offer_steps = [request]
        self._show_steps("Cursor edit")

    def _show_steps(self, speaker: str) -> None:
        self._offer_speaker = speaker
        self._offer = " ".join(self._offer_steps)
        count = len(self._offer_steps)
        review = self._offer if count == 1 else "\n".join(
            f"{i}. {phrase}" for i, phrase in enumerate(self._offer_steps, 1))
        self._heard.setPlainText(f"{speaker}: {review}")
        self._heard.setFixedHeight(self._heard.fontMetrics().lineSpacing() * min(4, max(2, count)) + 15)
        self._heard.verticalScrollBar().setValue(self._heard.verticalScrollBar().maximum())
        if not self._actions.isHidden():
            self.resized.emit()
        if self._actions.isHidden():
            self._actions.show()
            self.resized.emit()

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
        entry, merged = append_linked_entry(
            self._entries,
            speaker,
            clean,
            now=now,
            max_entries=MAX_TRANSCRIPT_ENTRIES,
            answered_turn_id=self._answered_turn_id,
        )
        if not self._action_running:
            same_speaker = merged or (len(self._entries) > 1 and self._entries[-2].speaker == speaker)
            self._update_offer(speaker, clean, merged, same_speaker and 0 <= now - at <= 12)
        if self._toggle.isChecked():
            self._render_transcript()
        if len(self._entries) == 1 and not merged and not self._offer and self._edit_btn.isHidden():
            self._toggle.setChecked(True)
        self._refresh_answer()
        self._clear_btn.setEnabled(True)
        self._edit_btn.setEnabled(True)
        if self._listening:
            self._set_status("Listening...", error=False)
        if speaker != "Other":
            return False
        fragment = task_fragment(clean)
        if not fragment:
            return False
        previous = self._focused[-1] if self._focused else None
        same = previous is not None and previous.turn_id == entry.turn_id
        # With Auto off the original question may still be in the merged text.
        # Reclassify only the new words once we already have a complete question.
        full = entry.text[:-len(clean)] + fragment
        action = classify_turn(speaker, fragment if same else full, fragment,
                               already_answered_turn=entry.turn_id == self._answered_turn_id)
        if action == "answer":
            # Replayed finals can arrive after reconnect, beyond the raw 1.5s echo filter.
            last_key, last_at = self._last_question
            if key == last_key and 0 <= now - last_at <= 12:
                return False
            self._last_question = (key, now)
            self._focused = [replace(e) for e in self._entries[-10:]]
            # A second question in the same clip may depend on the first one's inputs.
            # Preserve that setup, even when the new caption just says "that example".
            if same and should_auto_answer(speaker, fragment):
                self._focused[-1].text = previous.text
                self._focused.append(replace(entry, text=fragment))
            else:
                self._focused[-1].text = full
        elif previous and is_constraint(fragment) and 0 <= now - previous.at <= 30:
            if previous.text.casefold().rstrip(".!?").endswith(fragment.casefold().rstrip(".!?")):
                return False
            previous.text = (previous.text + " " + fragment)[:6000]
            previous.at = now
            if fragment != clean:
                action = "context"  # a trailing aside shouldn't start a second reply
        elif action == "update":
            return False
        if self._cut or not self._auto_chk.isChecked():
            return False
        if action == "context":
            return False
        if action == "update" and self._turn_updates >= 1:
            return False  # cap to at most 1 auto-update per turn to avoid cascading spend
        is_update = action == "update"
        if not is_update and not self._manual_active and self._is_chat_busy():
            self.new_question.emit()
        if self._is_chat_busy():
            # Queue the linked update/question so it fires the instant the current fast reply lands
            self._pending_auto = (entry.turn_id, is_update)
            self._set_status("Next question queued.")
            return False
        return self._emit_interview_ask(is_update=is_update)

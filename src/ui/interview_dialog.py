"""Local interview preferences and an isolated, tool-free practice conversation."""
from __future__ import annotations

import threading
import time

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel,
                             QPlainTextEdit, QPushButton, QSpinBox, QTabWidget, QVBoxLayout, QWidget)

from src.tools.ai_assist import AiJob, ask, fit_thinking, load_key
from src.tools.interview import LANGUAGES, LENGTHS, InterviewProfile, practice_messages
from src.ui.chat_widgets import friendly_error
from src.ui.theme import DIALOG_CONTROLS, PaperCombo, ui_font
from src.ui.theme import (ACCENT_HEX, APP_STYLESHEET, TAB_STYLESHEET, FONT_FAMILY, GLASS_RAISED_RGBA,
                          GLASS_RGBA, HOVER_RGBA, OUTLINE_RGBA, TEXT_HEX, TEXT_DIM_HEX, rgba_css)


def _note(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("hint")
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class InterviewDialog(QDialog):
    def __init__(self, chat):
        super().__init__(chat)
        self.chat = chat
        self.setWindowTitle("Interview")
        self.resize(510, 565)
        self.setFont(ui_font(9.5))
        self.setStyleSheet(APP_STYLESHEET + TAB_STYLESHEET + f"""
            QDialog {{ background: {rgba_css(GLASS_RGBA)}; color: {TEXT_HEX}; font-family: "{FONT_FAMILY}"; }}
            QLabel {{ color: {TEXT_HEX}; background: transparent; }}
            QSpinBox, QComboBox, QComboBox QAbstractItemView, QPlainTextEdit, QPushButton {{
                color: {TEXT_HEX}; background: {rgba_css(GLASS_RAISED_RGBA)};
                padding: 6px 9px; border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; }}
            QPushButton:disabled {{ color: {TEXT_DIM_HEX}; }}
            QPlainTextEdit:focus, QPushButton:hover {{ border-color: {ACCENT_HEX}; }}
            QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; }}
        """ + DIALOG_CONTROLS)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 16)
        root.setSpacing(10)
        title = QLabel("Interview")
        title.setObjectName("dialogTitle")
        root.addWidget(title)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs)
        settings = QWidget()
        form = QFormLayout(settings)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)
        self.language = PaperCombo()
        self.language.addItems(list(LANGUAGES))
        self.length = PaperCombo()
        self.length.addItems(list(LENGTHS))
        form.addRow("Reply language", self.language)
        form.addRow("Note length", self.length)
        form.addRow(_note("Live suggestions are text only. Adaptive shows up to three short cues."))
        view = chat._plugin.interview_view
        self.font_size = QSpinBox()
        self.font_size.setRange(9, 16)
        self.font_size.setSuffix(" pt")
        self.font_size.setValue(view.get("pt", 11))
        self.opacity = QSpinBox()
        self.opacity.setRange(75, 100)
        self.opacity.setSuffix("%")
        self.opacity.setValue(view.get("opacity", 100))
        self.font_size.valueChanged.connect(lambda n: chat.set_interview_view("pt", n))
        self.opacity.valueChanged.connect(lambda n: chat.set_interview_view("opacity", n))
        form.addRow("Reading size", self.font_size)
        form.addRow("Window opacity", self.opacity)
        self.resume = QPlainTextEdit()
        self.resume.setPlaceholderText("Paste relevant projects, skills and experience (4,000 characters).")
        self.role = QPlainTextEdit()
        self.role.setPlaceholderText("Paste the job description or practice topic (2,500 characters).")
        form.addRow("Resume", self.resume)
        form.addRow("Target role", self.role)
        form.addRow(_note("Display preferences are saved. Profile notes are sent with voice and practice requests. "
                          "New chat clears them. Answers may quote them in saved chat history."))
        self.tabs.addTab(settings, "Answers")
        practice = QWidget()
        box = QVBoxLayout(practice)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Start a practice interview with your selected chat model. "
                                    "Answer each question, then finish for feedback.")
        box.addWidget(self.log, 2)
        self.response = QPlainTextEdit()
        self.response.setPlaceholderText("Type your answer here.")
        box.addWidget(self.response, 1)
        self.notice = _note("Practice uses your profile. It has no PC tools or chat history.")
        box.addWidget(self.notice)
        buttons = QHBoxLayout()
        self.next = QPushButton("Start practice")
        self.finish = QPushButton("Finish and review")
        self.finish.setEnabled(False)
        self.reset = QPushButton("Reset")
        for button in (self.next, self.finish, self.reset):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        self.next.clicked.connect(lambda: self.request(False))
        self.finish.clicked.connect(lambda: self.request(True))
        self.reset.clicked.connect(self.reset_practice)
        box.addLayout(buttons)
        self.tabs.addTab(practice, "Practice")
        usage = QWidget()
        stats = QVBoxLayout(usage)
        self.stats = _note("")
        stats.addWidget(self.stats)
        stats.addWidget(_note("Voice and practice replies in this chat. First text measures the first non-empty streamed answer chunk. Response time includes the entire reply. "
                              "Estimates exclude transcription, cancelled requests and unpriced models. "
                              "Standard token rates are estimates of paid usage before credits."))
        stats.addStretch()
        self.tabs.addTab(usage, "Usage")
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        close = QPushButton("Done")
        close.setObjectName("done")
        close.clicked.connect(self.accept)
        root.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self.job = None
        self.reset_practice()

    def refresh(self):
        self.stats.setText(self.chat.interview_usage.summary())

    def showEvent(self, event):
        self.refresh()
        self.timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def profile(self):
        return InterviewProfile(self.language.currentText(), self.length.currentText(),
                                self.resume.toPlainText(), self.role.toPlainText())

    def reset_practice(self):
        if self.job is not None:
            self.cancel.set()
            self.job.deleteLater()
            self.job = None
        self.turns = []
        self.question = ""
        self.log.clear()
        self.response.clear()
        self.response.setEnabled(False)
        self.notice.setText("Practice uses your profile and selected chat model. Up to five questions.")
        self.next.setText("Start practice")
        self.next.setEnabled(True)
        self.finish.setEnabled(False)

    def request(self, finish):
        if self.job is not None:
            return
        plugin = self.chat._plugin
        url, model, tier = plugin.base_url, plugin.model, plugin.gemini_tier
        key = load_key(url)
        if not key or not model:
            self.notice.setText("Set up a model and key in AI Chat first.")
            return
        answer = self.response.toPlainText().strip()
        if self.question and not 1 <= len(answer) <= 4000:
            self.notice.setText("Enter an answer of 1 to 4,000 characters before continuing.")
            return
        turns = self.turns + ([(self.question, answer)] if self.question else [])
        messages = practice_messages(self.profile(), turns, finish)
        self.next.setEnabled(False)
        self.response.setEnabled(False)
        self.finish.setEnabled(False)
        self.notice.setText("Preparing feedback..." if finish else "Preparing a question...")
        self.cancel = cancel = threading.Event()
        self.job = job = AiJob(self)
        start = time.monotonic()

        def complete(reply, error):
            if job is not self.job:
                return
            self.job = None
            job.deleteLater()
            if error or reply is None:
                self.notice.setText(friendly_error(error))
                self.next.setEnabled(len(self.turns) < 4)
                self.response.setEnabled(bool(self.question))
                self.finish.setEnabled(bool(self.question))
                return
            self.chat.interview_usage.add(reply, time.monotonic() - start, tier)
            plugin.record(reply.total_tokens)
            if self.question:
                self.log.appendPlainText("You\n" + answer + "\n")
            self.turns = turns
            self.response.clear()
            self.question = "" if finish else reply.text
            label = "Feedback" if finish else f"Question {len(turns) + 1}"
            self.log.appendPlainText(label + "\n" + reply.text + "\n")
            self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())
            self.next.setText("Next question")
            self.next.setEnabled(not finish and len(turns) < 4)
            self.response.setEnabled(not finish)
            self.finish.setEnabled(not finish)
            self.notice.setText("Practice complete. Reset for another round." if finish else
                                "Answer and finish for feedback." if len(turns) == 4 else "Answer in your own words.")
            self.response.setFocus()

        job.finished.connect(complete)
        job.start(lambda: ask(url, key, model, messages, thinking=fit_thinking(url, "low", model),
                              host=None, web=False, google_search=False, cancel=cancel, service_tier=tier))

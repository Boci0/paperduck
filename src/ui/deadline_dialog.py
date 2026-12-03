"""Deadlines dialog: add, finish or delete the dated items behind the pet's Deadlines card.

The list is the same file the `deadlines` AI tool writes, so whichever side changes it, the other sees it on its
next look.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QDate, QDateTime, QTime, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (QDateTimeEdit, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QPushButton, QVBoxLayout)

from src.tools import deadlines
from src.ui.theme import (ACCENT_HEX, APP_STYLESHEET, DANGER_HEX, FONT_FAMILY, GLASS_RAISED_RGBA, GLASS_RGBA,
                          HOVER_RGBA, OUTLINE_RGBA, TEXT_HEX, rgba_css)

EMPTY_NOTE = "Nothing due. Add a date above; the pet reminds you a day ahead and two hours ahead."


class DeadlinesDialog(QDialog):
    """Manage the deadline list; `add_now` puts the cursor straight in the title box."""

    def __init__(self, parent: Any = None, *, add_now: bool = False, path: Path | None = None) -> None:
        super().__init__(parent)
        self._path = path
        self.setWindowTitle("Paperduck - Deadlines")
        self.setMinimumWidth(580)
        self.setStyleSheet(APP_STYLESHEET + f"""
            QDialog {{ background-color: {rgba_css(GLASS_RGBA)}; color: {TEXT_HEX}; font-family: "{FONT_FAMILY}"; }}
            QLabel {{ color: {TEXT_HEX}; background: transparent; }}
            QLineEdit, QDateTimeEdit {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
                border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 5px 8px; }}
            QLineEdit:focus, QDateTimeEdit:focus {{ border-color: {ACCENT_HEX}; }}
            QListWidget {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
                border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 4px; }}
            QListWidget::item {{ padding: 7px 5px; }}
            QListWidget::item:selected {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; }}
            QPushButton {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
                border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 6px 14px; font-weight: 600; }}
            QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; border-color: {ACCENT_HEX}; }}
            QPushButton:disabled {{ color: {rgba_css(OUTLINE_RGBA)}; }}
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        note = QLabel("Dates the pet watches for you: it shows the next one on its card and reminds you a day and "
                      "two hours ahead.")
        note.setWordWrap(True)
        root.addWidget(note)

        form = QHBoxLayout()
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("What is due?")
        self.tag_edit = QLineEdit()
        self.tag_edit.setPlaceholderText("Tag (optional)")
        self.tag_edit.setMaximumWidth(150)
        self.due_edit = QDateTimeEdit()
        self.due_edit.setCalendarPopup(True)
        self.due_edit.setDisplayFormat("dd MMM yyyy  HH:mm")
        self.due_edit.setDateTime(_default_due())
        self.due_edit.setMaximumWidth(190)
        self.add_btn = QPushButton("Add")
        self.add_btn.setDefault(True)
        self.add_btn.clicked.connect(self._add)
        form.addWidget(self.title_edit, 1)
        form.addWidget(self.tag_edit)
        form.addWidget(self.due_edit)
        form.addWidget(self.add_btn)
        root.addLayout(form)
        self.title_edit.returnPressed.connect(self._add)

        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.currentItemChanged.connect(lambda *_: self._arm(""))
        self.list.itemDoubleClicked.connect(lambda _item: self._done())
        root.addWidget(self.list, 1)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        row = QHBoxLayout()
        self.done_btn = QPushButton("Mark Done")
        self.done_btn.clicked.connect(self._done)
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.clicked.connect(self._delete)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        row.addWidget(self.done_btn)
        row.addWidget(self.delete_btn)
        row.addStretch(1)
        row.addWidget(close_btn)
        root.addLayout(row)

        self._armed = ""
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self._refresh_times)
        self._timer.start()
        self.reload()
        if add_now:
            self.title_edit.setFocus()

    @staticmethod
    def _row_text(item: deadlines.Deadline, now: float) -> str:
        title = f"{item.title}{f'  [{item.tag}]' if item.tag else ''}"
        return f"{title}\n{deadlines.human_due(item.due)}  -  {deadlines.human_left(item.left(now))}"

    def _update_footer(self, items: list[deadlines.Deadline], pending: list[deadlines.Deadline]) -> None:
        self.done_btn.setEnabled(bool(pending))
        self.delete_btn.setEnabled(bool(pending))
        if not pending:
            done = len(items) - len(pending)
            self.status.setText(EMPTY_NOTE if not items
                                else f"Nothing due. {done} finished item(s) kept for the count.")

    def reload(self) -> None:
        self.list.clear()
        self._arm("")
        items = deadlines.load(self._path)
        pending = sorted(deadlines.pending(items), key=lambda d: d.due)
        now = time.time()
        for item in pending:
            row = QListWidgetItem(self._row_text(item, now))
            row.setData(Qt.ItemDataRole.UserRole, item.id)
            if item.left(now) < 0:
                row.setForeground(QColor(DANGER_HEX))
            self.list.addItem(row)
        self.status.setText("")
        self._update_footer(items, pending)
        if pending:
            self.list.setCurrentRow(0)

    def _refresh_times(self) -> None:
        """Update the countdowns in place; a full reload would steal the selection and disarm Delete every 30s."""
        items = deadlines.load(self._path)
        pending = sorted(deadlines.pending(items), key=lambda d: d.due)
        rows = [self.list.item(index) for index in range(self.list.count())]
        if [row.data(Qt.ItemDataRole.UserRole) for row in rows] != [item.id for item in pending]:
            self.reload()  # added, finished or deleted elsewhere
            return
        now = time.time()
        for row, item in zip(rows, pending):
            row.setText(self._row_text(item, now))
            row.setForeground(QColor(DANGER_HEX) if item.left(now) < 0 else QBrush())
        self._update_footer(items, pending)

    def _selected(self) -> str:
        item = self.list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""

    def _arm(self, key: str) -> None:
        self._armed = key
        self.delete_btn.setText("Click again to delete" if key else "Delete")

    def _add(self) -> None:
        title = self.title_edit.text().strip()
        if not title:
            self.status.setText("Give the deadline a title first.")
            self.title_edit.setFocus()
            return
        due = self.due_edit.dateTime().toPyDateTime().timestamp()
        try:
            item = deadlines.add(title, due, self.tag_edit.text(), self._path)
        except (ValueError, OSError) as exc:
            self.status.setText(f"Could not add it: {exc}.")
            return
        self.title_edit.clear()
        self.tag_edit.clear()
        self.due_edit.setDateTime(_default_due())
        self.reload()
        self.status.setText(f"Added {item.title!r} for {deadlines.human_due(item.due)}.")
        self.title_edit.setFocus()

    def _done(self) -> None:
        key = self._selected()
        if not key:
            return
        done = deadlines.complete(key, self._path) is not None
        self.reload()
        self.status.setText("Marked done." if done else "That deadline is gone; the list was refreshed.")

    def _delete(self) -> None:
        key = self._selected()
        if not key:
            return
        if self._armed != key:  # first click only arms it
            self._arm(key)
            return
        removed = deadlines.remove(key, self._path) is not None
        self.reload()
        self.status.setText("Deleted." if removed else "That deadline is gone; the list was refreshed.")


def _default_due() -> QDateTime:
    """Tomorrow at 17:00, a reasonable guess for a date the user is about to type."""
    return QDateTime(QDate.currentDate().addDays(1), QTime(17, 0))

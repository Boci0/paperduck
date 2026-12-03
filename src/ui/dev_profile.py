"""Dev Growth profile: the duck's coding level, streak, totals and achievements in one small card."""

from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QProgressBar, QPushButton,
                             QVBoxLayout)

from src.tools.growth import ACHIEVEMENTS, DevGrowthPlugin, progress, title_for
from src.ui.theme import (ACCENT_HEX, APP_STYLESHEET, FONT_FAMILY, GLASS_RAISED_RGBA, GLASS_RGBA, HOVER_RGBA,
                          OUTLINE_RGBA, TEXT_DIM_HEX, TEXT_HEX, rgba_css)


def _hours(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest}m" if rest else f"{hours}h"


class DevProfileDialog(QDialog):
    """Read-only view of the growth plugin's state."""

    def __init__(self, plugin: DevGrowthPlugin, parent: Any = None) -> None:
        super().__init__(parent)
        self._plugin = plugin
        self.setWindowTitle("Paperduck - Dev Growth")
        self.setMinimumWidth(480)
        self.setStyleSheet(APP_STYLESHEET + f"""
            QDialog {{ background-color: {rgba_css(GLASS_RGBA)}; color: {TEXT_HEX}; font-family: "{FONT_FAMILY}"; }}
            QLabel {{ color: {TEXT_HEX}; background: transparent; }}
            QProgressBar {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
                border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; height: 18px; text-align: center; }}
            QProgressBar::chunk {{ background: {ACCENT_HEX}; border-radius: 5px; }}
            QPushButton {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
                border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 6px 14px; font-weight: 600; }}
            QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; border-color: {ACCENT_HEX}; }}
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 16)
        root.setSpacing(12)

        level, into, need = progress(plugin.xp)
        head = QLabel(f"<span style='font-size:22pt; font-weight:700;'>Level {level}</span>"
                      f"<span style='font-size:12pt; color:{TEXT_DIM_HEX};'>&nbsp;&nbsp;{title_for(level)}</span>")
        root.addWidget(head)
        bar = QProgressBar()
        bar.setRange(0, max(1, need))
        bar.setValue(into)
        bar.setFormat(f"{into} / {need} XP to level {level + 1}")
        bar.setTextVisible(True)
        root.addWidget(bar)
        lifetime = QLabel(f"{plugin.xp} XP lifetime  ·  {plugin.day_xp} XP today  ·  {plugin.streak}-day streak")
        lifetime.setStyleSheet(f"color: {TEXT_DIM_HEX};")
        root.addWidget(lifetime)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"color: {rgba_css(OUTLINE_RGBA)};")
        root.addWidget(line)

        grid = QGridLayout()
        grid.setHorizontalSpacing(28)
        grid.setVerticalSpacing(8)
        stats = (
            ("Minutes focused", _hours(plugin.totals.get("focus_minutes", 0))),
            ("Commits", f"{plugin.totals.get('commits', 0)}"),
            ("Tests passed", f"{plugin.totals.get('tests_passed', 0)}"),
            ("Tests failed", f"{plugin.totals.get('tests_failed', 0)}"),
            ("Edits made", f"{plugin.totals.get('edits', 0)}"),
            ("Achievements", f"{len(plugin.achievements)} / {len(ACHIEVEMENTS)}"),
        )
        for index, (label, value) in enumerate(stats):
            row, col = divmod(index, 2)
            name = QLabel(label)
            name.setStyleSheet(f"color: {TEXT_DIM_HEX}; font-size: 9pt;")
            number = QLabel(value)
            number.setStyleSheet("font-size: 12pt; font-weight: 600;")
            grid.addWidget(number, row * 2, col)
            grid.addWidget(name, row * 2 + 1, col)
        root.addLayout(grid)

        line2 = QFrame()
        line2.setFrameShape(QFrame.Shape.HLine)
        line2.setStyleSheet(f"color: {rgba_css(OUTLINE_RGBA)};")
        root.addWidget(line2)
        root.addWidget(QLabel("Achievements"))
        unlocked = set(plugin.achievements)
        for key, label in ACHIEVEMENTS:
            mark = "Unlocked" if key in unlocked else "Locked"
            row = QLabel(f"{label}<span style='color:{TEXT_DIM_HEX};'>&nbsp;&nbsp;{mark}</span>")
            row.setStyleSheet(f"color: {TEXT_HEX if key in unlocked else TEXT_DIM_HEX}; padding: 1px 0;")
            root.addWidget(row)

        note = QLabel("Minutes count while an editor or a web IDE is in front and you are at the keyboard. "
                      "No titles are stored and nothing leaves this PC.")
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {TEXT_DIM_HEX}; font-size: 8.5pt;")
        root.addWidget(note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(close_btn)
        root.addLayout(buttons)

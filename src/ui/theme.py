"""Paper-and-ink UI tokens shared by every Paperduck surface, matched to the origami duck.

Panels are folded paper: rounded corners, a hairline edge, a soft shadow and one dog-eared corner. The scheme
follows the Windows app theme at startup unless Settings > Theme picks light or dark;
`PAPERDUCK_THEME=light|dark` overrides both.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PyQt6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PyQt6.QtWidgets import QCheckBox, QComboBox, QStyle, QStyleOptionButton, QWidget

from src.graphics.palette import DARK, LIGHT, ON_YOLK, YOLK

RGBA = tuple[int, int, int, int]


# Settings > Theme. A file of its own because every module copies these tokens at import, before state.json loads
THEME_FILE = Path.home() / ".paperduck" / "theme.txt"
THEME_CHOICES = {"system": "Match Windows", "light": "Light", "dark": "Dark"}


def saved_theme() -> str:
    try:
        # utf-8-sig: a BOM from Notepad or PowerShell would otherwise make the choice compare as "\ufeffdark"
        choice = THEME_FILE.read_text(encoding="utf-8-sig").strip().lower()
    except OSError:
        return "system"
    return choice if choice in THEME_CHOICES else "system"


def save_theme(choice: str) -> None:
    """Store a Settings > Theme choice; it applies from the next start."""
    if choice not in THEME_CHOICES:
        raise ValueError(f"unknown theme {choice!r}")
    THEME_FILE.parent.mkdir(parents=True, exist_ok=True)
    THEME_FILE.write_text(choice, encoding="utf-8")


def _system_is_light() -> bool:
    forced = os.environ.get("PAPERDUCK_THEME", "").strip().lower() or saved_theme()
    if forced in ("light", "dark"):
        return forced == "light"
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return bool(winreg.QueryValueEx(key, "AppsUseLightTheme")[0])
    except OSError:
        return False


IS_LIGHT: bool = _system_is_light()

# Opaque panels: Qt has no backdrop blur and translucent menus let busy windows bleed through text
COLORS = LIGHT if IS_LIGHT else DARK
GLASS_RGBA: RGBA = QColor(COLORS["paper"]).getRgb()
GLASS_RAISED_RGBA: RGBA = QColor(COLORS["raised"]).getRgb()
OUTLINE_RGBA: RGBA = QColor(COLORS["line"]).getRgb()
BUBBLE_RGBA: RGBA = QColor(COLORS["bubble"]).getRgb()
HAIRLINE_RGBA: RGBA = (36, 33, 24, 32) if IS_LIGHT else (255, 255, 255, 27)
HOVER_RGBA: RGBA = (184, 119, 0, 25) if IS_LIGHT else (255, 203, 83, 29)
FOLD_RGBA: RGBA = (235, 223, 197, 255) if IS_LIGHT else (80, 76, 65, 255)
SHADOW_RGBA: RGBA = (42, 34, 20, 22) if IS_LIGHT else (0, 0, 0, 48)
TEXT_HEX, TEXT_DIM_HEX = COLORS["ink"], COLORS["dim"]
ACCENT_HEX, ON_ACCENT_HEX = COLORS["accent"], COLORS["on-accent"]
DANGER_HEX = COLORS["danger"]
SLEEP_HEX = "#656287" if IS_LIGHT else "#B6B6E2"

FONT_FAMILY: str = "Segoe UI Variable Text" if os.path.exists(r"C:\Windows\Fonts\SegUIVar.ttf") else "Segoe UI"
RADIUS: int = 12  # panel corners
FOLD: int = 12  # dog-ear size on panels
SHADOW: int = 4  # soft shadow margin reserved inside menu widgets
PIXEL: int = 2  # small stroke / gap unit kept for HUD bars and markers


def rgba_css(rgba: RGBA) -> str:
    r, g, b, a = rgba
    return f"rgba({r}, {g}, {b}, {a})"


def qcolor(rgba: RGBA) -> QColor:
    return QColor(*rgba)


def ui_font(point_size: float, *, bold: bool = False) -> QFont:
    font = QFont(FONT_FAMILY)
    font.setPointSizeF(point_size)
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def pet_accent(color: QColor | str) -> QColor:
    """Fold a tool colour into the duck palette, keeping its meaning: vermilion warns, dusk is off, greys dim."""
    c = QColor(color)
    hue = c.hsvHue()
    if c.hsvSaturation() < 40:
        return QColor(TEXT_DIM_HEX)
    if hue < 30:
        return QColor(DANGER_HEX)
    return QColor(SLEEP_HEX if 225 <= hue <= 255 else ACCENT_HEX)


def panel_path(rect: QRectF, radius: float = RADIUS, fold: float = 0.0) -> QPainterPath:
    """Rounded rectangle whose top-right corner is cut on the diagonal when `fold` > 0 (the dog-ear)."""
    path = QPainterPath()
    if fold <= 0:
        path.addRoundedRect(rect, radius, radius)
        return path
    l, t, r, b = rect.left(), rect.top(), rect.right(), rect.bottom()
    path.moveTo(l + radius, t)
    path.lineTo(r - fold, t)
    path.lineTo(r, t + fold)
    path.lineTo(r, b - radius)
    path.arcTo(QRectF(r - 2 * radius, b - 2 * radius, 2 * radius, 2 * radius), 0, -90)
    path.lineTo(l + radius, b)
    path.arcTo(QRectF(l, b - 2 * radius, 2 * radius, 2 * radius), 270, -90)
    path.lineTo(l, t + radius)
    path.arcTo(QRectF(l, t, 2 * radius, 2 * radius), 180, -90)
    path.closeSubpath()
    return path


def paint_panel(painter: QPainter, rect: QRect, fill: QColor | None = None, border: QColor | None = None, *,
                radius: float = RADIUS, fold: bool = True, shadow: int = 0) -> None:
    """Folded-paper panel: soft shadow (inside `shadow` px of margin), rounded body, hairline edge and a dog-eared
    top-right corner."""
    fill = fill or qcolor(GLASS_RGBA)
    border = border or qcolor(OUTLINE_RGBA)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    body = QRectF(rect).adjusted(shadow + 0.5, shadow * 0.5 + 0.5, -shadow - 0.5, -shadow * 1.5 - 0.5)
    if shadow:  # stacked faint layers, offset down: alpha builds toward the panel edge
        c = qcolor(SHADOW_RGBA)
        c.setAlpha(max(1, SHADOW_RGBA[3] // shadow))
        painter.setPen(QPen(c, 0.0))
        painter.setBrush(c)
        painter.setPen(QColor(0, 0, 0, 0))
        for i in range(shadow, 0, -1):
            painter.drawRoundedRect(body.adjusted(-i, -i + 2, i, i + 1), radius + i, radius + i)
    size = min(FOLD, body.width() / 4, body.height() / 3) if fold else 0.0
    path = panel_path(body, min(radius, body.height() / 2, body.width() / 2), size)
    painter.setPen(QPen(border, 1.0))
    painter.setBrush(fill)
    painter.drawPath(path)
    if size:
        r, t = body.right(), body.top()
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(qcolor(FOLD_RGBA))
        painter.drawPolygon(QPolygonF([QPointF(r - size, t), QPointF(r, t + size), QPointF(r - size + 1.5, t + size - 1.5)]))
    painter.restore()


class _PanelFrame(QObject):
    """Paints the paper panel under a translucent QSS widget (menu, tooltip) before it draws its items."""

    def eventFilter(self, obj: QObject | None, event: QEvent | None) -> bool:  # type: ignore[override]
        if isinstance(obj, QWidget) and event is not None and event.type() == QEvent.Type.Paint:
            painter = QPainter(obj)
            paint_panel(painter, obj.rect(), shadow=SHADOW)
            painter.end()
        return False


def install_panel_frame(widget: QWidget) -> None:
    widget.installEventFilter(_PanelFrame(widget))  # owned by the widget: a shared filter dies with its QApplication


class PaperCheckBox(QCheckBox):
    """Paint a check on the theme's solid indicator without depending on icon files."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        box = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.isChecked():
            painter.setPen(QPen(QColor(ON_ACCENT_HEX), 1.7, cap=Qt.PenCapStyle.RoundCap))
            x, y = box.center().x(), box.center().y()
            painter.drawPolyline(QPolygonF([QPointF(x - 3, y), QPointF(x, y + 3), QPointF(x + 4, y - 2)]))
        if self.hasFocus():
            painter.setPen(QPen(QColor(ACCENT_HEX), 1))
            painter.drawRoundedRect(box.adjusted(-1, -1, 1, 1), 3, 3)
        painter.end()


class PaperCombo(QComboBox):
    """Native picker behavior with a small ink chevron on the paper surface."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(TEXT_HEX if self.isEnabled() else TEXT_DIM_HEX), 1.25))
        x, y = self.width() - 12, self.height() / 2
        painter.drawPolyline(QPolygonF([QPointF(x - 3.5, y - 1.5), QPointF(x, y + 2), QPointF(x + 3.5, y - 1.5)]))
        painter.end()


DIALOG_CONTROLS = f"""
QComboBox::drop-down {{ width: 22px; border: none; }}
QComboBox::down-arrow {{ image: none; }}
QPushButton:focus, QComboBox:focus, QSpinBox:focus, QListWidget:focus {{ border-color: {ACCENT_HEX}; }}
QPushButton:disabled {{ color: {TEXT_DIM_HEX}; }}
QPushButton#done {{ background: {YOLK}; color: {ON_YOLK}; padding: 7px 22px;
    border: 2px solid transparent; border-radius: 8px; font-weight: 600; }}
QPushButton#done:hover {{ background: #FFDA80; }}
QPushButton#done:focus {{ border-color: {TEXT_HEX}; }}
QPushButton#done:pressed {{ background: #EDB33C; }}
QLabel#dialogTitle {{ font-size: 19px; font-weight: 600; padding: 2px 0; }}
QLabel#hint {{ color: {TEXT_DIM_HEX}; }}
QListWidget::item {{ padding: 5px 8px; border-radius: 5px; }}
QListWidget::item:selected {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; }}
"""

TAB_STYLESHEET = f"""
QTabWidget::pane {{ border: none; border-top: 1px solid {rgba_css(OUTLINE_RGBA)}; padding: 6px 0; }}
QTabBar::tab {{ color: {TEXT_DIM_HEX}; background: transparent; padding: 9px 13px;
    border-bottom: 2px solid transparent; font-weight: 600; }}
QTabBar::tab:hover {{ color: {TEXT_HEX}; }}
QTabBar::tab:selected {{ color: {TEXT_HEX}; border-bottom-color: {YOLK}; }}
"""

# App-wide: Qt-owned popups and dialogs (tooltips, QInputDialog, combo lists, checkboxes, text selection)
APP_STYLESHEET = f"""
QToolTip {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX}; border: 1px solid {rgba_css(OUTLINE_RGBA)};
    border-radius: 6px; padding: 4px 8px; font-family: "{FONT_FAMILY}"; }}
QInputDialog {{ background: {rgba_css(GLASS_RGBA)}; color: {TEXT_HEX}; font-family: "{FONT_FAMILY}"; }}
QInputDialog QLabel {{ color: {TEXT_HEX}; }}
QInputDialog QLineEdit {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
    border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 6px; padding: 5px 8px; }}
QInputDialog QLineEdit:focus {{ border-color: {ACCENT_HEX}; }}
QInputDialog QPushButton {{ background: transparent; color: {TEXT_HEX}; border: 1px solid {rgba_css(OUTLINE_RGBA)};
    border-radius: 6px; padding: 5px 14px; min-width: 56px; }}
QInputDialog QPushButton:hover {{ background: {rgba_css(HOVER_RGBA)}; color: {ACCENT_HEX}; }}
PaperCombo::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX};
    border: 1px solid {rgba_css(OUTLINE_RGBA)}; outline: none; padding: 4px;
    selection-background-color: {rgba_css(HOVER_RGBA)}; selection-color: {ACCENT_HEX}; }}
QCheckBox::indicator {{ width: 12px; height: 12px; border: 1px solid {rgba_css(OUTLINE_RGBA)}; border-radius: 3px;
    background: {rgba_css(GLASS_RAISED_RGBA)}; }}
QCheckBox::indicator:checked {{ background: {ACCENT_HEX}; border-color: {ACCENT_HEX}; }}
QLineEdit, QPlainTextEdit {{ selection-background-color: {ACCENT_HEX}; selection-color: {ON_ACCENT_HEX}; }}
"""

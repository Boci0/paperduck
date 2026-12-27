"""Cursor-anchored 1-line Quick Command Bar for zero-friction AI prompts."""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QPoint, Qt, pyqtSignal
from PyQt6.QtGui import QCursor, QGuiApplication, QKeyEvent, QMouseEvent, QPainter
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QLineEdit, QWidget

from src.ui.chat_widgets import IconButton
from src.ui.pet_helpers import build_app_icon
from src.ui.theme import (
    ACCENT_HEX,
    HOVER_RGBA,
    GLASS_RAISED_RGBA,
    TEXT_DIM_HEX,
    SHADOW,
    TEXT_HEX,
    paint_panel,
    rgba_css,
    ui_font,
)


class QuickCommandBar(QWidget):
    """Frameless, draggable 1-line prompt bar that opens at the mouse cursor."""

    submitted = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None, *, always_on_top: bool = True) -> None:
        super().__init__(parent)
        self._always_on_top = bool(always_on_top)
        flags = Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
        if self._always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(440)
        self._drag_offset: QPoint | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(SHADOW + 12, SHADOW // 2 + 8, SHADOW + 10, SHADOW * 3 // 2 + 8)
        layout.setSpacing(8)

        mark = QLabel(self)
        mark.setPixmap(build_app_icon().pixmap(28, 28))
        mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(mark)
        self._ctx = QLabel("", self)
        self._ctx.setTextFormat(Qt.TextFormat.PlainText)
        self._ctx.setFont(ui_font(8.5, bold=True))
        self._ctx.setFixedHeight(24)
        self._ctx.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._ctx.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._ctx.setStyleSheet(
            f"color: {ACCENT_HEX}; background: {rgba_css(HOVER_RGBA)}; "
            "border-radius: 6px; padding: 0 8px;"
        )
        self._ctx.hide()
        layout.addWidget(self._ctx, 0, Qt.AlignmentFlag.AlignVCenter)

        self._input = QLineEdit(self)
        self._input.setFont(ui_font(11))
        self._input.setFixedHeight(26)
        self._input.setPlaceholderText("Ask Paperduck")
        self._input.setStyleSheet(
            f"QLineEdit {{ border: none; background: transparent; color: {TEXT_HEX}; padding: 0; }}"
        )
        self._input.returnPressed.connect(self._on_submit)
        self._input.setAccessibleName("Ask Paperduck")
        layout.addWidget(self._input, 1, Qt.AlignmentFlag.AlignVCenter)

        self._submit = IconButton("send", "Send (Enter)", size=28)
        self._submit.clicked.connect(self._on_submit)
        self._hint = QLabel("Enter")
        self._hint.setFont(ui_font(8.5))
        self._hint.setStyleSheet(f"color: {TEXT_DIM_HEX}; background: {rgba_css(GLASS_RAISED_RGBA)};"
                                 "padding: 3px 7px; border-radius: 5px;")
        layout.addWidget(self._hint)
        self._submit.hide()
        layout.addWidget(self._submit)
        self._input.textChanged.connect(self._sync_actions)

        self._close = IconButton("close", "Close (Esc)", size=28)
        self._close.clicked.connect(self.hide)
        layout.addWidget(self._close, 0, Qt.AlignmentFlag.AlignVCenter)

    def _sync_actions(self, text: str) -> None:
        self._hint.setVisible(not text.strip())
        self._submit.setVisible(bool(text.strip()))

    def set_always_on_top(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._always_on_top == enabled:
            return
        self._always_on_top = enabled
        was_visible = self.isVisible()
        flags = Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
        if self._always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        if was_visible:
            self.show()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        paint_panel(p, self.rect(), radius=12, fold=False, shadow=SHADOW)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if (
            event.type() == QEvent.Type.ActivationChange
            and not self.isActiveWindow()
            and self._drag_offset is None
            and QApplication.activePopupWidget() is None
        ):
            self.hide()
        super().changeEvent(event)

    def open_at_cursor(self, context_label: str = "") -> None:
        clean = " ".join((context_label or "").split())
        if clean:
            self._ctx.setText(self._ctx.fontMetrics().elidedText(clean, Qt.TextElideMode.ElideMiddle, 100))
            self._ctx.setToolTip(clean)
            self._ctx.show()
        else:
            self._ctx.clear()
            self._ctx.hide()
        self._input.clear()
        self.adjustSize()

        pos = QCursor.pos()
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            x = max(area.left() + 8, min(pos.x() + 12, area.right() - self.width() - 8))
            y = max(area.top() + 8, min(pos.y() + 14, area.bottom() - self.height() - 8))
            self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self._input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _on_submit(self) -> None:
        text = self._input.text().strip()
        self.hide()
        if text:
            self.submitted.emit(text)

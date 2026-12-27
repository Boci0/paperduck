"""App-wide Windows screen-capture exclusion (WDA_EXCLUDEFROMCAPTURE) for every Paperduck window."""

from __future__ import annotations

import sys
from collections.abc import Callable

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtGui import QGuiApplication, QPlatformSurfaceEvent
from PyQt6.QtWidgets import QApplication, QWidget

from src.tools import computer

_DEFAULT_EXCLUDE = computer.exclude_from_capture
_EXCLUDED = "_paperduckCaptureExcluded"


class CaptureGuard(QObject):
    """Applies WDA_EXCLUDEFROMCAPTURE to all top-level Paperduck windows while active.

    Windows keeps the windows fully visible and interactive on the local monitor while
    omitting them from screen-sharing and screen-capture streams (Google Meet, Microsoft
    Teams, Zoom, OBS, Windows screenshots).
    """

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        apply_fn: Callable[[int, bool], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self._active: bool = False
        self._apply_fn = apply_fn
        self._app: QApplication | None = None

    @property
    def active(self) -> bool:
        return self._active

    def install(self, app: QApplication | None = None) -> CaptureGuard:
        target = app if app is not None else QApplication.instance()
        if isinstance(target, QApplication) and self._app is not target:
            if self._app is not None:
                try:
                    self._app.removeEventFilter(self)
                except RuntimeError:
                    pass
            target.installEventFilter(self)
            self._app = target
        return self

    def uninstall(self) -> None:
        if self._app is not None:
            try:
                self._app.removeEventFilter(self)
            except RuntimeError:
                pass
            self._app = None

    def _can_apply(self) -> bool:
        if self._apply_fn is not None or computer.exclude_from_capture is not _DEFAULT_EXCLUDE:
            return True
        return sys.platform == "win32" and QGuiApplication.platformName() in ("windows", "")

    def apply_to(self, widget: QWidget, on: bool | None = None) -> bool:
        """Set or clear capture exclusion on a single created top-level widget."""
        if not self._can_apply():
            return False
        flag = self._active if on is None else bool(on)
        try:
            if not widget.isWindow() or not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
                return False
            hwnd = int(widget.winId())
        except RuntimeError:
            return False
        if not hwnd:
            return False
        fn = self._apply_fn if self._apply_fn is not None else computer.exclude_from_capture
        try:
            if not fn(hwnd, flag):
                return False
            widget.setProperty(_EXCLUDED, flag)
            return True
        except (OSError, RuntimeError):
            return False

    def sync_all(self) -> bool:
        """Update visible windows. Touching a hidden popup can leave its native border on the desktop."""
        app = self._app if self._app is not None else QApplication.instance()
        if not isinstance(app, QApplication):
            return not self._active
        attempted = 0
        succeeded = 0
        for widget in app.topLevelWidgets():
            if not widget.isWindow() or not widget.isVisible() or not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
                continue
            if not self._active and not widget.property(_EXCLUDED):
                continue
            attempted += 1
            if self.apply_to(widget, self._active):
                succeeded += 1
        if not self._active or attempted == 0:
            return True
        return succeeded > 0

    def set_active(self, active: bool) -> bool:
        """Enable or disable capture exclusion across all top-level Paperduck windows."""
        self._active = bool(active)
        if self._active and self._app is None:
            self.install()
        return self.sync_all()

    def eventFilter(self, obj: QObject | None, event: QEvent | None) -> bool:
        if event is None:
            return False
        etype = event.type()
        if not self._active:
            # Qt reuses hidden combo popups. Clear their old affinity only when shown again.
            if etype == QEvent.Type.Show and isinstance(obj, QWidget) and obj.isWindow() and obj.property(_EXCLUDED):
                self.apply_to(obj, False)
            return False
        if not isinstance(obj, QWidget):
            return False
        if etype in (QEvent.Type.Show, QEvent.Type.WinIdChange):
            if obj.isWindow():
                self.apply_to(obj, True)
        elif etype == QEvent.Type.PlatformSurface and isinstance(event, QPlatformSurfaceEvent):
            if (
                event.surfaceEventType() == QPlatformSurfaceEvent.SurfaceEventType.SurfaceCreated
                and obj.isWindow()
            ):
                self.apply_to(obj, True)
        return False

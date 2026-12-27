"""Frameless translucent folded-paper radial drop wheel for interactive File Forge selection."""

from __future__ import annotations

import ctypes
import math
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PyQt6.QtGui import (
    QColor,
    QCursor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QImage,
    QPainter,
    QPalette,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import QWidget

from src.graphics.duck import Pose, render_pose
from src.ui.sfx import TickSounds
from src.ui.theme import (
    ACCENT_HEX,
    DANGER_HEX,
    GLASS_RAISED_RGBA,
    GLASS_RGBA,
    HOVER_RGBA,
    OUTLINE_RGBA,
    SHADOW,
    SHADOW_RGBA,
    TEXT_DIM_HEX,
    TEXT_HEX,
    paint_panel,
    qcolor,
    ui_font,
)


def _build_hub_sprite_qimage(dpr: float = 1.0) -> QImage:
    """The duck for the 40px hub slot, rendered at device pixels so it stays sharp."""
    image = render_pose(Pose(), max(16, round(40 * dpr)))
    image.setDevicePixelRatio(image.width() / 40)
    return image


def _annular_wedge_polygon(
    cx: float,
    cy: float,
    inner_r: float,
    outer_r: float,
    theta_start: float,
    theta_end: float,
    arc_steps: int = 18,
) -> QPolygonF:
    """Build a clockwise annular sector polygon where theta=0 is 12 o'clock."""
    pts: list[QPointF] = []
    for i in range(arc_steps + 1):
        t = theta_start + (theta_end - theta_start) * (i / arc_steps)
        pts.append(QPointF(cx + outer_r * math.sin(t), cy - outer_r * math.cos(t)))
    for i in range(arc_steps, -1, -1):
        t = theta_start + (theta_end - theta_start) * (i / arc_steps)
        pts.append(QPointF(cx + inner_r * math.sin(t), cy - inner_r * math.cos(t)))
    return QPolygonF(pts)


def _ease_out_back(t: float) -> float:
    c1 = 1.70158
    return 1.0 + (c1 + 1.0) * (t - 1.0) ** 3 + c1 * (t - 1.0) ** 2


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else 1.0 if v > 1.0 else v


class RadialDropWheel(QWidget):
    """Context-aware radial wheel spawned when hovering files over Paperduck."""

    WHEEL_WIDTH: int = 300
    WHEEL_HEIGHT: int = 316
    CENTER_X: float = 150.0
    CENTER_Y: float = 170.0
    INNER_RADIUS: float = 40.0
    OUTER_RADIUS: float = 122.0
    HOVER_OUTER_RADIUS: float = 131.0
    HIT_OUTER_RADIUS: float = 146.0
    GAP_RADIANS: float = 0.042
    HUB_LABEL: str = "Skip"
    OPEN_ANIM_MS: int = 260
    SLICE_STAGGER: float = 0.35  # share of the open animation spent staggering slices

    def __init__(
        self,
        *,
        on_option_dropped: Callable[[list[Path | str], Any], None],
        on_cancelled: Callable[[], None] | None = None,
        always_on_top: bool = True,
        enable_watchdog: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_option_dropped = on_option_dropped
        self._on_cancelled = on_cancelled
        self._always_on_top = always_on_top

        if enable_watchdog is None:
            enable_watchdog = os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        self._enable_watchdog = bool(enable_watchdog)

        # Kept as the caller gave them (often raw strings): building thousands of Paths stalls summon
        self._paths: list[Path | str] = []
        self._options: list[Any] = []
        self._hovered_index: int = -1
        self._ticks = TickSounds(self)

        # Precomputed per-open geometry caches (zero trig inside paintEvent)
        self._normal_polys: list[QPolygonF] = []
        self._hover_polys: list[QPolygonF] = []
        self._label_centers: list[QPointF] = []
        self._hub_sprite: QImage = _build_hub_sprite_qimage()

        # Open animation: linear 0..1 time, eased in paintEvent (pop, spin-in, staggered slices)
        self._open_t: float = 1.0
        self._open_anim = QVariantAnimation(self)
        self._open_anim.setStartValue(0.0)
        self._open_anim.setEndValue(1.0)
        self._open_anim.setDuration(self.OPEN_ANIM_MS)
        self._open_anim.valueChanged.connect(self._on_open_anim_value)

        self._drag_image: int | None = None  # the SysDragImage window the wheel last slotted under
        self._watchdog_timer = QTimer(self)
        self._watchdog_timer.setInterval(80)
        self._watchdog_timer.timeout.connect(self._on_watchdog_tick)

        self._configure_window()

    def _configure_window(self) -> None:
        self.setWindowTitle("Paperduck Drop Wheel")
        self.setFixedSize(self.WHEEL_WIDTH, self.WHEEL_HEIGHT)
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setAcceptDrops(True)

        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor(0, 0, 0, 0))
        self.setPalette(pal)

    @property
    def options(self) -> tuple[Any, ...]:
        return tuple(self._options)

    @property
    def hovered_index(self) -> int:
        return self._hovered_index

    def selected_option(self) -> Any | None:
        if 0 <= self._hovered_index < len(self._options):
            return self._options[self._hovered_index]
        return None

    def slice_center_point(self, index: int) -> QPoint:
        """Return widget-local integer point at the center of slice `index`."""
        if 0 <= index < len(self._label_centers):
            pt = self._label_centers[index]
            return QPoint(int(round(pt.x())), int(round(pt.y())))
        return QPoint(int(self.CENTER_X), int(self.CENTER_Y))

    def hub_center_point(self) -> QPoint:
        return QPoint(int(self.CENTER_X), int(self.CENTER_Y))

    def open_for_paths(
        self,
        paths: Sequence[Path | str],
        options: Sequence[Any],
        *,
        window_top_left: QPoint,
        initial_global_cursor: QPoint | None = None,
    ) -> None:
        """Precompute slice polygons, position wheel on screen, and show immediately."""
        self._paths = list(paths)
        self._options = list(options)
        self._hovered_index = -1
        self._rebuild_geometry_cache()
        # Audio device wakes during the open animation, before the first hover; deferred because
        # resuming the stream blocks ~20ms and the wheel should appear first
        self._ticks.wake(defer=True)

        self.move(window_top_left)
        if initial_global_cursor is not None:
            local = initial_global_cursor - window_top_left
            self._hovered_index = self.hit_test_option_index(QPointF(local))

        self._open_anim.stop()
        self._open_t = 0.0  # before show: the first frame on screen must be the start of the pop-in
        self.show()
        self.raise_()
        self.restack_topmost()
        self._open_anim.start()
        self.update()
        if self._enable_watchdog:
            self._watchdog_timer.start()

    def _on_open_anim_value(self, value: object) -> None:
        self._open_t = float(value)  # type: ignore[arg-type]
        self.update()

    def _slice_opacity(self, index: int) -> float:
        n = max(1, len(self._options))
        start = self.SLICE_STAGGER * index / n
        return _clamp01((self._open_t - start) / (1.0 - self.SLICE_STAGGER))

    def dismiss(self) -> None:
        self._open_anim.stop()
        self._watchdog_timer.stop()
        self._ticks.sleep()
        self._hovered_index = -1
        if self.isVisible():
            # Windows keeps a hidden layered window's last frame and flashes it on the next show (the wheel
            # appeared, vanished and popped in again), so leave an empty frame behind
            self._open_t = 0.0
            self.repaint()
            self.hide()
        self._open_t = 1.0

    def _rebuild_geometry_cache(self) -> None:
        self._normal_polys.clear()
        self._hover_polys.clear()
        self._label_centers.clear()

        n = len(self._options)
        if n == 0:
            return

        step = (2.0 * math.pi) / n
        half_gap = min(self.GAP_RADIANS * 0.5, step * 0.12)
        mid_r = (self.INNER_RADIUS + self.OUTER_RADIUS) * 0.5 + (9.0 if n >= 8 else 3.0)

        for i in range(n):
            center_theta = i * step
            t0 = center_theta - (step * 0.5) + half_gap
            t1 = center_theta + (step * 0.5) - half_gap
            self._normal_polys.append(
                _annular_wedge_polygon(
                    self.CENTER_X,
                    self.CENTER_Y,
                    self.INNER_RADIUS,
                    self.OUTER_RADIUS,
                    t0,
                    t1,
                )
            )
            self._hover_polys.append(
                _annular_wedge_polygon(
                    self.CENTER_X,
                    self.CENTER_Y,
                    self.INNER_RADIUS - 2.0,
                    self.HOVER_OUTER_RADIUS,
                    t0,
                    t1,
                )
            )
            lx = self.CENTER_X + mid_r * math.sin(center_theta)
            ly = self.CENTER_Y - mid_r * math.cos(center_theta)
            self._label_centers.append(QPointF(lx, ly))

    def hit_test_option_index(self, local_pos: QPointF) -> int:
        """Compute O(1) polar slice index, or -1 if inside neutral hub or outside ring."""
        n = len(self._options)
        if n == 0:
            return -1
        dx = local_pos.x() - self.CENTER_X
        dy = local_pos.y() - self.CENTER_Y
        dist = math.hypot(dx, dy)
        if dist < self.INNER_RADIUS or dist > self.HIT_OUTER_RADIUS:
            return -1

        step = (2.0 * math.pi) / n
        theta = math.atan2(dx, -dy) % (2.0 * math.pi)
        shifted = (theta + (step * 0.5)) % (2.0 * math.pi)
        return int(shifted // step) % n

    def _set_hovered(self, new_idx: int) -> None:
        if new_idx == self._hovered_index:
            return
        self._hovered_index = new_idx
        if new_idx >= 0:
            self._ticks.play(new_idx)
        self.update()

    def update_hover_from_global(self, global_pos: QPoint) -> Any | None:
        local = self.mapFromGlobal(global_pos)
        new_idx = self.hit_test_option_index(QPointF(local))
        self._set_hovered(new_idx)
        return self.selected_option()

    def restack_topmost(self, only_if_changed: bool = False) -> None:
        """Topmost, but directly under the shell's drag image so the dragged item stays visible.
        `only_if_changed` (the 80ms watchdog) restacks only when the drag image appeared, went or changed."""
        if sys.platform != "win32" or not self._always_on_top or not self.isVisible():
            return
        u32 = ctypes.windll.user32
        u32.FindWindowW.restype = ctypes.c_void_p
        u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        drag_image = u32.FindWindowW("SysDragImage", None)
        if only_if_changed and drag_image == self._drag_image:
            return
        self._drag_image = drag_image
        # HWND_TOPMOST = -1; SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
        u32.SetWindowPos(int(self.winId()), drag_image or -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def _on_watchdog_tick(self) -> None:
        if not self.isVisible():
            self._watchdog_timer.stop()
            return
        self.restack_topmost(only_if_changed=True)
        cursor_pos = QCursor.pos()
        if not self.geometry().adjusted(-14, -14, 14, 14).contains(cursor_pos):
            self.dismiss()
            return
        if sys.platform == "win32":
            try:
                u32 = ctypes.windll.user32
                l_down = bool(u32.GetAsyncKeyState(0x01) & 0x8000)
                r_down = bool(u32.GetAsyncKeyState(0x02) & 0x8000)
                if not l_down and not r_down:
                    self.dismiss()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # OLE Drag & Drop Events
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_paths(mime) -> list[Path | str]:
        if mime is None or not mime.hasUrls():
            return []
        # Raw strings, no exists(): per-file Path/stat work stalls big drops, and File Forge
        # converts and filters missing paths on its worker thread. Non-file URLs give "".
        return [f for u in mime.urls() if (f := u.toLocalFile())]

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:
        if event is None:
            return
        # Paths were validated when the wheel opened; re-statting them here stalls big drops
        paths = [] if self._paths else self._extract_paths(event.mimeData())
        if paths or self._paths:
            if paths:
                self._paths = paths
            new_idx = self.hit_test_option_index(event.position())
            self._set_hovered(new_idx)
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent | None) -> None:
        if event is None:
            return
        new_idx = self.hit_test_option_index(event.position())
        self._set_hovered(new_idx)
        event.acceptProposedAction()

    def dragLeaveEvent(self, event: QDragLeaveEvent | None) -> None:
        self.dismiss()
        if event is not None:
            super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent | None) -> None:
        if event is None:
            return
        # Same drag that opened the wheel: reuse its paths instead of re-reading thousands of URLs
        dropped_paths = list(self._paths) or self._extract_paths(event.mimeData())
        self._hovered_index = self.hit_test_option_index(event.position())
        chosen = self.selected_option()
        self.dismiss()

        if chosen is not None and dropped_paths:
            event.acceptProposedAction()
            self._on_option_dropped(dropped_paths, chosen)
            return

        event.acceptProposedAction()
        if self._on_cancelled is not None:
            self._on_cancelled()

    # ------------------------------------------------------------------
    # Painting
    # ------------------------------------------------------------------

    def _header_preview_text(self) -> tuple[str, QColor]:
        if not self._paths:
            return ("Drop to convert", QColor(TEXT_DIM_HEX))
        lead = os.path.basename(self._paths[0])
        if len(lead) > 18:
            lead = f"{lead[:15]}..."
        src_label = f"{len(self._paths)} items" if len(self._paths) > 1 else lead

        chosen = self.selected_option()
        if chosen is None:
            return (f"{src_label}  ·  pick a slice", QColor(TEXT_DIM_HEX))
        return (f"{src_label}  ->  {chosen.preview_suffix}", QColor(TEXT_HEX))

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        # Near-zero alpha hit layer keeps Win32 OLE DragOver contiguous across gaps
        painter.fillRect(
            QRect(4, 4, self.width() - 8, self.height() - 8),
            QColor(18, 16, 30, 4),
        )

        # Header pill with the live "file -> result" preview
        t = self._open_t
        base_opacity = _clamp01(t * 2.0)
        painter.setOpacity(base_opacity)
        header_text, header_color = self._header_preview_text()
        banner = QRectF(18, 6, self.width() - 36, 30)
        paint_panel(painter, banner.toRect(), radius=13, fold=False, shadow=SHADOW)
        if self.selected_option() is not None:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(ACCENT_HEX))
            painter.drawEllipse(QPointF(banner.left() + 18, banner.top() + 13), 3, 3)
        painter.setFont(ui_font(8.5, bold=True))
        painter.setPen(header_color)
        header_text = painter.fontMetrics().elidedText(header_text, Qt.TextElideMode.ElideMiddle, int(banner.width()) - 48)
        painter.drawText(banner.adjusted(0, 0, 0, -SHADOW), Qt.AlignmentFlag.AlignCenter, header_text)

        # Frosted ring backdrop, popped and spun in by the open animation
        center = QPointF(self.CENTER_X, self.CENTER_Y)
        scale = 0.6 + 0.4 * _ease_out_back(t)
        painter.save()
        painter.translate(center)
        painter.rotate(-24.0 * (1.0 - t) ** 3)
        painter.scale(scale, scale)
        painter.translate(-center)
        halo_r = self.OUTER_RADIUS + 6.0
        painter.setPen(Qt.PenStyle.NoPen)
        for i in range(SHADOW, 0, -1):  # soft paper shadow, offset down
            painter.setBrush(QColor(*SHADOW_RGBA[:3], max(1, SHADOW_RGBA[3] // SHADOW)))
            painter.drawEllipse(QPointF(center.x(), center.y() + 2), halo_r + i, halo_r + i)
        disc = QRadialGradient(QPointF(center.x(), center.y() - halo_r * 0.5), halo_r * 1.6)
        disc.setColorAt(0, qcolor(GLASS_RGBA).lighter(106))
        disc.setColorAt(1, qcolor(GLASS_RGBA))
        painter.setPen(QPen(qcolor(OUTLINE_RGBA), 1.0))
        painter.setBrush(disc)
        painter.drawEllipse(center, halo_r, halo_r)

        for idx, opt in enumerate(self._options):
            painter.setOpacity(base_opacity * self._slice_opacity(idx))
            is_hot = idx == self._hovered_index
            poly = self._hover_polys[idx] if is_hot else self._normal_polys[idx]
            if is_hot:
                painter.setBrush(qcolor(GLASS_RAISED_RGBA))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawPolygon(poly)
                painter.setBrush(qcolor(HOVER_RGBA))
                painter.setPen(QPen(QColor(ACCENT_HEX), 1.5, join=Qt.PenJoinStyle.RoundJoin))
            else:
                painter.setBrush(qcolor(GLASS_RAISED_RGBA))
                painter.setPen(Qt.PenStyle.NoPen)
            painter.drawPolygon(poly)

        # Center cancel hub
        painter.setOpacity(base_opacity)
        hub_r = self.INNER_RADIUS - 5.0
        hub_is_neutral = self._hovered_index < 0
        painter.setBrush(qcolor(GLASS_RGBA))
        painter.setPen(QPen(QColor(DANGER_HEX), 1.4) if hub_is_neutral else QPen(qcolor(OUTLINE_RGBA), 1.0))
        painter.drawEllipse(center, hub_r, hub_r)

        # The duck, pre-rendered at 3x and smooth-scaled into its slot
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        sprite_rect = QRect(int(self.CENTER_X) - 20, int(self.CENTER_Y) - 31, 40, 40)
        dpr = self.devicePixelRatioF() or 1.0
        if self._hub_sprite.width() != max(16, round(40 * dpr)):
            self._hub_sprite = _build_hub_sprite_qimage(dpr)
        painter.drawImage(sprite_rect, self._hub_sprite)

        sub_font = ui_font(7.5)
        painter.setFont(sub_font)
        painter.setPen(QColor(DANGER_HEX) if hub_is_neutral else QColor(TEXT_DIM_HEX))
        painter.drawText(
            QRect(int(self.CENTER_X) - 28, int(self.CENTER_Y) + 9, 56, 13),
            Qt.AlignmentFlag.AlignCenter,
            self.HUB_LABEL,
        )

        label_font = ui_font(9.0, bold=True)
        for idx, opt in enumerate(self._options):
            painter.setOpacity(base_opacity * self._slice_opacity(idx))
            is_hot = idx == self._hovered_index
            pt = self._label_centers[idx]
            box = QRectF(pt.x() - 34.0, pt.y() - 14.0, 68.0, 28.0)

            painter.setFont(label_font)
            painter.setPen(QColor(ACCENT_HEX) if is_hot else QColor(TEXT_HEX))
            painter.drawText(
                QRectF(box.left(), box.top(), box.width(), 15.0),
                Qt.AlignmentFlag.AlignCenter,
                painter.fontMetrics().elidedText(opt.label, Qt.TextElideMode.ElideRight, 54 if len(self._options) >= 9 else 66),
            )

            painter.setFont(sub_font)
            painter.setPen(QColor(TEXT_HEX if is_hot else TEXT_DIM_HEX))
            painter.drawText(
                QRectF(box.left(), box.top() + 14.0, box.width(), 13.0),
                Qt.AlignmentFlag.AlignCenter,
                painter.fontMetrics().elidedText(opt.subtitle[:1].upper() + opt.subtitle[1:], Qt.TextElideMode.ElideRight, 48 if len(self._options) >= 9 else 66),
            )

        painter.restore()
        painter.end()

"""Painting of the pet window: the vector duck, HUD, hint card and toasts (mixed into PetWindow)."""

from __future__ import annotations

from collections import OrderedDict

from PyQt6.QtCore import QPointF, QRect, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPen

from src.engine.models import HudData, PetState
from src.graphics.duck import render_pose
from src.ui.theme import (
    HAIRLINE_RGBA,
    SLEEP_HEX,
    TEXT_DIM_HEX,
    TEXT_HEX,
    paint_panel,
    pet_accent,
    qcolor,
    ui_font,
)


def paint_hud(painter: QPainter, r: QRect, hud: HudData, title: str, sleeping: bool = False) -> None:
    """Paint a compact, three-row tool readout in the pet or gallery."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    paint_panel(painter, r)

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    elide = Qt.TextElideMode.ElideRight
    header = r.adjusted(9, 4, -14, 0)
    header.setHeight(16)
    status = "DND" if sleeping else hud.badge_right.strip()
    accent = QColor(SLEEP_HEX) if sleeping else pet_accent(hud.badge_right_color)
    if status:
        painter.setFont(ui_font(7.5, bold=True))
        metrics = painter.fontMetrics()
        status = metrics.elidedText(status if len(status) <= 3 else status.title(), elide, header.width() // 2 - 14)
        width = metrics.horizontalAdvance(status) + 16
        chip = QRectF(header.right() - width + 1, header.top(), width, 16)
        tint = QColor(accent)
        tint.setAlpha(32)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(tint)
        painter.drawRoundedRect(chip, 8, 8)
        painter.setBrush(accent)
        painter.drawEllipse(QPointF(chip.left() + 6, chip.center().y()), 2, 2)
        painter.setPen(accent)
        painter.drawText(chip.adjusted(11, 0, -5, 0), right, status)
        header.setRight(header.right() - width - 5)
    painter.setFont(ui_font(9, bold=True))
    painter.setPen(QColor(TEXT_HEX))
    painter.drawText(header, left, painter.fontMetrics().elidedText(title, elide, header.width()))

    rows = hud.bars[:3]
    painter.setFont(ui_font(7.5))
    metrics = painter.fontMetrics()
    value_width = min(49, max((metrics.horizontalAdvance(b.formatted_value.strip()) for b in rows), default=0))
    label_width = min(46, max((metrics.horizontalAdvance(b.label) for b in rows), default=0))
    space = r.height() - 26 - (14 if hud.detail else 0)
    for idx, bar in enumerate(rows):
        mid = r.top() + 23 + round(space * (idx + .5) / len(rows))
        row = QRect(r.left() + 10, mid - 7, r.width() - 20, 14)
        painter.setPen(QColor(TEXT_DIM_HEX))
        painter.drawText(row, left, metrics.elidedText(bar.label, elide, label_width))
        track = QRectF(row.left() + label_width + 6, mid - 2, row.width() - label_width - value_width - 12, 4)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(HAIRLINE_RGBA))
        painter.drawRoundedRect(track, 2, 2)
        if bar.clamped_value > 0:
            painter.setBrush(pet_accent(bar.color_hex))
            track.setWidth(max(4.0, track.width() * bar.clamped_value / 100.0))
            painter.drawRoundedRect(track, 2, 2)
        painter.setPen(QColor(TEXT_HEX))
        painter.drawText(row, right, metrics.elidedText(bar.formatted_value.strip(), elide, value_width))

    if hud.detail:
        detail = QRect(r.left() + 10, r.bottom() - 15, r.width() - 20, 14)
        painter.setPen(QColor(TEXT_DIM_HEX))
        painter.drawText(detail, left, metrics.elidedText(hud.detail, elide, detail.width()))
    painter.restore()


class PaintMixin:
    """Methods of PetWindow; state and Qt signals live on PetWindow itself."""

    # ------------------------------------------------------------------
    # Painting (Vector Duck + HUD)
    # ------------------------------------------------------------------

    def _current_qimage(self) -> QImage:
        """The current pose rendered at the sprite's device pixel size (sharp at any pet size and DPI)."""
        dpr = self.devicePixelRatioF() or 1.0
        px = max(16, round(self._sprite_rect.width() * dpr))
        # A small duck at 200% and a large duck at 100% can have identical raster sizes
        # but different logical bounds. Retire the old scale before looking up a frame.
        scale = (self._sprite_rect.width(), px)
        if getattr(self, "_sprite_scale_key", scale) != scale:
            self._image_cache.clear()
        self._sprite_scale_key = scale
        key = (self._anim.active_clip_name, self._anim.frame_index, self._anim.facing_left, px)
        cached = self._image_cache.get(key)
        if cached is None:
            limit = min(96, max(1, (12 * 1024 * 1024) // (4 * px * px)))
            if len(self._image_cache) >= limit:
                if isinstance(self._image_cache, OrderedDict):
                    self._image_cache.popitem(last=False)
                else:
                    self._image_cache.pop(next(iter(self._image_cache)))
            cached = render_pose(self._anim.current_frame(), px, mirrored=self._anim.facing_left)
            cached.setDevicePixelRatio(px / self._sprite_rect.width())
            self._image_cache[key] = cached
        elif isinstance(self._image_cache, OrderedDict):
            self._image_cache.move_to_end(key)
        return cached

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)

        # Rendered at device pixels already, so this is a 1:1 blit
        if _event.rect().intersects(self._sprite_rect):
            painter.drawImage(self._sprite_rect.topLeft(), self._current_qimage())
        errands = self._errands()
        if errands is not None and errands.errands:
            self._paint_errand_tag(painter, len(errands.errands))
        if getattr(self, "remote", None) is not None and self.remote.screen_watched:
            self._paint_watch_badge(painter)

        if self._hint is not None:
            if _event.rect().intersects(self._hint_rect):
                self._paint_hint(painter)
        elif self._is_hud_visible() and _event.rect().intersects(self._hud_rect):
            self._paint_hud(painter)

        if self._toast_steps > 0 and self._toast_text:
            self._paint_toast(painter)

        painter.end()

    def _paint_hud(self, painter: QPainter) -> None:
        """Folded-paper card matching PetContextMenu: dog-eared panel, rounded bar tracks, Segoe UI text."""
        r = self._hud_rect
        hud = self._state_machine.get_hud_data()
        sleeping = self._state_machine.state == PetState.SLEEPING
        plugin = self._state_machine.active_plugin
        title = plugin.display_name if plugin is not None else hud.badge_left

        # The whole translucent window can need repainting for a single wing beat.
        # Keep just the last readout, keyed by its immutable data and actual raster scale.
        dpr = self.devicePixelRatioF() or 1.0
        key = (hud, title, sleeping, dpr, r.width(), r.height())
        if getattr(self, "_hud_key", None) != key:
            image = QImage(round(r.width() * dpr), round(r.height() * dpr), QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(dpr)
            image.fill(0)
            with QPainter(image) as layer:
                paint_hud(layer, QRect(0, 0, r.width(), r.height()), hud, title, sleeping)
            self._hud_image, self._hud_key = image, key
        painter.drawImage(r.topLeft(), self._hud_image)

    def _paint_hint(self, painter: QPainter) -> None:
        """Hint card in the HUD style: the suggestion plus a dim how-to line."""
        r = self._hint_rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        paint_panel(painter, r)
        center = Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter
        painter.setFont(ui_font(8.5, bold=True))
        painter.setPen(QColor(TEXT_HEX))
        headline = painter.fontMetrics().elidedText(self._hint.text, Qt.TextElideMode.ElideRight, r.width() - 18)
        painter.drawText(QRect(r.left() + 8, r.top() + 5, r.width() - 16, 16), center, headline)
        painter.setFont(ui_font(6.5))
        painter.setPen(QColor(TEXT_DIM_HEX))
        detail = (self._hint.data if self._hint.rule == "tip" or self._hint.rule.startswith("errand")
                  else "Click to run   Right-click to mute")
        painter.drawText(QRect(r.left() + 8, r.top() + 22, r.width() - 16, 12), center,
                         painter.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideRight, r.width() - 16))
        painter.restore()

    def _paint_errand_tag(self, painter: QPainter, count: int) -> None:
        """A small folded paper tag on a string at the duck's neck: errands it is carrying (the count)."""
        s = self._sprite_rect
        neck_x = s.left() + (s.width() * 0.36 if self._anim.facing_left else s.width() * 0.64)
        neck = QPointF(neck_x, s.top() + s.height() * 0.5)
        tag = QRectF(neck.x() - 8 + (-10 if self._anim.facing_left else 10), neck.y() + 6, 16, 13)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(TEXT_DIM_HEX), 1))
        painter.drawLine(neck, QPointF(tag.center().x(), tag.top()))
        paint_panel(painter, tag.toRect(), radius=3, fold=False)
        painter.setFont(ui_font(6.5, bold=True))
        painter.setPen(QColor(TEXT_HEX))
        painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, str(count))
        painter.restore()

    def _paint_watch_badge(self, painter: QPainter) -> None:
        """Subtle indicator near the pet while a paired remote session is actively polling the screen."""
        s = self._sprite_rect
        pill = QRect(min(self.width() - 40, s.right() - 34), max(2, s.top() + 2), 36, 13)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        paint_panel(painter, pill, radius=6, fold=False)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#EE7A5C"))
        painter.drawEllipse(QRectF(pill.left() + 4, pill.center().y() - 2.0, 4.5, 4.5))
        painter.setFont(ui_font(6.0, bold=True))
        painter.setPen(QColor(TEXT_HEX))
        painter.drawText(QRect(pill.left() + 9, pill.top(), pill.width() - 11, pill.height()),
                         Qt.AlignmentFlag.AlignCenter, "LIVE")
        painter.restore()

    def _paint_toast(self, painter: QPainter) -> None:
        progress = 1.0 - (self._toast_steps / max(1, self._toast_max_steps))
        rise_px = round(7 * (1 - (1 - progress) ** 3))
        fade = min(1.0, self._toast_steps / 4)
        painter.save()
        painter.setFont(ui_font(7.5, bold=True))
        metrics = painter.fontMetrics()
        text = metrics.elidedText(self._toast_text, Qt.TextElideMode.ElideRight, self.width() - 34)
        pill_w = max(68, metrics.horizontalAdvance(text) + 22)
        pill_h = 19
        pill_x = (self.width() - pill_w) // 2
        min_y = self._hud_rect.bottom() + 2 if self._is_hud_visible() else 4
        pill_y = max(min_y, self._sprite_rect.top() - 22 - rise_px)
        pill = QRect(pill_x, pill_y, pill_w, pill_h)
        painter.setOpacity(fade * fade * (3 - 2 * fade))
        paint_panel(painter, pill, radius=pill_h / 2, fold=False)
        painter.setPen(pet_accent(self._toast_color))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

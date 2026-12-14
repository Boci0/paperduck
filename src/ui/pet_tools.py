"""Multi-tool actions of the pet window: drops, wheels, updates, snips and OCR (mixed into PetWindow)."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from PyQt6.QtCore import QDateTime, QPoint, QProcess, QStandardPaths, QTimer, QUrl
from PyQt6.QtGui import QColor, QCursor, QDesktopServices, QGuiApplication, QImage
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog

from src.engine.models import PetState
from src.ui.ai_tool_host import show_quietly
from src.tools.web_drop import WebImageJob, html_image_src, is_web_image_source, strip_metadata
from src.ui.quick_tools import OcrJob, SnipSession, open_folder_in_background
from src.ui.tool_wheel import WEB_SHORTCUTS, ToolWheel, ToolWheelOption
from src.updater import APP_DIR, FROZEN, FROZEN_EXE, RELEASES_URL, UpdateJob, is_installed


from src.ui.pet_helpers import clamp_position_to_screens


class ToolsMixin:
    """Methods of PetWindow; state and Qt signals live on PetWindow itself."""

    # ------------------------------------------------------------------
    # Interactive Multi-Tool Actions
    # ------------------------------------------------------------------

    def trigger_pet(self) -> None:
        if self._state_machine.state == PetState.SLEEPING:
            self._show_toast("DND...", QColor("#8A9AF2"))
            return
        plugin = self._state_machine.cycle_tool()
        self._anim.play_oneshot("spin")
        self._schedule_next_anim_tick()
        badge = plugin.tool_id.upper()[:6] if plugin is not None else "TOOL"
        self._show_toast(badge, QColor("#73EFF7"))
        self._pin_hud(36)

    def trigger_select_tool(self, tool_id: str) -> None:
        if self._state_machine.select_tool(tool_id):
            self._show_toast(tool_id.upper()[:6], QColor("#73EFF7"))
            self._pin_hud(36)

    @staticmethod
    def _web_drop_source(mime) -> str | QImage | None:
        """The dragged <img>'s URL, else raw image data, else the first http(s)/data: URL."""
        if mime is None:
            return None
        # A linked image (YouTube avatars, thumbnails) drags the page URL first; the <img> is the picture
        src = html_image_src(mime.html()) if mime.hasHtml() else None
        if src is not None:
            return src
        if mime.hasUrls():
            for url in mime.urls():
                text = url.toString()
                if not url.isLocalFile() and is_web_image_source(text):
                    return text
        if mime.hasImage():
            image = mime.imageData()
            if isinstance(image, QImage) and not image.isNull():
                return image
        return None

    @staticmethod
    def _web_drop_dir() -> Path:
        downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        for out_dir in (Path(downloads) / "Paperduck" if downloads else None, Path.home() / ".paperduck" / "drops"):
            if out_dir is None:
                continue
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                return out_dir
            except OSError:
                continue
        return Path.home() / ".paperduck" / "drops"

    def check_for_updates(self, *, install: bool = True) -> None:
        """Ask GitHub for a newer release; `install` also applies it (installed copies only)."""
        job = UpdateJob()
        job.finished.connect(lambda status, tag, j=job, i=install: self._on_update_done(j, status, tag, i))
        if install:  # a slow mirror takes minutes for the 38 MB standalone bundle: show it moving
            job.progress.connect(lambda pct: self._show_toast(f"GET {pct}%", QColor("#8A9AF2")))
        self._update_jobs.append(job)
        job.start(install=install)
        if install:
            self._show_toast("CHECKING", QColor("#8A9AF2"))

    def _on_update_done(self, job: UpdateJob | None, status: str, tag: str, install: bool) -> None:
        if job in self._update_jobs:
            self._update_jobs.remove(job)
        if job is not None:
            job.deleteLater()
        if self._is_shutting_down:
            return
        if status == "installed":
            # A frozen build is only staged: the swap after restart can still fail, and the old build then says so
            self._show_toast("RESTARTING" if FROZEN else "UPDATED", QColor("#38B764"))
            if self._on_notification is not None:
                self._on_notification(f"{'Installing' if FROZEN else 'Updated to'} {tag}, restarting")
            QTimer.singleShot(1500, self.restart)
        elif status == "ready":  # the startup check already downloaded and verified it
            self._show_toast(f"NEW {tag}", QColor("#FFCD75"))
            if self._on_notification is not None:
                self._on_notification(f"Paperduck {tag} is downloaded: Settings > Check for Updates installs it")
        elif status == "available":
            self._show_toast(f"NEW {tag}", QColor("#FFCD75"))
            if self._on_notification is not None:
                self._on_notification(f"Paperduck {tag} is available: Settings > Check for Updates")
            if install and not is_installed():
                QDesktopServices.openUrl(QUrl(RELEASES_URL))  # git checkout: update by hand
        elif install:  # the silent startup check never toasts "up to date" or errors
            # On error `tag` carries the reason; signature failures mean the release was refused
            refused = {"bad signature": "BAD SIG", "unsigned release": "UNSIGNED",
                       "version mismatch": "BAD VERSION"}.get(tag)
            self._show_toast("UP TO DATE" if status == "current" else refused or "UPDATE ERR",
                             QColor("#38B764" if status == "current" else "#E05A47"))
            if refused and self._on_notification is not None:
                self._on_notification(f"Update refused ({tag}): it is not a release signed by the Paperduck key")
            elif status == "error" and tag != "needs installer" and self._on_notification is not None:
                self._on_notification(f"Update failed: {tag}")  # the reason, also in the log (Settings > Copy Log)
            if tag == "needs installer":
                self._show_toast("RUN INSTALLER", QColor("#FFCD75"))
                if self._on_notification is not None:
                    self._on_notification("This update changes libraries: run install.ps1 from the releases page")
                QDesktopServices.openUrl(QUrl(RELEASES_URL))

    def restart(self) -> None:
        self.trigger_quit()  # saves state.json before the new copy loads it
        staged = APP_DIR.with_name(APP_DIR.name + ".new") / FROZEN_EXE
        if FROZEN and staged.is_file():  # the staged build swaps itself in once this process has exited
            QProcess.startDetached(str(staged), ["--finish-update", str(os.getpid())], str(APP_DIR.parent))
        elif FROZEN:
            QProcess.startDetached(sys.executable, [], str(APP_DIR.parent))
        else:
            QProcess.startDetached(sys.executable, ["-m", "src.main"], str(APP_DIR))

    def _start_web_fetch(self, source: str | QImage) -> None:
        job = WebImageJob()
        job.finished.connect(lambda path, err, j=job: self._on_web_fetch_done(j, path, err))
        self._web_jobs.append(job)
        job.start(source, self._web_drop_dir())
        self._anim.play_oneshot("eating")
        self._schedule_next_anim_tick()
        self._show_toast("FETCHING", QColor("#FFCD75"))

    def _on_web_fetch_done(self, job: WebImageJob, path: object, error: str) -> None:
        if job in self._web_jobs:
            self._web_jobs.remove(job)
        job.deleteLater()
        if self._is_shutting_down:
            return
        if not isinstance(path, Path):
            toast = {"not an image": "NOT IMAGE", "too large": "TOO BIG"}.get(error, "WEB ERR")
            self._show_toast(toast, QColor("#EF7D57"))
            return
        self.recent.add(path)
        chat = self.ensure_ai_chat()
        if chat is not None:
            chat.attach_path(path)
        self._show_toast("ATTACHED", QColor("#38B764"))

    def reveal_recent(self, index: int) -> None:
        entries = self.recent.entries()
        if not 0 <= index < len(entries):
            self._show_toast("GONE", QColor("#EF7D57"))
            return
        try:
            # Windows paths cannot contain quotes, so wrapping is safe
            subprocess.Popen(f'explorer /select,"{entries[index][0]}"')
        except OSError:
            self._show_toast("OPEN ERR", QColor("#EF7D57"))

    def _show_drop_folder(self, folder: Path) -> None:
        """Reveal where a drop's output landed, unless that folder is the visible desktop."""
        desktop = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation)
        if desktop and os.path.normcase(str(folder)) == os.path.normcase(str(Path(desktop))):
            return
        open_folder_in_background(folder)

    def open_output_folder(self, folder: Path) -> None:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except OSError:
            self._show_toast("OPEN ERR", QColor("#EF7D57"))

    @staticmethod
    def snips_dir() -> Path:
        pictures = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        return Path(pictures) / "Paperduck" if pictures else Path.home() / ".paperduck" / "snips"

    @property
    def tool_wheel(self) -> ToolWheel | None:
        return self._tool_wheel

    def tool_wheel_options(self) -> list[ToolWheelOption]:
        """Slices the user chose in Settings > Customize Wheel."""
        return self.wheel.visible(self.all_tool_wheel_options())

    def _wheel_toast(self, text: str) -> None:
        good = text in ("SHOWN", "ADDED", "REMOVED")
        self._show_toast(text, QColor("#38B764" if good else "#8A9AF2" if text in ("HIDDEN", "CANCEL") else "#EF7D57"))

    def _customize_wheel(self, key: str) -> None:
        if key.startswith("toggle:"):
            self._wheel_toast(self.wheel.toggle(key.removeprefix("toggle:"), self.all_tool_wheel_options()))
        elif key == "add_web":
            label, ok = QInputDialog.getText(self, "Paperduck - Add Website", "Slice name:")
            url, ok2 = (QInputDialog.getText(self, "Paperduck - Add Website", "URL:", text="https://")
                        if ok and label.strip() else ("", False))
            self._wheel_toast(self.wheel.add_custom(label, url) if ok2 else "CANCEL")
        elif key == "add_app":
            path, _flt = QFileDialog.getOpenFileName(self, "Paperduck - Add App or File to Wheel")
            self._wheel_toast(self.wheel.add_custom(Path(path).stem, path) if path else "CANCEL")
        elif key.startswith("remove:") and key.removeprefix("remove:").isdigit():
            self._wheel_toast("REMOVED" if self.wheel.remove_custom(int(key.removeprefix("remove:"))) else "GONE")

    def all_tool_wheel_options(self) -> list[ToolWheelOption]:
        """Slices clockwise from 12 o'clock: everyday AI and quick tools, then web shortcuts."""
        self.wheel.macros = [m.name for m in self.macros.macros]  # every wheel lookup passes through here
        options = [
            ToolWheelOption("Ask AI", "chat", "#B48EF2", "ai:chat"),
            ToolWheelOption("Quick", "prompt", "#F2BE3A", "snip:quick"),
            ToolWheelOption("OCR", "copy text", "#41A6F6", "snip:text"),
            ToolWheelOption("Snip", "region", "#73EFF7", "snip:image"),
            ToolWheelOption("Search", "clipboard", "#38B764", "pet:search"),
        ]
        if sys.platform == "win32":
            options.append(ToolWheelOption("Mute", "speakers", "#8A9AF2", "pet:mute"))
        options.extend(
            ToolWheelOption(label, "open", color, f"web:{url}") for label, url, color in WEB_SHORTCUTS
        )
        return options

    def _on_tool_wheel_dismissed(self) -> None:
        self._wheel_holding = False
        self._press_global_pos = None
        self._last_drag_global_pos = None
        self._drag_offset = None
        self._did_drag = False

    def open_tool_wheel(self, global_cursor: QPoint | None = None) -> ToolWheel:
        if self._tool_wheel is None:
            self._tool_wheel = ToolWheel(
                on_selected=self._on_tool_wheel_selected,
                on_dismiss=self._on_tool_wheel_dismissed,
                always_on_top=self._always_on_top,
            )
        sprite_global = self.mapToGlobal(self.sprite_center_point())
        wx, wy = clamp_position_to_screens(
            sprite_global.x() - int(ToolWheel.CENTER_X),
            sprite_global.y() - int(ToolWheel.CENTER_Y),
            ToolWheel.WHEEL_WIDTH,
            ToolWheel.WHEEL_HEIGHT,
            self.available_screen_rects(),
        )
        self._tool_wheel.open_tools(
            self.tool_wheel_options(),
            window_top_left=QPoint(wx, wy),
            initial_global_cursor=global_cursor,
        )
        return self._tool_wheel

    def _on_hold_timeout(self) -> None:
        if self._press_global_pos is None or self._did_drag:
            return
        self._wheel_holding = True
        self._click_timer.stop()
        self._anim.play_oneshot("spin")
        self._schedule_next_anim_tick()
        self.open_tool_wheel(QCursor.pos())

    def _on_tool_wheel_selected(self, option: ToolWheelOption) -> None:
        self.trigger_tool_action(option.callback_id)

    # ------------------------------------------------------------------
    # Screen Snip / OCR / Color Pick
    # ------------------------------------------------------------------

    def trigger_snip(self, mode: str) -> None:
        if mode == "ai":  # Ctrl+Shift+Alt+A opens the chat bar
            self.open_ai_chat()
            return
        if mode == "quick":
            self.open_quick_bar()
            return
        if mode == "stealth":
            self.set_hide_from_capture(not self._hide_from_capture, toast=True)
            return
        if mode in ("approve", "deny"):
            allow = mode == "approve"
            chats = [c for c in (self._ai_chat, getattr(getattr(self, "remote", None), "_chat", None)) if c is not None]
            for chat in chats:
                ok, _what = chat.resolve_next_approval(allow)
                if ok:
                    self._show_toast("ALLOWED" if allow else "DENIED", QColor("#38B764" if allow else "#8A9AF2"))
                    return
            self._show_toast("NO PROMPT", QColor("#8A9AF2"))
            return
        if self._snip_session is not None or getattr(self, "_snip_pending", False):
            return
        self._snip_pending = True
        if mode == "ask" and self._ai_chat is not None:
            self._ai_chat.hide()  # keep the bar out of the frozen grab
        # Hide Paperduck and let the context menu fade so neither lands in the frozen grab
        self.hide()
        QTimer.singleShot(180, lambda: self._begin_snip(mode))

    def _begin_snip(self, mode: str) -> None:
        self._snip_pending = False
        if self._is_shutting_down:
            return
        if self._snip_session is not None:  # a macro's region snip opened during the 180ms hide delay
            return
        self._snip_session = SnipSession(mode, self._on_snip_result)

    def _on_snip_result(self, mode: str, result: object | None) -> None:
        self._snip_session = None
        if not getattr(self, "_hidden_to_tray", False):
            show_quietly(self)
        if mode == "ask":  # the chat's "Screen region" attachment
            if self._ai_chat is not None:
                if isinstance(result, QImage):
                    self._ai_chat.attach_image(result, "Screen region")
                anchor = None if getattr(self, "_hidden_to_tray", False) else self._sprite_global_rect()
                self._ai_chat.open_near(anchor)
            return
        if result is None:
            self._show_toast("CANCEL", QColor("#8A9AF2"))
            return
        cb = QGuiApplication.clipboard()
        if mode == "color" and isinstance(result, str):
            if cb is not None:
                cb.setText(result)
            self._show_toast(result, QColor("#73EFF7"))
            return
        if not isinstance(result, QImage):
            return
        if mode == "text":
            job = OcrJob(self)
            job.finished.connect(lambda text, j=job: self._on_ocr_finished(j, text))
            self._ocr_jobs.append(job)
            job.start(result)
            self._show_toast("READING", QColor("#FFCD75"))
            return
        if cb is not None:
            cb.setImage(result)
        saved = self._save_snip_png(result)
        if saved is not None:
            self.recent.add(saved)
        self._show_toast("SNIPPED" if saved else "COPIED", QColor("#38B764"))

    @staticmethod
    def _save_snip_png(image: QImage) -> Path | None:
        """Save to Pictures/Paperduck, else ~/.paperduck/snips; never raise into Qt handlers."""
        pictures = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        stamp = QDateTime.currentDateTime().toString("yyyyMMdd_HHmmss_zzz")
        # OneDrive-redirected or Controlled Folder Access Pictures dirs can refuse writes
        for out_dir in (Path(pictures) / "Paperduck" if pictures else None, Path.home() / ".paperduck" / "snips"):
            if out_dir is None:
                continue
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
            target = out_dir / f"snip_{stamp}.png"
            if strip_metadata(image).save(str(target), "PNG"):
                return target
        return None

    def _on_ocr_finished(self, job: OcrJob, text: str) -> None:
        if job in self._ocr_jobs:
            self._ocr_jobs.remove(job)
        job.deleteLater()
        if self._is_shutting_down:
            return
        if not text:
            self._show_toast("NO TEXT", QColor("#EF7D57"))
            return
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        self._show_toast("TEXT OK", QColor("#38B764"))

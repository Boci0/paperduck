"""Offline Phone Control proofs, rendered in a disposable browser profile."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from PyQt6.QtCore import QProcess, Qt, QTimer
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from src.tools.phone_bridge import _app_html, _login_html
from src.tools.sheet import find_browser
from src.ui.theme import PaperCombo, IS_LIGHT

SIZES = ((320, 568), (390, 780), (430, 860), (768, 580))
SCENES = ("Chat", "Approval", "Menu", "New chat", "Pairing")
QUESTION = "What changed in the field notes?"
ANSWER = ("**Three new sightings** by the river this morning.\n\n"
          "- Two kingfishers near the footbridge\n- A heron by the reeds")
ACTION = "Find today's notes and add the sightings to my report."
PERMISSION = "Add three sightings to the field report?"
DETAIL = "Reports / River walk.md"


def phone_sample(scene: str, dark: bool) -> str:
    """Keep the real UI and rendering functions. No bridge, network or user profile."""
    if scene == "Pairing":
        html = _login_html("sample").split("<script", 1)[0] + "</body></html>"
    else:
        state = {"ready": True, "model": "DeepSeek Flash", "thinking": "low", "history": []}
        if scene != "New chat":
            state["history"] = [{"role": "user", "text": QUESTION, "attachments": ["Field notes.md"]},
                                {"role": "assistant", "text": ANSWER, "usage": "82% cached \u00b7 ~$0.0004"}]
        if scene == "Approval":
            state["busy"] = True
            state["progress"] = "Waiting for approval"
            state["history"].append({"role": "user", "text": ACTION})
            state["approvals"] = [{"id": "sample", "intro": PERMISSION, "detail": DETAIL,
                                   "choices": ["once", "chat"]}]
        html, marker, _ = _app_html("sample", "").partition("  function recoverConnection()")
        if not marker:
            raise ValueError("Phone template changed")
        html += "  renderState(" + json.dumps(state) + ");\n"
        if scene == "Chat":
            html += '  staged = [{name: "River walk.md", size: 2870}]; renderChips();'
        elif scene == "Menu":
            html += "  setSettingsOpen(true);"
        html += "})();</script></body></html>"
    # These local files are only for screenshots. Block connections even if the startup code changes.
    policy = """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-sample'; form-action 'none'">"""
    html = html.replace("<head>", "<head>" + policy, 1)
    return html.replace("(prefers-color-scheme: dark)", "all" if dark else "not all")


def browser_args(folder: Path, width: int, height: int) -> list[str]:
    # Chromium clamps desktop windows to 500 CSS pixels even for narrower screenshots.
    frame = (f'<!doctype html><body style="margin:0"><iframe src="sample.html" '
             f'width="{width}" height="{height}" style="border:none;display:block"></iframe>')
    (folder / "frame.html").write_text(frame, encoding="utf-8")
    return ["--headless=new", "--no-first-run", "--disable-extensions", "--disable-background-networking",
            "--hide-scrollbars", "--force-device-scale-factor=1", "--disable-gpu",
            f"--user-data-dir={folder / 'profile'}", f"--window-size={width},{height}",
            f"--screenshot={folder / 'screen.png'}", (folder / "frame.html").as_uri()]


class PhonePage(QWidget):
    """Generate only the selected size and theme, keeping browser startup off the Qt thread."""

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        controls = QHBoxLayout()
        self.scene = PaperCombo()
        self.scene.addItems(SCENES)
        self.size_picker = PaperCombo()
        self.size_picker.addItems([f"{w} × {h}" for w, h in SIZES])
        self.size_picker.setCurrentIndex(1)
        self.scheme = PaperCombo()
        self.scheme.addItems(["Light", "Dark"])
        self.scheme.setCurrentIndex(int(not IS_LIGHT))
        for title, combo in (("Phone screen", self.scene), ("Viewport", self.size_picker), ("Theme", self.scheme)):
            combo.setAccessibleName(title)
            controls.addWidget(combo)
            combo.currentIndexChanged.connect(self.render_sample)
        controls.addStretch()
        self.fit = QCheckBox("Fit to window")
        self.fit.setChecked(True)
        self.fit.toggled.connect(self._resize_image)
        controls.addWidget(self.fit)
        self._image = QPixmap()
        layout.addLayout(controls)
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        area = QScrollArea()
        area.setAlignment(Qt.AlignmentFlag.AlignCenter)
        area.setWidget(self.preview)
        layout.addWidget(area)
        self.area = area
        self._folder = None
        self._job = QProcess(self)
        self._job.finished.connect(self._complete)
        self._job.errorOccurred.connect(self._complete)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._job.kill)
        self._pending = False
        self._rendered = None

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.render_sample()

    def render_sample(self) -> None:
        key = (self.scene.currentText(), self.scheme.currentIndex() == 1, self.size_picker.currentIndex())
        if self._folder is not None:
            self._pending = True
            return
        if key == self._rendered or not self.isVisible():
            return
        browser = find_browser()
        if not browser:
            self._message("Install Edge or Chrome to preview Phone Control.")
            return
        self._message("Rendering phone preview...")
        self._rendered = key
        scene, dark, size = key
        try:
            self._folder = tempfile.TemporaryDirectory(prefix="paperduck_gallery_", ignore_cleanup_errors=True)
            folder = Path(self._folder.name)
            (folder / "sample.html").write_text(phone_sample(scene, dark), encoding="utf-8")
            self._timeout.start(20000)
            self._job.start(str(browser), browser_args(folder, *SIZES[size]))
        except (ValueError, OSError):
            self._failed()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._resize_image()

    def _resize_image(self) -> None:
        image = self._image
        if image.isNull():
            return
        if self.fit.isChecked():
            room = self.area.maximumViewportSize()
            scale = min(1.0, (room.width() - 16) / image.width(), (room.height() - 16) / image.height())
            if 0 < scale < 1:
                image = image.scaledToWidth(round(image.width() * scale), Qt.TransformationMode.SmoothTransformation)
        self.preview.setPixmap(image)
        self.preview.adjustSize()

    def _message(self, text: str) -> None:
        self._image = QPixmap()
        self.preview.setText(text)
        self.preview.adjustSize()

    def _failed(self) -> None:
        self._timeout.stop()
        self._rendered = None
        if self._folder:
            self._folder.cleanup()
            self._folder = None
        self._message("Preview unavailable. Try another size or reopen Mobile.")

    def _complete(self) -> None:
        if not self._folder:
            return
        image = QPixmap(str(Path(self._folder.name) / "screen.png"))
        # Edge can hand off to a child and exit before the PNG is ready.
        if image.isNull() and self._timeout.isActive() and self._job.error() == QProcess.ProcessError.UnknownError:
            QTimer.singleShot(120, self._complete)
            return
        self._timeout.stop()
        self._folder.cleanup()
        self._folder = None
        if image.isNull():
            self._failed()
        else:
            self._image = image
            self._resize_image()
            self.area.verticalScrollBar().setValue(0)
        if self._pending:
            self._pending = False
            self.render_sample()

    def shutdown(self) -> None:
        self._pending = False
        self._timeout.stop()
        if self._job.state() != QProcess.ProcessState.NotRunning:
            self._job.kill()
            self._job.waitForFinished(1500)
        if self._folder:
            self._folder.cleanup()
            self._folder = None

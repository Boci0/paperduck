"""The Paperduck design gallery. Samples never start a pet, audio capture or a chat job."""

from __future__ import annotations

from PyQt6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QSizePolicy, QSlider, QStackedWidget, QTabBar, QToolButton,
    QVBoxLayout, QWidget,
)

from src.engine.models import HudBar, HudData
from src.graphics.duck import ALL_ANIMATIONS, get_durations, get_poses, render_icon, render_pose
from src.graphics.palette import DARK, LIGHT, ON_YOLK, YOLK
from src.tools.ai_assist import AiAssistPlugin
from src.ui.ai_chat import AiChat
from src.ui.gallery_phone import ACTION, ANSWER, DETAIL, PERMISSION, QUESTION, PhonePage
from src.ui.pet_paint import paint_hud
from src.ui.quick_bar import QuickCommandBar
from src.ui.theme import PaperCombo, COLORS, FONT_FAMILY, HAIRLINE_RGBA, TAB_STYLESHEET, qcolor

_CENTER = Qt.AlignmentFlag.AlignCenter
_CSS = TAB_STYLESHEET + f"""
QWidget#gallery {{ background: {COLORS['paper']}; }}
QWidget#gallery QWidget {{ color: {COLORS['ink']}; font-family: "{FONT_FAMILY}"; font-size: 13px; }}
QWidget#gallery QLabel#muted {{ color: {COLORS['dim']}; }}
QWidget#gallery QLabel#wordmark {{ font-size: 18px; font-weight: 600; }}
QWidget#gallery QLabel#headline {{ font-size: 25px; font-weight: 600; }}
QWidget#gallery QTabBar::tab {{ font-size: 14px; padding: 16px 16px; }}
QFrame#rule {{ background: {COLORS['line']}; border: none; }}
QScrollArea {{ background: {COLORS['bg']}; border: 1px solid {COLORS['line']}; border-radius: 12px; }}
QScrollArea > QWidget > QWidget, QScrollArea#plain {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar::handle:vertical {{ background: {COLORS['line']}; border-radius: 4px; min-height: 32px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QPushButton, QComboBox {{
    background: {COLORS['paper']}; border: 1px solid {COLORS['line']};
    padding: 7px 12px; border-radius: 7px; font-weight: 500;
}}
QComboBox {{ padding-right: 24px; }}
QPushButton:hover, QComboBox:hover, QToolButton:hover {{ background: {COLORS['raised']}; }}
QPushButton:checked {{ background: {COLORS['bubble']}; border-color: {COLORS['accent']}; }}
QWidget#gallery QPushButton#play {{ color: {ON_YOLK}; background: {YOLK}; border: none; font-weight: 600; }}
QToolButton {{ border: 1px solid transparent; border-radius: 10px; padding: 3px; background: transparent; }}
QToolButton:checked {{ background: {COLORS['bubble']}; border-color: {COLORS['accent']}; }}
QSlider::groove:horizontal {{ height: 4px; background: {COLORS['line']}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {COLORS['accent']}; border-radius: 2px; }}
QSlider::handle:horizontal {{ width: 12px; margin: -4px 0; background: {COLORS['ink']}; border-radius: 6px; }}
QComboBox:focus, QToolButton:focus, QPushButton:focus {{ border: 1px solid {COLORS['accent']}; }}
"""


def _label(text: str, kind: str = "muted") -> QLabel:
    label = QLabel(text)
    label.setObjectName(kind)
    return label


def _page_layout(widget: QWidget) -> QVBoxLayout:
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(16)
    return layout


def _scroll(content: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setObjectName("plain")
    area.setWidgetResizable(True)
    area.setWidget(content)
    return area


def _pose(name: str, index: int, size: int, dpr: float, mirror: bool = False) -> QPixmap:
    image = render_pose(get_poses(name)[index], round(size * dpr), mirrored=mirror)
    image.setDevicePixelRatio(image.width() / size)
    return QPixmap.fromImage(image)


class _Stage(QWidget):
    """A dotted drawing board. Render the rig directly at the screen's device scale."""

    def __init__(self) -> None:
        super().__init__()
        self.name = "idle"
        self.frame = 0
        self.mirrored = False
        self.setMinimumSize(230, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor(COLORS["line"]))
        painter.setBrush(QColor(COLORS["bg"]))
        painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 14, 14)
        painter.setPen(QPen(qcolor(HAIRLINE_RGBA), 1.6, cap=Qt.PenCapStyle.RoundCap))
        center = self.rect().center()
        for x in range(center.x() % 20 + 10, self.width() - 9, 20):
            for y in range(center.y() % 20 + 10, self.height() - 9, 20):
                painter.drawPoint(x, y)
        size = min(336, self.width() - 24, self.height() - 24)
        sprite = _pose(self.name, self.frame, size, self.devicePixelRatioF(), self.mirrored)
        painter.drawPixmap(center - QPoint(size // 2, size // 2), sprite)
        painter.end()


class _Motion(QWidget):
    def __init__(self) -> None:
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(24)
        left = QVBoxLayout()
        left.setSpacing(14)
        layout.addLayout(left, 5)
        self.stage = _Stage()
        title = QHBoxLayout()
        self.title = _label("", "headline")
        self.info = _label("")
        title.addWidget(self.title)
        title.addStretch()
        title.addWidget(self.info)
        left.addLayout(title)
        left.addWidget(self.stage, 1)
        controls = QHBoxLayout()
        self.play = QPushButton("Pause")
        self.play.setObjectName("play")
        self.play.setFixedWidth(76)
        self.play.setCheckable(True)
        self.play.setChecked(True)
        self.play.toggled.connect(self._play)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName("Animation frame")
        self.slider.sliderPressed.connect(self._pause)
        self.slider.valueChanged.connect(self._frame)
        self.flip = QPushButton("Mirror")
        self.flip.setCheckable(True)
        self.flip.toggled.connect(self._flip)
        controls.setSpacing(14)
        controls.addWidget(self.play)
        controls.addWidget(self.slider, 1)
        controls.addWidget(self.flip)
        left.addLayout(controls)

        clips = QWidget()
        grid = QGridLayout(clips)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(5)
        layout.addWidget(_scroll(clips), 4)
        self.choices = QButtonGroup(self)
        for i, name in enumerate(ALL_ANIMATIONS):
            button = QToolButton()
            button.setText(name.title())
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            poses = get_poses(name)
            key = max(range(len(poses)), key=lambda n: (len(poses[n].fx), poses[n].wing, poses[n].beak,
                                                       poses[n].eye != "open", abs(poses[n].lean)))
            button.setIcon(QIcon(_pose(name, key, 54, max(2, self.devicePixelRatioF()))))
            button.setIconSize(QSize(54, 54))
            self.choices.addButton(button, i)
            grid.addWidget(button, i // 3, i % 3)
        self.choices.idClicked.connect(self.select)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._advance)
        self.select(0)

    def select(self, index: int) -> None:
        self.choices.button(index).setChecked(True)
        self.stage.name = name = ALL_ANIMATIONS[index]
        self.title.setText(name.title())
        times = get_durations(name)
        self.info.setText(f"{len(times)} frames   /   {sum(times) / 1000:g} s")
        self.slider.setRange(0, len(times) - 1)
        self.slider.setValue(0)
        self._frame(0)

    def _pause(self) -> None:
        self.play.setChecked(False)

    def _play(self, playing: bool) -> None:
        self.play.setText("Pause" if playing else "Play")
        self._frame(self.slider.value())

    def _flip(self, checked: bool) -> None:
        self.stage.mirrored = checked
        self.stage.update()

    def _frame(self, frame: int) -> None:
        self.stage.frame = frame
        self.stage.update()
        self.timer.stop()
        if self.isVisible() and self.play.isChecked():
            self.timer.start(get_durations(self.stage.name)[frame])

    def _advance(self) -> None:
        self.slider.setValue((self.slider.value() + 1) % (self.slider.maximum() + 1))

    def hideEvent(self, event) -> None:
        self.timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._frame(self.slider.value())


class _SampleChat(AiChat):
    def _ready(self) -> bool:
        return True  # Preview only. No provider access.


class _Desktop(QWidget):
    def __init__(self) -> None:
        super().__init__()
        layout = _page_layout(self)
        top = QHBoxLayout()
        self.scene = PaperCombo()
        self.scene.setAccessibleName("Desktop surface")
        self.scene.addItems(["Chat", "Voice", "Window only", "Approval", "HUD and Quick Bar"])
        top.addWidget(self.scene)
        self.size_picker = PaperCombo()
        self.size_picker.setAccessibleName("Chat width")
        self.size_picker.addItems(["Compact (380 px)", "Wide (560 px)"])
        top.addWidget(self.size_picker)
        top.addStretch()
        top.addWidget(_label("Preview only"))
        layout.addLayout(top)
        self.preview = QLabel()
        area = QScrollArea()
        area.setAlignment(_CENTER)
        area.setWidget(self.preview)
        layout.addWidget(area)
        self.scene.currentIndexChanged.connect(self.refresh)
        self.size_picker.currentIndexChanged.connect(self.refresh)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        scene = self.scene.currentText()
        hud = scene == "HUD and Quick Bar"
        self.size_picker.setVisible(not hud)
        if hud:
            sample = self._hud()
        else:
            plugin = AiAssistPlugin()
            plugin.speech_provider = "deepseek"
            chat = _SampleChat(plugin, always_on_top=False)
            chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            if self.size_picker.currentIndex():
                chat.toggle_width()
            if scene in ("Voice", "Window only"):
                bar = chat._voice_bar
                bar.show_edit_action(False)
                bar._status.setText("Voice: DeepSeek clips")
                bar._mode_picker.setCurrentIndex(int(scene == "Window only"))
                bar.add_transcript("You", ACTION)
                bar.show()
            elif scene == "Approval":
                chat._add_row("user", ACTION)
                chat.confirm("edit_file", PERMISSION + "\n\n" + DETAIL, "Edit file", lambda _: None)
            else:
                chat._add_row("user", QUESTION)
                chat._add_row("assistant", ANSWER, markdown=True)
            chat.show()
            chat._relayout()
            sample = chat.grab()
            chat.hide()
            chat.deleteLater()
        self.preview.setPixmap(sample)
        self.preview.adjustSize()

    def _hud(self) -> QPixmap:
        bar = QuickCommandBar(always_on_top=False)
        bar._ctx.setText("Field notes")
        bar._ctx.show()
        bar.adjustSize()
        pix = bar.grab()
        bar.deleteLater()
        dpr = self.devicePixelRatioF()
        sample = QPixmap(round(440 * dpr), round(280 * dpr))
        sample.setDevicePixelRatio(dpr)
        sample.fill(Qt.GlobalColor.transparent)
        painter = QPainter(sample)
        hud = HudData("Project", "Clean", bars=(HudBar("Changed", 0, display_text="0"),
                      HudBar("Ahead", 30, display_text="3"), HudBar("Behind", 0, display_text="0")),
                      detail="main   /   Field notes")
        paint_hud(painter, QRect(140, 0, 160, 72), hud, "Project")
        painter.drawPixmap(156, 75, _pose("idle", 0, 128, dpr))
        painter.drawPixmap(0, 224, pix)
        painter.end()
        return sample


def _parts() -> QWidget:
    page = QWidget()
    layout = _page_layout(page)
    grid = QGridLayout()
    grid.setSpacing(8)
    for column, (name, palette) in enumerate((("Light", LIGHT), ("Dark", DARK))):
        grid.addWidget(_label(name, "wordmark"), 0, column * 2, 1, 2)
        swatches = {**palette, "yolk": YOLK, "on-yolk": ON_YOLK}
        for row, (key, hex_code) in enumerate(swatches.items(), 1):
            sample = QPushButton()
            sample.setFixedSize(58, 27)
            sample.setAccessibleName(f"Copy {name} {key} {hex_code}")
            sample.setToolTip(f"Copy {hex_code}")
            sample.setCursor(Qt.CursorShape.PointingHandCursor)
            sample.setStyleSheet(f"background: {hex_code}; border: 1px solid {COLORS['line']}; border-radius: 6px;")
            sample.clicked.connect(lambda _checked=False, code=hex_code: QApplication.clipboard().setText(code))
            grid.addWidget(sample, row, column * 2)
            label = {"bg": "Background", "ok": "Success", "dim": "Secondary text"}.get(
                key, key.replace("-", " ").capitalize())
            grid.addWidget(_label(f"{label}     {hex_code}", "ink"), row, column * 2 + 1)
    layout.addLayout(grid)
    layout.addSpacing(8)
    samples = QHBoxLayout()
    samples.addWidget(_label(FONT_FAMILY, "headline"))
    samples.addSpacing(10)
    samples.addWidget(_label("Heading", "wordmark"))
    samples.addSpacing(10)
    samples.addWidget(_label("Body text", "ink"))
    samples.addStretch()
    layout.addLayout(samples)
    layout.addWidget(_label("Click a swatch to copy its hex value."))
    layout.addStretch()
    return page


class PaperduckGallery(QWidget):
    """Standalone gallery, also available from the pet's Settings menu."""

    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Paperduck Gallery")
        self.setStyleSheet(_CSS)
        self.setObjectName("gallery")
        self.setMinimumSize(610, 450)
        room = self.screen().availableGeometry().size()
        self.resize(min(936, room.width() - 32), min(704, room.height() - 64))
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 8, 24, 24)
        root.setSpacing(0)
        header = QHBoxLayout()
        logo = QLabel()
        dpr = self.devicePixelRatioF()
        mark = QPixmap.fromImage(render_icon(round(38 * dpr)))
        mark.setDevicePixelRatio(dpr)
        logo.setPixmap(mark)
        header.addWidget(logo)
        header.addWidget(_label("Paperduck Gallery", "wordmark"))
        header.addStretch()
        self.tabs = QTabBar()
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        self.pages = QStackedWidget()
        self.motion = _Motion()
        self.phone = PhonePage()
        for name, page in (("Motion", self.motion), ("Desktop", _Desktop()),
                           ("Mobile", self.phone), ("Palette", _scroll(_parts()))):
            self.tabs.addTab(name)
            self.pages.addWidget(page)
        self.tabs.currentChanged.connect(self.pages.setCurrentIndex)
        header.addWidget(self.tabs)
        root.addLayout(header)
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        root.addWidget(rule)
        root.addSpacing(20)
        root.addWidget(self.pages, 1)

    def closeEvent(self, event) -> None:
        self.phone.shutdown()
        super().closeEvent(event)

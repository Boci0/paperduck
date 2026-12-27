"""Chat design checks using native Qt layouts and synthetic credentials."""
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from src.tools.ai_assist import AiAssistPlugin
from src.ui import ai_chat, chat_setup


@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("saved", [False, True])
def test_setup_layout_and_return_to_draft(monkeypatch, wide, saved):
    app = QApplication.instance() or QApplication([])
    for module in (ai_chat, chat_setup):
        monkeypatch.setattr(module, "load_key", lambda url: "fixture" if saved else "")
    monkeypatch.setattr(AiAssistPlugin, "has_key", lambda self: saved)
    chat = ai_chat.AiChat(AiAssistPlugin())
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        chat.show()
        if wide:
            chat.toggle_width()
        chat._draft.setPlainText("Keep this draft")
        chat.toggle_setup()
        app.processEvents()
        assert chat._composer.isHidden()
        assert chat._remove_key.isVisible() == saved
        assert chat._remove_search.isVisible() == saved
        assert chat._key.accessibleName() == "API key"
        assert chat._key.width() >= 96
        assert chat._save_btn.geometry().bottom() < chat._stack.height()
        assert chat._key.geometry().right() < chat._get_key.geometry().left()
        for control in (chat._provider, chat._key, chat._get_key, chat._save_btn, chat._remove_key):
            if control.isVisible():
                assert chat._stack.widget(1).rect().contains(control.geometry())
        chat.toggle_setup()
        app.processEvents()
        assert chat._composer.isVisible() and chat._draft.toPlainText() == "Keep this draft"
        assert chat._send_btn.focusPolicy() == Qt.FocusPolicy.TabFocus
        chat._job = object()
        chat._refresh_title()
        chat._relayout()
        app.processEvents()
        assert chat._name.width() >= chat._name.sizeHint().width()
        assert chat._name.geometry().bottom() < chat._plan_chip.geometry().top()
    finally:
        chat._job = None
        chat.close()


def test_wheel_preview_is_embedded_and_tracks_options():
    from src.ui.tool_wheel import EXTRA_SLICES, ToolWheelPreview
    from PyQt6.QtWidgets import QWidget

    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    preview = ToolWheelPreview(parent)
    preview.set_options(list(EXTRA_SLICES))
    assert not preview.isWindow() and not preview.acceptDrops()
    assert not preview._watchdog_timer.isActive()
    assert len(preview.options) == len(EXTRA_SLICES)
    preview.set_options([EXTRA_SLICES[0]])
    assert len(preview.options) == 1 and preview.hovered_index == -1
    parent.deleteLater()
    app.processEvents()


def test_paper_checkbox_paints_selected_state_and_plan_accepts_keyboard():
    from PyQt6.QtTest import QTest
    from src.ui.chat_widgets import _ClickLabel
    from src.ui.theme import PaperCheckBox

    app = QApplication.instance() or QApplication([])
    checkbox = PaperCheckBox("Auto reply")
    before = checkbox.grab().toImage()
    checkbox.setChecked(True)
    assert checkbox.grab().toImage() != before
    link = _ClickLabel("Plan")
    clicks = []
    link.clicked.connect(lambda: clicks.append(True))
    QTest.keyClick(link, Qt.Key.Key_Space)
    assert clicks == [True]
    app.processEvents()


@pytest.mark.parametrize("suffix,open_allowed", [(".csv", True), (".exe", False)])
def test_saved_card_keeps_long_filename_accessible_and_limits_open(monkeypatch, tmp_path, suffix, open_allowed):
    from PyQt6.QtWidgets import QLabel
    from src.ui.chat_widgets import _ClickLabel

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(AiAssistPlugin, "has_key", lambda self: False)
    monkeypatch.setattr(chat_setup, "load_key", lambda url: "")
    chat = ai_chat.AiChat(AiAssistPlugin())
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    path = tmp_path / ("Long report name " * 10 + "December" + suffix)
    try:
        chat._add_saved_row(path)
        card = chat._thread_layout.itemAt(0).widget()
        assert card.accessibleName() == "Saved and verified"
        label = next(x for x in card.findChildren(QLabel) if x.accessibleName() == path.name)
        assert label.text() != path.name and label.toolTip() == str(path)
        actions = [link.text() for link in card.findChildren(_ClickLabel)]
        assert ("Open" in actions) is open_allowed and "Show in folder" in actions
    finally:
        chat.close()
        app.processEvents()


@pytest.mark.parametrize("wide", [False, True])
def test_plan_tracks_model_width_and_stays_centered(monkeypatch, wide):
    from PyQt6.QtTest import QTest

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(AiAssistPlugin, "has_key", lambda self: True)
    monkeypatch.setattr(chat_setup, "load_key", lambda url: "")
    plugin = AiAssistPlugin()
    plugin.plan = False
    chat = ai_chat.AiChat(plugin)
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        chat.show()
        if wide:
            chat.toggle_width()
        for model in ("mini", "long-model-name-" * 8, "mini"):
            plugin.model = model
            chat._refresh_title()
            chat._relayout()
            app.processEvents()
            title, plan = chat._title.geometry(), chat._plan_chip.geometry()
            assert plan.left() - title.right() - 1 == 10
            assert abs(plan.center().y() - title.center().y()) <= 1
            assert plan.right() < chat._width_btn.geometry().left()
            if model == "mini":
                assert title.width() == chat._title.sizeHint().width()
            else:
                assert 0 < title.width() < chat._title.sizeHint().width()
        QTest.mouseClick(chat._plan_chip, Qt.MouseButton.LeftButton)
        assert plugin.plan and chat._plan_chip.isChecked()
        QTest.keyClick(chat._plan_chip, Qt.Key.Key_Space)
        assert not plugin.plan and not chat._plan_chip.isChecked()
    finally:
        chat.close()
        app.processEvents()

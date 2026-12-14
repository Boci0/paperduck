"""YOLO mode: every approval is granted at once, with no reviewer call and no question card."""

from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist
from src.ui import ai_tool_host
from src.ui.ai_chat import AiChat

_APP = None


def _chat(yolo: bool = True) -> AiChat:
    global _APP
    _APP = QApplication.instance() or QApplication([])
    plugin = ai_assist.AiAssistPlugin()
    plugin.yolo = yolo
    return AiChat(plugin)


def _host(yolo: bool = True):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    plugin = ai_assist.AiAssistPlugin()
    plugin.yolo = yolo

    class Window(QObject):
        _ai_chat = SimpleNamespace(_plugin=plugin)

    mcp = SimpleNamespace(server_of=lambda _n: None, specs=lambda: [], close=lambda: None,
                          is_readonly=lambda _n: False, is_destructive=lambda _n: False)
    return ai_tool_host.AiToolHost(Window(), mcp=mcp), plugin


def test_yolo_approves_without_asking() -> None:
    chat = _chat()
    answers: list[bool] = []
    chat.confirm("run_command", "Run this command?\n\necho hi", "a command", answers.append)
    assert answers == [True]
    assert chat._pending == []  # no card waiting on the user


def test_yolo_still_shows_destructive_actions() -> None:
    chat = _chat()
    answers: list[bool] = []
    chat.confirm("run_command", "Delete the folder?\n\nrmdir /s build", "a command", answers.append,
                 danger="recursive delete")
    assert answers == [True]  # approved, but on the record
    assert chat._pending == []


def test_yolo_skips_the_reviewer(monkeypatch) -> None:
    host, plugin = _host()
    called: list[str] = []

    def reviewer(*_a, **_k):
        called.append("reviewed")
        return False, "should not run"

    monkeypatch.setattr(ai_tool_host, "review_action", reviewer)
    assert host._review("rm -rf build") == (True, "yolo mode: nothing is reviewed")
    assert called == [] and plugin.yolo is True


def test_yolo_without_the_flag_still_asks() -> None:
    chat = _chat(yolo=False)
    answers: list[bool] = []
    chat.confirm("run_command", "Run this?\n\necho hi", "a command", answers.append)
    assert answers == [] and chat._pending  # a real card waits for the user
    for answer in list(chat._pending):
        answer(None)


def test_auto_and_yolo_are_one_choice() -> None:
    both = ai_assist.AiAssistPlugin()
    both.load_dict({"auto": True, "yolo": True})
    assert both.yolo is True and both.auto is False  # YOLO outranks Auto, so the saved pair cannot draw two checks

    chat = _chat(yolo=True)
    chat._pick(auto=True)
    assert chat._plugin.auto is True and chat._plugin.yolo is False
    chat._pick(yolo=True)
    assert chat._plugin.yolo is True and chat._plugin.auto is False
    chat._pick(auto=False, yolo=False)
    assert chat._plugin.auto is False and chat._plugin.yolo is False


def test_the_menu_draws_one_model_and_one_approvals_check() -> None:
    chat = _chat(yolo=True)
    chat._plugin.model = "deepseek-flash"
    menu = chat._build_model_menu([
        ai_assist.ModelInfo(id="deepseek-flash", name="DeepSeek-V4.1-Flash", vision=True),
        ai_assist.ModelInfo(id="deepseek-v4-pro", name="DeepSeek-V4-Pro"),
    ])
    checked = [a.text() for a in menu.actions() if a.isCheckable() and a.isChecked()]
    assert sum(1 for text in checked if text.startswith("DeepSeek")) == 1
    approvals_act = next(a for a in menu.actions() if a.text().startswith("Approvals:"))
    assert approvals_act.text() == "Approvals: YOLO"
    approvals_checked = [a.text() for a in approvals_act.menu().actions() if a.isCheckable() and a.isChecked()]
    assert approvals_checked == ["YOLO (never ask)"]
    menu.deleteLater()


def test_a_second_menu_open_is_refused() -> None:
    chat = _chat(yolo=False)
    opened: list[str] = []

    class FakeMenu:
        def exec(self, *_a) -> None:
            opened.append("exec")

        def deleteLater(self) -> None:
            pass

    def build(models, error="") -> FakeMenu:
        opened.append("build")
        chat._show_model_menu(models, error)  # a second click while the first menu is up
        return FakeMenu()

    chat._build_model_menu = build  # type: ignore[method-assign]
    chat._show_model_menu([])
    assert opened == ["build", "exec"]  # the nested open returned without building a second menu


def test_yolo_persists_and_shows_in_the_title() -> None:
    plugin = ai_assist.AiAssistPlugin()
    plugin.yolo = True
    saved = plugin.to_dict()
    assert saved["yolo"] is True
    fresh = ai_assist.AiAssistPlugin()
    fresh.load_dict(saved)
    assert fresh.yolo is True
    fresh.load_dict({})
    assert fresh.yolo is False  # absent means off, never sticky

    chat = _chat(yolo=False)
    chat._pick(yolo=True)
    assert chat._plugin.yolo is True and ", yolo" in chat._title.text()

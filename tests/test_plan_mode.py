"""Plan mode: research freely, change nothing, then answer with a plan the user approves."""

from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist, ai_tools
from src.ui import ai_tool_host


def _host(plan: bool):
    app = QApplication.instance() or QApplication([])
    plugin = ai_assist.AiAssistPlugin()
    plugin.plan = plan
    chat = SimpleNamespace(_plugin=plugin)

    class Window(QObject):
        _ai_chat = chat

    mcp = SimpleNamespace(server_of=lambda _n: None, specs=lambda: [], close=lambda: None,
                          is_readonly=lambda _n: False, is_destructive=lambda _n: False)
    return app, ai_tool_host.AiToolHost(Window(), mcp=mcp), plugin


def _names(specs):
    return {s["function"]["name"] for s in specs}


def test_plan_mode_offers_only_read_tools() -> None:
    app, host, _ = _host(True)
    names = _names(host.specs)
    assert {"read_file", "screen_map", "read_clipboard", "list_windows", "browser_read"} <= names
    assert not names & {"edit_file", "edit_files", "run_command", "run_powershell", "mouse_click", "type_text",
                        "save_file", "remember", "spawn_agent", "load_mcp_tools"}
    assert not _names(host.all_specs) & {"edit_file", "run_command", "type_text"}


def test_plan_mode_refuses_mutations_but_runs_reads() -> None:
    app, host, plugin = _host(True)
    refused = host.run("run_command", {"command": "echo hi"})
    assert refused.startswith("error: plan mode is on") and "run_command" in refused
    assert refused in [out for _note, out in host.ran]
    assert host.run("calculate", {"expression": "2*21"}).strip() == "42"

    plugin.plan = False  # the user approved: the same tools come back
    assert "edit_file" in _names(host.specs) and "run_command" in _names(host.specs)
    assert host._plan_refusal("run_command") == ""


def test_plan_note_rides_with_the_answer() -> None:
    app, host, plugin = _host(True)
    assert ai_tool_host.PLAN_NOTE in host.active_guidance()
    plugin.plan = False
    assert ai_tool_host.PLAN_NOTE not in host.active_guidance()


def test_plan_setting_persists() -> None:
    plugin = ai_assist.AiAssistPlugin()
    plugin.plan = True
    saved = plugin.to_dict()
    assert saved["plan"] is True
    fresh = ai_assist.AiAssistPlugin()
    fresh.load_dict(saved)
    assert fresh.plan is True
    fresh.load_dict({})
    assert fresh.plan is False  # absent means off, never sticky


def test_plan_safe_names_all_exist() -> None:
    names = {s["function"]["name"] for s in ai_tools.TOOL_SPECS}
    assert ai_tools.PLAN_SAFE <= names

def test_execute_plan_button_leaves_plan_mode_and_starts() -> None:
    from src.ui.ai_chat import AiChat, _ClickLabel

    app = QApplication.instance() or QApplication([])
    plugin = ai_assist.AiAssistPlugin()
    plugin.plan = True
    chat = AiChat(plugin)
    sent: list[str] = []
    chat.send_prompt = lambda text: sent.append(text) or True  # type: ignore[method-assign]
    row, _label = chat._add_row("assistant", "the plan", markdown=True)
    chat._add_execute_row(row)
    go = [w for w in row.findChildren(_ClickLabel) if w.text() == "Execute this plan"][0]
    go.clicked.emit()
    assert plugin.plan is False and sent == ["Proceed with the plan above."]
    assert chat._plan_chip.text() == "Plan" and not chat._plan_chip.isChecked()

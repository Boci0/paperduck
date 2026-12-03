"""map_agents: one task template fanned over a list of items, every report handed back in one result."""

from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist
from src.tools.agents import MAX_MAP_ITEMS, MAX_RUNNING
from src.ui import ai_tool_host

_APP = None


class FakeAgents:
    """Just the Agents surface map_agents uses: spawn, wait, count, reports_since."""

    def __init__(self) -> None:
        self.spawned: list[tuple[str, str]] = []
        self.waits = 0

    def count(self) -> int:
        return len(self.spawned)

    def spawn(self, task, _effort, _root, _cancel, role=None, **_kw) -> str:
        self.spawned.append((task, role or ""))
        return f"started sub-agent for {task}"

    def wait(self, _timeout, _cancel) -> str:
        self.waits += 1
        return "all sub-agents finished"

    def reports_since(self, mark: int) -> list[tuple[str, str]]:
        return [(task, f"report: {task}") for task, _role in self.spawned[mark:]]


def _host(plan: bool = False):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    plugin = ai_assist.AiAssistPlugin()
    plugin.plan = plan
    project = SimpleNamespace(repo=None)

    class Window(QObject):
        _ai_chat = SimpleNamespace(_plugin=plugin)
        _state_machine = SimpleNamespace(registry=SimpleNamespace(get_plugin=lambda _id: project, plugins=lambda: []))

    mcp = SimpleNamespace(server_of=lambda _n: None, specs=lambda: [], close=lambda: None,
                          is_readonly=lambda _n: False, is_destructive=lambda _n: False)
    host = ai_tool_host.AiToolHost(Window(), mcp=mcp)
    host.agents = FakeAgents()
    return host


def test_map_agents_runs_waves_and_returns_every_report() -> None:
    host = _host()
    items = [f"src/module_{n}.py" for n in range(6)]
    out = host._map_agents({"items": items, "task": "review {item} for dead code"})

    assert len(host.agents.spawned) == 6
    assert host.agents.waits == 2  # 4 + 2: waves of MAX_RUNNING
    assert [role for _task, role in host.agents.spawned] == ["explorer"] * 6
    assert host.agents.spawned[0][0] == "review src/module_0.py for dead code"
    for item in items:
        assert f"### {item}" in out and f"report: review {item} for dead code" in out


def test_map_agents_validates_items_and_template() -> None:
    host = _host()
    assert host._map_agents({"items": [], "task": "look at {item}"}).startswith("error: give map_agents")
    assert host._map_agents({"items": ["a"], "task": "look at it"}).startswith("error: the task must be a template")
    assert host._map_agents({"items": [1, 2], "task": "{item}"}).startswith("error: give map_agents")
    assert host.agents.spawned == []


def test_map_agents_caps_items_and_clamps_roles() -> None:
    host = _host()
    out = host._map_agents({"items": [f"i{n}" for n in range(20)], "task": "check {item}", "role": "worker"})
    assert len(host.agents.spawned) == MAX_MAP_ITEMS
    assert {role for _task, role in host.agents.spawned} == {"explorer"}  # workers stage edits; not part of a map
    assert f"{MAX_MAP_ITEMS} item(s) mapped" in out


def test_map_agents_is_offered_and_plan_mode_blocks_it() -> None:
    names = {s["function"]["name"] for s in _host().specs}
    assert "map_agents" in names

    planning = _host(plan=True)
    assert "map_agents" not in {s["function"]["name"] for s in planning.specs}
    refused = planning.run("map_agents", {"items": ["a"], "task": "{item}"})
    assert refused.startswith("error: plan mode is on") and planning.agents.spawned == []

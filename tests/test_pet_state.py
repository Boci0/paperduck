"""Unit tests for PetStats, ToolRegistry, and PetStateMachine."""

from __future__ import annotations

import math
from typing import Any

from src.engine.models import CompanionState, HudBar, HudData, PetState, PetStats, ToolMenuItem
from src.engine.pet_state import PetStateMachine
from src.tools.base import ToolRegistry


class _DummyTool:
    """Minimal custom plugin proving zero-friction extensibility."""

    def __init__(self) -> None:
        self.ticks = 0

    @property
    def tool_id(self) -> str:
        return "custom_dummy"

    @property
    def display_name(self) -> str:
        return "Custom Dummy Tool"

    @property
    def tick_interval_ms(self) -> int:
        return 5000

    def tick(self) -> bool:
        self.ticks += 1
        return True

    def desired_state(self) -> CompanionState | None:
        return None

    def get_hud_data(self) -> HudData:
        return HudData(
            badge_left="DUMMY",
            badge_right="OK",
            bars=(HudBar(label="TK", value=float(self.ticks)),),
        )

    def get_menu_items(self) -> list[ToolMenuItem]:
        return [ToolMenuItem(label="Ping Dummy", callback_id="dummy:ping")]

    def execute_action(self, callback_id: str) -> tuple[bool, str, str]:
        if callback_id == "dummy:ping":
            self.ticks += 10
            return (True, "PONG!", "#73EFF7")
        return (False, "", "")

    def to_dict(self) -> dict[str, Any]:
        return {"ticks": self.ticks}

    def load_dict(self, data: dict[str, Any]) -> None:
        self.ticks = int(data.get("ticks", 0))


class TestPetStats:
    def test_default_stats_within_bounds(self) -> None:
        stats = PetStats()
        assert 0.0 <= stats.cpu_usage <= 100.0
        assert 0.0 <= stats.ram_usage <= 100.0
        assert 0.0 <= stats.disk_usage <= 100.0
        assert stats.completed_sessions == 0
        assert stats.last_updated > 0.0
        assert stats.level == 1

    def test_boundary_clamps_on_construction(self) -> None:
        stats = PetStats(
            cpu_usage=150.0,
            ram_usage=-25.0,
            disk_usage=999.0,
            completed_sessions=-10,
            last_updated=1000.0,
        )
        assert stats.cpu_usage == 100.0
        assert stats.ram_usage == 0.0
        assert stats.disk_usage == 100.0
        assert stats.completed_sessions == 0

    def test_nan_and_inf_sanitized(self) -> None:
        stats = PetStats(
            cpu_usage=math.nan,
            ram_usage=math.inf,
            disk_usage=-math.inf,
        )
        assert 0.0 <= stats.cpu_usage <= 100.0
        assert stats.ram_usage == 100.0
        assert stats.disk_usage == 0.0


class TestMultiToolEngine:
    def test_default_registry_contains_ai_project_errands(self) -> None:
        sm = PetStateMachine()
        ids = [p.tool_id for p in sm.registry.plugins]
        assert ids == ["ai", "project", "deadlines", "growth", "errands"]
        assert sm.active_tool_id == "ai"

    def test_cycle_tool_and_custom_plugin_registration(self) -> None:
        dummy = _DummyTool()
        sm = PetStateMachine()
        sm.registry.register(dummy)
        assert sm.active_tool_id == "ai"
        while sm.active_tool_id != "custom_dummy":
            sm.cycle_tool()
        assert sm.get_hud_data().badge_left == "DUMMY"

        handled, toast, _color = sm.execute_tool_action("dummy:ping")
        assert handled is True
        assert toast == "PONG!"
        assert dummy.ticks == 10

    def test_dnd_standby_and_wake_transitions(self) -> None:
        events: list[tuple[PetState, PetState]] = []
        sm = PetStateMachine(registry=ToolRegistry([_DummyTool()]))
        unsubscribe = sm.on_state_change(lambda old, new, _stats: events.append((old, new)))

        sm.rest()
        assert sm.state == PetState.SLEEPING
        assert len(events) == 1
        assert events[0] == (PetState.IDLE, PetState.SLEEPING)

        # Duplicate rest does not re-emit
        sm.rest()
        assert len(events) == 1

        sm.wake()
        assert sm.state == PetState.IDLE
        assert len(events) == 2

        unsubscribe()
        sm.rest()
        assert len(events) == 2

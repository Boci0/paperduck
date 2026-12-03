"""Headless utility state coordinator driving Paperduck multi-tools and operational states."""

from __future__ import annotations

import time
from collections.abc import Callable
from src.engine.models import CompanionState, HudData, PetState, PetStats, ToolMenuItem
from src.tools.base import ToolPlugin, ToolRegistry
from src.tools.ai_assist import AiAssistPlugin
from src.tools.deadlines import DeadlinesPlugin
from src.tools.errands import ErrandsPlugin
from src.tools.growth import DevGrowthPlugin
from src.tools.project import ProjectPlugin

StateChangeCallback = Callable[[PetState, PetState, PetStats], None]
StatsChangeCallback = Callable[[PetStats], None]


class PetStateMachine:
    """Discrete-tick multi-tool state machine for Paperduck."""

    ALERT_THRESHOLD: float = 90.0

    def __init__(
        self,
        stats: PetStats | None = None,
        initial_state: PetState | None = None,
        registry: ToolRegistry | None = None,
    ) -> None:
        self._stats: PetStats = stats if stats is not None else PetStats()
        self._stats.clamp()
        self._dnd_enabled: bool = initial_state == PetState.SLEEPING
        self._state_callbacks: list[StateChangeCallback] = []
        self._stats_callbacks: list[StatsChangeCallback] = []

        if registry is not None:
            self._registry = registry
        else:
            self._registry = ToolRegistry([AiAssistPlugin(), ProjectPlugin(), DeadlinesPlugin(),
                                           DevGrowthPlugin(), ErrandsPlugin()])

        self._sync_stats_from_tools()

        if initial_state is not None and isinstance(initial_state, PetState):
            self._state = initial_state
        else:
            self._state = self._derive_state()

    @property
    def stats(self) -> PetStats:
        return self._stats

    @property
    def state(self) -> PetState:
        return self._state

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    @property
    def active_tool_id(self) -> str:
        return self._registry.active_tool_id

    @property
    def active_plugin(self) -> ToolPlugin | None:
        return self._registry.active_plugin

    def on_state_change(self, callback: StateChangeCallback) -> Callable[[], None]:
        """Register a listener for state transitions; returns an unsubscribe callable."""
        self._state_callbacks.append(callback)

        def _unsubscribe() -> None:
            if callback in self._state_callbacks:
                self._state_callbacks.remove(callback)

        return _unsubscribe

    def on_stats_change(self, callback: StatsChangeCallback) -> Callable[[], None]:
        """Register a listener for metric/tool updates; returns an unsubscribe callable."""
        self._stats_callbacks.append(callback)

        def _unsubscribe() -> None:
            if callback in self._stats_callbacks:
                self._stats_callbacks.remove(callback)

        return _unsubscribe

    def tick(self, elapsed_ticks: int = 1) -> None:
        """Advance registered tools by one or more discrete ticks."""
        if elapsed_ticks <= 0:
            return

        for _ in range(elapsed_ticks):
            self._step_single_tick()

        self._stats.last_updated = time.time()
        self._emit_stats_changed()

    def _step_single_tick(self) -> None:
        self._registry.tick_all()
        self._sync_stats_from_tools()
        self._transition_to(self._derive_state())

    def _sync_stats_from_tools(self) -> None:
        self._stats.clamp()

    def get_hud_data(self) -> HudData:
        """Return the HudData card for the currently active tool plugin."""
        plugin = self._registry.active_plugin
        if plugin is not None:
            return plugin.get_hud_data()
        return HudData(badge_left="BYTE", badge_right="IDLE")

    def get_active_menu_items(self) -> list[ToolMenuItem]:
        """Return context menu items for all registered tools."""
        items: list[ToolMenuItem] = []
        for plugin in self._registry.plugins:
            items.extend(plugin.get_menu_items())
        return items

    def cycle_tool(self) -> ToolPlugin | None:
        """Cycle the active HUD view to the next registered tool plugin."""
        nxt = self._registry.cycle_active_tool()
        self._stats.last_updated = time.time()
        self._emit_stats_changed()
        return nxt

    def select_tool(self, tool_id: str) -> bool:
        """Select a specific registered tool plugin by ID."""
        if self._registry.set_active_tool(tool_id):
            self._stats.last_updated = time.time()
            self._emit_stats_changed()
            return True
        return False

    def execute_tool_action(self, callback_id: str) -> tuple[bool, str, str]:
        """Dispatch a tool action callback_id to registered plugins."""
        for plugin in self._registry.plugins:
            handled, toast_text, color_hex = plugin.execute_action(callback_id)
            if handled:
                self._sync_stats_from_tools()
                self._stats.last_updated = time.time()
                self._transition_to(self._derive_state())
                self._emit_stats_changed()
                return (True, toast_text, color_hex)
        return (False, "", "")

    def pop_notifications(self) -> list[tuple[str, str]]:
        """Drain queued async completion toasts from registered plugins."""
        return self._registry.pop_notifications()

    def notify_plugin_activity(self) -> None:
        """Emit stats update when an event-driven plugin mutates."""
        self._stats.last_updated = time.time()
        self._emit_stats_changed()

    def shutdown(self) -> None:
        """Stop background workers and detach OS listeners across all plugins."""
        self._registry.close_all()

    def rest(self) -> bool:
        """Enter Do Not Disturb / Standby mode."""
        self._dnd_enabled = True
        self._stats.last_updated = time.time()
        self._transition_to(PetState.SLEEPING)
        self._emit_stats_changed()
        return True

    def wake(self) -> bool:
        """Exit Do Not Disturb / Standby mode."""
        if self._state != PetState.SLEEPING and not self._dnd_enabled:
            return False
        self._dnd_enabled = False
        self._stats.last_updated = time.time()
        self._transition_to(self._derive_state())
        self._emit_stats_changed()
        return True

    def pet(self, amount: float = 15.0) -> bool:
        if amount <= 0.0:
            return False
        self.cycle_tool()
        return True

    def _derive_state(self) -> PetState:
        if self._dnd_enabled:
            return PetState.SLEEPING

        for plugin in self._registry.plugins:
            desired = plugin.desired_state()
            if desired is not None:
                return desired

        return CompanionState.IDLE

    def _transition_to(self, next_state: PetState) -> None:
        if next_state == self._state:
            return
        previous = self._state
        self._state = next_state
        for callback in tuple(self._state_callbacks):
            callback(previous, next_state, self._stats)

    def _emit_stats_changed(self) -> None:
        for callback in tuple(self._stats_callbacks):
            callback(self._stats)

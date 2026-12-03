"""Dev growth: the duck levels up from real coding work, not from idle time.

XP comes from things that really happened: minutes in an editor or web IDE, file edits the chat made, commits
seen in the Project Folder, and tests that passed. Nothing is uploaded and no window titles are stored; the
foreground app name is read only to decide whether a coding minute just happened.
"""

from __future__ import annotations

import re
import time
from datetime import date
from typing import Any

from src.engine.models import HudBar, HudData, ToolMenuItem
from src.tools.desktop_probes import BROWSERS, foreground_app, foreground_title, idle_seconds

FOCUS_CHECK_S = 60.0
FOCUS_IDLE_S = 180.0  # a minute counts only while the user is at the keyboard
FOCUS_DAILY_CAP = 480  # no more than eight tracked hours a day
XP: dict[str, int] = {"focus_minute": 2, "edit": 4, "test_pass": 15, "test_fail": 2, "commit": 25}
MAX_TOTALS = 1_000_000
BROWSER_APPS = BROWSERS
EDITOR_APPS = frozenset({
    "code.exe", "code - insiders.exe", "cursor.exe", "windsurf.exe", "zed.exe",
    "pycharm64.exe", "pycharm.exe", "idea64.exe", "idea.exe", "clion64.exe", "clion.exe",
    "rider64.exe", "studio64.exe", "goland64.exe", "webstorm64.exe", "phpstorm64.exe",
    "devenv.exe", "sublime_text.exe", "notepad++.exe", "nvim.exe", "vim.exe", "emacs.exe",
    "atom.exe", "brackets.exe", "geany.exe", "rstudio.exe", "android studio.exe",
})
_BROWSER_IDE = re.compile(
    r"github\.dev|vscode\.dev|codespaces|codesandbox|stackblitz|\breplit\b|\bcolab\b|jupyter"
    r"|visual studio code|github\.com/.+\.(?:py|js|ts|tsx|java|cpp|cs|go|rs|sql|rb|php)\b",
    re.I,
)
LEVEL_TITLES = ("Hatchling", "Tinkerer", "Builder", "Debugger", "Engineer", "Architect", "Principal Duck")

# Achievements are checked after every award; each one toasts once and stays on the profile card.
ACHIEVEMENTS: tuple[tuple[str, str], ...] = (
    ("first_commit", "First commit"),
    ("ten_tests", "Ten green tests"),
    ("hundred_tests", "A hundred green tests"),
    ("fifty_edits", "Fifty edits"),
    ("streak_7", "Seven days in a row"),
    ("deep_work", "Ten hours of focus"),
    ("level_5", "Reached Engineer"),
)


def xp_needed(level: int) -> int:
    """XP to go from `level` to the next one; the climb steepens by 50 each level."""
    return 100 + (level - 1) * 50


def level_for(xp: int) -> int:
    """The level a lifetime XP total has reached (level 1 starts at 0)."""
    level, left = 1, max(0, int(xp))
    while left >= xp_needed(level) and level < 999:
        left -= xp_needed(level)
        level += 1
    return level


def progress(xp: int) -> tuple[int, int, int]:
    """(level, XP earned into this level, XP this level needs)."""
    level, left = 1, max(0, int(xp))
    while left >= xp_needed(level) and level < 999:
        left -= xp_needed(level)
        level += 1
    return level, left, xp_needed(level)


def title_for(level: int) -> str:
    return LEVEL_TITLES[min(max(1, level) - 1, len(LEVEL_TITLES) - 1)]


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, min(MAX_TOTALS, int(value)))
    except (TypeError, ValueError):
        return 0


def _day(now: float) -> str:
    return date.fromtimestamp(now).isoformat()


class DevGrowthPlugin:
    """XP, levels, streaks and achievements from coding activity; a HUD card and a profile dialog."""

    def __init__(self) -> None:
        self.xp: int = 0
        self.streak: int = 0
        self.day: str = ""
        self.day_xp: int = 0
        self.focus_tracking: bool = True
        self.totals: dict[str, int] = {"edits": 0, "commits": 0, "tests_passed": 0,
                                       "tests_failed": 0, "focus_minutes": 0}
        self.achievements: list[str] = []
        self._focus_minutes_today: int = 0
        self._last_focus_check: float = 0.0
        self._notes: list[tuple[str, str]] = []

    @property
    def tool_id(self) -> str:
        return "growth"

    @property
    def display_name(self) -> str:
        return "Dev Growth"

    @property
    def tick_interval_ms(self) -> int:
        return int(FOCUS_CHECK_S * 1000)

    @property
    def has_pending_update(self) -> bool:
        return False

    @property
    def level(self) -> int:
        return level_for(self.xp)

    def _roll_day(self, now: float) -> bool:
        """Start a new coding day when one is due; a bare tick never advances the streak."""
        today = _day(now)
        if today == self.day:
            return False
        if self.day:
            try:
                gap = (date.fromisoformat(today) - date.fromisoformat(self.day)).days
            except ValueError:
                gap = 0
            self.streak = self.streak + 1 if gap == 1 else 1
        self.day = today
        self.day_xp = 0
        self._focus_minutes_today = 0
        return True

    def award(self, kind: str, amount: int = 1, *, now: float | None = None) -> bool:
        """Add XP for one real event; queues a toast on a level up or an achievement."""
        gain = XP.get(kind)
        if gain is None or amount <= 0:
            return False
        current = time.time() if now is None else now
        self._roll_day(current)
        if self.streak == 0:
            self.streak = 1
        if kind == "focus_minute" and self._focus_minutes_today >= FOCUS_DAILY_CAP:
            return False
        before = self.level
        self.xp = min(MAX_TOTALS, self.xp + gain * min(amount, 100))
        self.day_xp = min(MAX_TOTALS, self.day_xp + gain * min(amount, 100))
        key = {"edit": "edits", "commit": "commits", "test_pass": "tests_passed",
               "test_fail": "tests_failed", "focus_minute": "focus_minutes"}.get(kind)
        if key:
            self.totals[key] = min(MAX_TOTALS, self.totals.get(key, 0) + amount)
        if kind == "focus_minute":
            self._focus_minutes_today += amount
        if self.level > before:
            self._notes.append((f"LEVEL {self.level}", "#73EFF7"))
        self._check_achievements()
        return True

    def _unlock(self, key: str) -> None:
        if key in self.achievements:
            return
        label = dict(ACHIEVEMENTS).get(key, key)
        self.achievements.append(key)
        self._notes.append((f"ACHIEVEMENT {label[:14].upper()}", "#FFCD75"))

    def _check_achievements(self) -> None:
        totals = self.totals
        if totals.get("commits", 0) >= 1:
            self._unlock("first_commit")
        if totals.get("tests_passed", 0) >= 10:
            self._unlock("ten_tests")
        if totals.get("tests_passed", 0) >= 100:
            self._unlock("hundred_tests")
        if totals.get("edits", 0) >= 50:
            self._unlock("fifty_edits")
        if self.streak >= 7:
            self._unlock("streak_7")
        if totals.get("focus_minutes", 0) >= 600:
            self._unlock("deep_work")
        if self.level >= 5:
            self._unlock("level_5")

    def tick(self) -> bool:
        """One coding minute: an editor (or web IDE) is in front and the user is at the keyboard."""
        if not self.focus_tracking:
            return False
        now = time.time()
        if now - self._last_focus_check < FOCUS_CHECK_S:
            return False
        self._last_focus_check = now
        if not self._coding_in_front():
            return False
        return self.award("focus_minute", now=now)

    def _coding_in_front(self) -> bool:
        app = foreground_app().strip().lower()
        if not app:
            return False  # none, Paperduck itself, or off Windows
        if idle_seconds() >= FOCUS_IDLE_S:
            return False
        if app in EDITOR_APPS:
            return True
        return app in BROWSER_APPS and bool(_BROWSER_IDE.search(foreground_title()))

    def pop_notification(self) -> tuple[str, str] | None:
        return self._notes.pop(0) if self._notes else None

    def desired_state(self) -> None:
        return None

    def get_hud_data(self) -> HudData:
        level, into, need = progress(self.xp)
        pct = 100.0 * into / need if need else 0.0
        today_xp = self.day_xp if self.day == _day(time.time()) else 0
        detail = (f"{title_for(level)}  {today_xp} XP today  "
                  f"{self.streak}-day streak") if self.xp else "No XP yet: write some code"
        return HudData(
            badge_left="DEV",
            badge_right=f"LVL {level}",
            badge_right_color="#73EFF7",
            bars=(
                HudBar(label="XP", value=pct, color_hex="#73EFF7", display_text=f"{into:3d}"),
                HudBar(label="Today", value=min(100.0, today_xp * 2.0), color_hex="#38B764",
                       display_text=f"{min(999, today_xp):3d}"),
                HudBar(label="Streak", value=min(100.0, self.streak * 20.0), color_hex="#FFCD75",
                       display_text=f"{min(999, self.streak):3d}"),
            ),
            detail=detail,
        )

    def get_menu_items(self) -> list[ToolMenuItem]:
        return [
            ToolMenuItem(label="Dev Profile...", callback_id="growth:profile", submenu="Dev Growth"),
            ToolMenuItem(label="Track Coding Focus", callback_id="growth:focus",
                         checkable=True, checked=self.focus_tracking, submenu="Dev Growth"),
        ]

    def execute_action(self, callback_id: str) -> tuple[bool, str, str]:
        if callback_id == "growth:focus":
            self.focus_tracking = not self.focus_tracking
            return (True, "TRACKING ON" if self.focus_tracking else "TRACKING OFF",
                    "#38B764" if self.focus_tracking else "#8A9AF2")
        return (False, "", "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "xp": self.xp,
            "streak": self.streak,
            "day": self.day,
            "day_xp": self.day_xp,
            "focus_today": self._focus_minutes_today,
            "focus_tracking": self.focus_tracking,
            "totals": dict(self.totals),
            "achievements": list(self.achievements),
        }

    def load_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        self.xp = _count(data.get("xp"))
        self.streak = _count(data.get("streak"))
        day = data.get("day")
        self.day = day if isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else ""
        self.day_xp = _count(data.get("day_xp"))
        self._focus_minutes_today = _count(data.get("focus_today"))
        if isinstance(data.get("focus_tracking"), bool):
            self.focus_tracking = data["focus_tracking"]
        totals = data.get("totals")
        if isinstance(totals, dict):
            for key in self.totals:
                self.totals[key] = _count(totals.get(key))
        achievements = data.get("achievements")
        if isinstance(achievements, list):
            known = {key for key, _label in ACHIEVEMENTS}
            self.achievements = [a for a in achievements if isinstance(a, str) and a in known]
        # a streak from before yesterday is broken; it starts again with the next coding day
        if self.day:
            try:
                if (date.today() - date.fromisoformat(self.day)).days > 1:
                    self.streak = 0
                    self.day_xp = 0
            except ValueError:
                self.day = ""

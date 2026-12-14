"""Deadlines: a small dated list the pet watches for you (project dates, renewals, bills, releases).

The list lives in its own file (`%LOCALAPPDATA%\\Paperduck\\deadlines.json`) so the AI tool and the dialogs can
read and change it without going through the plugin. The plugin only keeps reminder bookkeeping in `state.json`,
so a restart never repeats a reminder that already fired.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from src.engine.models import HudBar, HudData, ToolMenuItem

MAX_DEADLINES = 100
MAX_TITLE = 120
MAX_TAG = 24
KEEP_DONE_DAYS = 30
DAY_S = 86_400.0
HOUR_S = 3_600.0
# Reminder thresholds, most urgent first; the first one a deadline crosses is the one that toasts.
THRESHOLDS: tuple[tuple[str, float], ...] = (("overdue", 0.0), ("2h", 2 * HOUR_S), ("24h", 24 * HOUR_S))
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def data_path() -> Path:
    """Where the deadline list is kept."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return base / "Paperduck" / "deadlines.json"


def clean_text(value: Any, limit: int) -> str:
    """One line, no control characters, at most `limit` characters."""
    if not isinstance(value, str):
        return ""
    return " ".join(_CONTROL.sub(" ", value).split())[:limit]


def _as_datetime(value: str) -> datetime | None:
    text = value.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_due(value: Any, *, now: float | None = None) -> float:
    """A local-time due date as an epoch: 'YYYY-MM-DD[ HH:MM]', 'HH:MM' (next occurrence), or epoch seconds.

    A date without a time means 23:59 that day. Raises ValueError with a human reason the model can act on."""
    current = time.time() if now is None else now
    if isinstance(value, bool) or value is None:
        raise ValueError("give the due date as YYYY-MM-DD or YYYY-MM-DD HH:MM")
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 10_000_000_000:  # milliseconds
            stamp /= 1000.0
        if stamp < 946_684_800:  # 2000-01-01
            raise ValueError("that timestamp is before the year 2000")
        return stamp
    if not isinstance(value, str) or not value.strip():
        raise ValueError("give the due date as YYYY-MM-DD or YYYY-MM-DD HH:MM")
    text = value.strip()
    clock = datetime.strptime(text, "%H:%M") if _valid_clock(text) else None
    if clock is not None:  # a bare clock time means the next time it comes round
        today = datetime.fromtimestamp(current)
        due = today.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        if due.timestamp() <= current:
            due = due + timedelta(days=1)
        return due.timestamp()
    parsed = _as_datetime(text)
    if parsed is None:
        raise ValueError("give the due date as YYYY-MM-DD or YYYY-MM-DD HH:MM")
    if len(text) <= 10:  # a date alone is due at the end of that day
        parsed = parsed.replace(hour=23, minute=59)
    return parsed.timestamp()


def _valid_clock(text: str) -> bool:
    try:
        datetime.strptime(text, "%H:%M")
    except ValueError:
        return False
    return True


def human_left(seconds: float) -> str:
    """How long is left, short: 'late 2h', 'now', '45m', '3h 10m', '6d 4h'."""
    if seconds < 0:
        return f"late {human_left(-seconds)}"
    if seconds < 60:
        return "now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def human_due(stamp: float, now: float | None = None) -> str:
    """The due time as the user reads it: '10 Dec 14:00' (today and tomorrow named)."""
    when = datetime.fromtimestamp(stamp)
    today = datetime.fromtimestamp(now).date() if now is not None else date.today()
    if when.date() == today:
        return f"today {when:%H:%M}"
    if (when.date() - today).days == 1:
        return f"tomorrow {when:%H:%M}"
    return f"{when:%d %b %H:%M}"


@dataclass
class Deadline:
    """One dated item."""

    id: str
    title: str
    tag: str
    due: float
    done: bool = False
    created: float = 0.0

    def left(self, now: float | None = None) -> float:
        return self.due - (time.time() if now is None else now)

    def line(self, now: float | None = None) -> str:
        """One list row: title, tag, due time and how long is left."""
        current = time.time() if now is None else now
        tag = f"  [{self.tag}]" if self.tag else ""
        mark = "  (done)" if self.done else ""
        return f"{self.title}{tag}{mark}  {human_due(self.due, current)}  ({human_left(self.left(current))})"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "tag": self.tag, "due": self.due,
                "done": self.done, "created": self.created}

    @classmethod
    def from_dict(cls, raw: Any) -> Deadline | None:
        if not isinstance(raw, dict):
            return None
        title = clean_text(raw.get("title"), MAX_TITLE)
        try:
            due = float(raw.get("due"))
        except (TypeError, ValueError):
            return None
        if not title or not _finite(due):
            return None
        created = raw.get("created")
        return cls(
            id=clean_text(raw.get("id"), 40) or uuid.uuid4().hex[:10],
            title=title,
            tag=clean_text(raw.get("tag"), MAX_TAG),
            due=due,
            done=raw.get("done") is True,
            created=float(created) if isinstance(created, (int, float)) and not isinstance(created, bool) else 0.0,
        )


def _finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf")) and value > 946_684_800


def sort_key(item: Deadline) -> tuple[float, float]:
    """Unfinished first, then nearest due date."""
    return (1.0 if item.done else 0.0, item.due)


def load(path: Path | None = None) -> list[Deadline]:
    """The saved list (newest safe subset); a missing or broken file is an empty list, never an error."""
    file = path or data_path()
    try:
        raw = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    rows = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    items = [d for row in rows[:MAX_DEADLINES] if (d := Deadline.from_dict(row)) is not None]
    items.sort(key=sort_key)
    return items


def save(items: list[Deadline], path: Path | None = None) -> None:
    """Write the list atomically (a crash mid-write cannot empty it). Raises OSError."""
    file = path or data_path()
    file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "items": [d.to_dict() for d in items[:MAX_DEADLINES]]}
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(file.parent), prefix=".deadlines_",
                                         suffix=".tmp", delete=False) as handle:
            tmp = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, file)
        tmp = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def prune(items: list[Deadline], now: float | None = None) -> list[Deadline]:
    """Drop finished items older than KEEP_DONE_DAYS so the file does not grow forever."""
    current = time.time() if now is None else now
    keep = [d for d in items if not d.done or current - d.due < KEEP_DONE_DAYS * DAY_S]
    return keep[:MAX_DEADLINES]


def add(title: Any, due: Any, tag: Any = "", path: Path | None = None, *,
        now: float | None = None) -> Deadline:
    """Add one deadline and save; raises ValueError for a missing title or unusable date."""
    name = clean_text(title, MAX_TITLE)
    if not name:
        raise ValueError("give the deadline a title")
    stamp = parse_due(due, now=now)
    items = load(path)
    if len(items) >= MAX_DEADLINES:
        raise ValueError(f"the list is full ({MAX_DEADLINES} deadlines); remove one first")
    item = Deadline(uuid.uuid4().hex[:10], name, clean_text(tag, MAX_TAG), stamp, created=time.time())
    items = prune(items + [item], now)
    save(items, path)
    return item


def complete(deadline_id: Any, path: Path | None = None, *, done: bool = True) -> Deadline | None:
    """Mark one deadline done (or pending again); None when no deadline has that id."""
    key = clean_text(deadline_id, 40)
    items = load(path)
    found = next((d for d in items if d.id == key), None)
    if found is None:
        return None
    found.done = done
    items.sort(key=sort_key)
    save(prune(items), path)
    return found


def remove(deadline_id: Any, path: Path | None = None) -> Deadline | None:
    """Delete one deadline; None when no deadline has that id."""
    key = clean_text(deadline_id, 40)
    items = load(path)
    found = next((d for d in items if d.id == key), None)
    if found is None:
        return None
    save([d for d in items if d.id != key], path)
    return found


def pending(items: list[Deadline]) -> list[Deadline]:
    return [d for d in items if not d.done]


def next_up(items: list[Deadline]) -> Deadline | None:
    """The unfinished deadline due soonest (an overdue one counts first)."""
    return min(pending(items), key=lambda d: d.due, default=None)


def overdue(items: list[Deadline], now: float | None = None) -> list[Deadline]:
    current = time.time() if now is None else now
    return [d for d in pending(items) if d.due < current]


def list_text(items: list[Deadline], now: float | None = None) -> str:
    """The list as the AI tool answers it, ids first so they can be completed by id."""
    current = time.time() if now is None else now
    open_items = sorted(pending(items), key=lambda d: d.due)
    done = sorted((d for d in items if d.done), key=lambda d: d.due, reverse=True)
    if not items:
        return "No deadlines saved. Add one with the deadlines tool or the Deadlines menu."
    lines = []
    if open_items:
        lines.append("Pending deadlines (local time):")
        lines += [f"- {d.id}  {d.title}{f'  [{d.tag}]' if d.tag else ''}  "
                  f"{human_due(d.due, current)}  ({human_left(d.left(current))})" for d in open_items]
    else:
        lines.append("No pending deadlines.")
    if done:
        lines.append(f"Done: {len(done)} (newest {done[0].title!r} due {human_due(done[0].due, current)})")
    return "\n".join(lines)


def _reminder_for(item: Deadline, now: float, already: set[str]) -> str | None:
    """The most urgent threshold this deadline has crossed but not reminded yet, or None."""
    left = item.left(now)
    crossed: list[str] = []
    for label, seconds in THRESHOLDS:
        if label == "overdue":
            if left < 0:
                crossed.append(label)
        elif left <= seconds:
            crossed.append(label)
    fresh = [label for label in crossed if label not in already]
    if not fresh:
        return None
    return fresh[0]  # THRESHOLDS is most urgent first; the rest are marked as sent with it


def short_left(seconds: float) -> str:
    """The HUD value column: fits in a few characters ('late', '45m', '6h', '3d')."""
    if seconds < 0:
        return "late"
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m"
    if seconds < DAY_S:
        return f"{int(seconds // HOUR_S)}h"
    return f"{int(seconds // DAY_S)}d"


class DeadlinesPlugin:
    """Watches the deadline list: HUD countdown, one reminder per threshold, quick menu actions."""

    REFRESH_S: float = 5.0
    SUBMENU_NAME: str = "Deadlines"

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._items: list[Deadline] = load(path)
        self._mtime = self._file_mtime()
        self._notified: dict[str, set[str]] = {}
        self._notes: list[tuple[str, str]] = []
        self._last_check: float = 0.0

    @property
    def tool_id(self) -> str:
        return "deadlines"

    @property
    def display_name(self) -> str:
        return "Deadlines"

    @property
    def tick_interval_ms(self) -> int:
        return int(self.REFRESH_S * 1000)

    @property
    def has_pending_update(self) -> bool:
        return False

    @property
    def items(self) -> tuple[Deadline, ...]:
        return tuple(self._items)

    def _file_mtime(self) -> int:
        try:
            return (self._path or data_path()).stat().st_mtime_ns
        except OSError:
            return 0

    def reload(self) -> bool:
        """Read the file again (the dialog or the AI may have changed it); True when the list changed."""
        before = [(d.id, d.due, d.done, d.title, d.tag) for d in self._items]
        self._items = load(self._path)
        self._mtime = self._file_mtime()
        return before != [(d.id, d.due, d.done, d.title, d.tag) for d in self._items]

    def tick(self) -> bool:
        now = time.time()
        if now - self._last_check < self.REFRESH_S:
            return False
        self._last_check = now
        changed = False
        mtime = self._file_mtime()
        if mtime != self._mtime:
            changed = self.reload()
            self._mtime = mtime
        changed |= self._check_reminders(time.time())
        return changed

    def _check_reminders(self, now: float) -> bool:
        """Queue the toast for each newly crossed threshold; only the most urgent one speaks."""
        changed = False
        live = {d.id for d in self._items if not d.done}
        for key in list(self._notified):
            if key not in live:
                del self._notified[key]
        for item in self._items:
            if item.done:
                continue
            sent = self._notified.get(item.id, set())
            label = _reminder_for(item, now, sent)
            if label is None:
                continue
            # every threshold this deadline has passed is settled by this one toast
            sent = {name for name, seconds in THRESHOLDS
                    if (item.left(now) < 0 if name == "overdue" else item.left(now) <= seconds)}
            self._notified[item.id] = sent
            if label == "overdue":
                self._notes.append((f"OVERDUE {item.title[:12].upper()}", "#EF7D57"))
            elif label == "2h":
                self._notes.append((f"DUE SOON {item.title[:10].upper()}", "#FFCD75"))
            else:
                due_day = datetime.fromtimestamp(item.due).date()
                when = "TODAY" if due_day == datetime.fromtimestamp(now).date() else "TOMORROW"
                self._notes.append((f"DUE {when} {item.title[:8].upper()}", "#FFCD75"))
            changed = True
        return changed

    def pop_notification(self) -> tuple[str, str] | None:
        return self._notes.pop(0) if self._notes else None

    def desired_state(self) -> None:
        return None

    def get_hud_data(self) -> HudData:
        now = time.time()
        open_items = pending(self._items)
        done_count = len(self._items) - len(open_items)
        upcoming = next_up(self._items)
        if upcoming is None:
            detail = "No deadlines" if not self._items else f"All {len(self._items)} done"
            urgency, display = 0.0, "--"
        else:
            left = upcoming.left(now)
            urgency = 100.0 if left < 0 else max(0.0, 100.0 - left / (7 * DAY_S) * 100.0)
            display = short_left(left)
            detail = f"{upcoming.title[:38]}  {human_left(left)}"
        late = overdue(self._items, now)
        badge = "LATE" if late else ("DUE" if open_items else ("CLEAR" if self._items else "EMPTY"))
        color = "#EF7D57" if late else ("#FFCD75" if open_items else "#38B764")
        return HudData(
            badge_left="DEADLINES",
            badge_right=badge,
            badge_right_color=color,
            bars=(
                HudBar(label="Next", value=urgency, color_hex=color, display_text=display[:5]),
                HudBar(label="Open", value=min(100.0, len(open_items) * 10.0), color_hex="#FFCD75",
                       display_text=f"{min(999, len(open_items)):3d}"),
                HudBar(label="Done", value=min(100.0, done_count * 10.0), color_hex="#38B764",
                       display_text=f"{min(999, done_count):3d}"),
            ),
            detail=detail,
        )

    def get_menu_items(self) -> list[ToolMenuItem]:
        sub = self.SUBMENU_NAME
        upcoming = sorted(pending(self._items), key=lambda d: d.due)
        items = [
            ToolMenuItem(label="Add Deadline...", callback_id="deadlines:add", submenu=sub),
            ToolMenuItem(label="Manage Deadlines...", callback_id="deadlines:manage", submenu=sub),
            ToolMenuItem(label="Mark Next Done", callback_id="deadlines:next",
                         enabled=bool(upcoming), submenu=sub),
        ]
        for item in upcoming[:3]:
            items.append(ToolMenuItem(label=f"{item.title[:26]}  {human_left(item.left())}",
                                      callback_id=f"deadlines:info:{item.id}", enabled=False, submenu=sub))
        return items

    def execute_action(self, callback_id: str) -> tuple[bool, str, str]:
        if callback_id == "deadlines:next":
            upcoming = next_up(self._items)
            if upcoming is None:
                return (True, "NONE", "#8A9AF2")
            complete(upcoming.id, self._path)
            self.reload()
            return (True, "DONE", "#38B764")
        if callback_id.startswith("deadlines:done:"):
            done = complete(callback_id.removeprefix("deadlines:done:"), self._path)
            if done is None:
                return (True, "GONE", "#EF7D57")
            self.reload()
            return (True, "DONE", "#38B764")
        if callback_id == "deadlines:refresh":
            self.reload()
            return (True, "REFRESH", "#73EFF7")
        return (False, "", "")

    def to_dict(self) -> dict[str, Any]:
        return {"notified": {key: sorted(value) for key, value in self._notified.items()}}

    def load_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        raw = data.get("notified")
        if not isinstance(raw, dict):
            return
        live = {d.id for d in self._items if not d.done}
        self._notified = {}
        for key, value in raw.items():
            if isinstance(key, str) and key in live and isinstance(value, list):
                self._notified[key] = {v for v in value if isinstance(v, str)}

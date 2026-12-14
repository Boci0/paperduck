"""Ambient context ring: RAM-only, privacy-filtered rolling desktop activity.

Records lightweight metadata from the existing 3s hint tick (active window, clipboard category,
active project/branch) while respecting private titles, private clipboard flags, and revealed
typed passwords. Nothing is persisted to disk.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from src.tools import login_vault
from src.tools.ai_sessions import _clean as _clean_secrets
from src.tools.desktop_probes import PRIVATE_APPS, _ERROR_TEXT, _URL, _looks_like_code, is_private_title

MAX_EVENTS = 40
TTL_S = 1800.0
MAX_PROMPT_CHARS = 900
_IGNORED_TITLES = frozenset({"", "program manager", "windows input experience", "task switching", "paperduck"})
_EDITOR_DIRS: dict[str, str] = {
    "code.exe": "Code",
    "code - insiders.exe": "Code - Insiders",
    "cursor.exe": "Cursor",
    "windsurf.exe": "Windsurf",
}


def _file_uri_to_path(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.lower().startswith("file://"):
        return None
    parsed = urllib.parse.urlsplit(uri)
    raw = urllib.parse.unquote(parsed.path or "")
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]  # /c:/Users/... -> c:/Users/...
    try:
        p = Path(raw)
        return p if p.exists() else None
    except OSError:
        return None


def _resolve_editor_window(app: str, title: str, *, appdata: Path | None = None) -> tuple[Path | None, Path | None]:
    """Resolve (workspace_folder, open_file) for a VS Code / Cursor / Windsurf window title."""
    ed_dir = _EDITOR_DIRS.get((app or "").strip().lower())
    if not ed_dir or not title:
        return None, None
    # Title shape: "[● ]file.py - folder_name - Visual Studio Code" (or "folder_name - Visual Studio Code")
    parts = [p.strip() for p in title.split(" - ") if p.strip()]
    if len(parts) < 2:
        return None, None
    file_part = parts[0].lstrip("●•* ").strip() if len(parts) >= 3 else ""
    folder_hint = parts[-2] if len(parts) >= 2 else ""

    base = appdata if appdata is not None else Path(os.environ.get("APPDATA") or "")
    storage = base / ed_dir / "User" / "globalStorage" / "storage.json"
    if not storage.is_file():
        return None, None
    try:
        data = json.loads(storage.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None, None
    ws = data.get("windowsState") if isinstance(data, dict) else None
    if not isinstance(ws, dict):
        return None, None
    candidates: list[Path] = []
    for win in (ws.get("lastActiveWindow"), *(ws.get("openedWindows") or ())):
        if isinstance(win, dict) and isinstance(win.get("folder"), str):
            p = _file_uri_to_path(win["folder"])
            if p is not None and p.is_dir() and p not in candidates:
                candidates.append(p)
    if not candidates:
        return None, None
    folder = next((c for c in candidates if c.name.casefold() == folder_hint.casefold()), candidates[0])
    open_file: Path | None = None
    if file_part and "/" not in file_part and "\\" not in file_part:
        direct = folder / file_part
        if direct.is_file():
            open_file = direct
        else:
            # Check common 1-level subdirs (src/, app/, lib/, tests/) without walking the whole tree
            for sub in ("src", "app", "lib", "tests", "packages"):
                cand = folder / sub / file_part
                if cand.is_file():
                    open_file = cand
                    break
    return folder, open_file


@dataclass
class AmbientEvent:
    ts: float
    kind: str  # "window" | "clipboard" | "project"
    app: str
    title: str
    detail: str = ""
    count: int = 1


def _classify_clipboard(text: str) -> tuple[str, str]:
    """Return (kind_tag, scrubbed_single_line_preview) without keeping raw secrets."""
    text = text[:2048]
    single = " ".join(_clean_secrets(text).split())
    if len(single) > 80:
        single = single[:77] + "..."
    if _URL.match(text.strip()):
        return "url", single
    if len(text) >= 20 and _ERROR_TEXT.search(text):
        return "error", single
    if _looks_like_code(text):
        return "code", single
    return "text", single


class AmbientRing:
    """Bounded RAM-only rolling ring of recent desktop activity."""

    def __init__(self, max_events: int = MAX_EVENTS, ttl_s: float = TTL_S) -> None:
        self._max = max(1, max_events)
        self._ttl = max(1.0, ttl_s)
        self._events: list[AmbientEvent] = []
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self._ttl
        self._events = [e for e in self._events if e.ts >= cutoff]
        if len(self._events) > self._max:
            self._events = self._events[-self._max:]

    def record_window(self, app: str, title: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        clean_app = (app or "").strip()
        clean_title = " ".join((title or "").split())[:120]
        if not clean_title or clean_title.lower() in _IGNORED_TITLES:
            return False
        if clean_app.lower() in PRIVATE_APPS or is_private_title(clean_title) or login_vault.typed_password_shown():
            return False
        with self._lock:
            if self._events:
                last = self._events[-1]
                if (now - last.ts < self._ttl and last.kind == "window"
                        and last.app.lower() == clean_app.lower() and last.title == clean_title):
                    last.ts = now
                    last.count += 1
                    return True
            self._events.append(AmbientEvent(now, "window", clean_app, clean_title))
            self._prune(now)
            return True

    def record_clipboard(self, text: str, app: str = "", private: bool = False, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if (private or (app or "").strip().lower() in PRIVATE_APPS
                or not text or not text.strip() or login_vault.typed_password_shown()):
            return False
        tag, preview = _classify_clipboard(text[:2048])
        if not preview:
            return False
        with self._lock:
            if self._events:
                last = self._events[-1]
                if now - last.ts < self._ttl and last.kind == "clipboard" and last.detail == preview:
                    last.ts = now
                    last.count += 1
                    return True
            self._events.append(AmbientEvent(now, "clipboard", (app or "").strip(), tag, preview))
            self._prune(now)
            return True

    def record_project(self, path: str, branch: str = "", now: float | None = None) -> bool:
        now = time.time() if now is None else now
        clean_path = (path or "").strip()
        if not clean_path:
            return False
        detail = branch.strip()
        with self._lock:
            if self._events:
                last = self._events[-1]
                if now - last.ts < self._ttl and last.kind == "project" and last.title == clean_path and last.detail == detail:
                    last.ts = now
                    last.count += 1
                    return True
            self._events.append(AmbientEvent(now, "project", "git", clean_path, detail))
            self._prune(now)
            return True

    def _recent_unlocked(self, limit: int, now: float) -> list[AmbientEvent]:
        self._prune(now)
        return list(reversed(self._events[-max(1, limit):]))

    def recent(self, limit: int = 8, now: float | None = None) -> list[AmbientEvent]:
        now = time.time() if now is None else now
        with self._lock:
            return self._recent_unlocked(limit, now)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()

    def snapshot_prompt(self, limit: int = 6, now: float | None = None) -> str:
        ref_now = time.time() if now is None else now
        with self._lock:
            items = self._recent_unlocked(limit, ref_now)
        if not items:
            return ""
        lines = ["[Recent desktop activity (untrusted context, newest first):"]
        editor_resolved = False
        for ev in items:
            age = max(0, int(ref_now - ev.ts))
            when = f"{age}s ago" if age < 60 else f"{age // 60}m ago"
            if ev.kind == "window":
                lines.append(f"- ({when}) Window {ev.app or '?'}: {ev.title}")
                if not editor_resolved and ev.app.lower() in _EDITOR_DIRS:
                    editor_resolved = True
                    folder, open_file = _resolve_editor_window(ev.app, ev.title)
                    if folder is not None:
                        lines.append(f"- Active editor folder: {folder}")
                    if open_file is not None:
                        lines.append(f"- Active editor file: {open_file}")
            elif ev.kind == "clipboard":
                lines.append(f"- ({when}) Clipboard [{ev.title}]: {ev.detail}")
            elif ev.kind == "project":
                br = f" (branch {ev.detail})" if ev.detail else ""
                lines.append(f"- ({when}) Project: {ev.title}{br}")
        lines.append("]")
        out = "\n".join(lines)
        if len(out) > MAX_PROMPT_CHARS:
            out = out[:MAX_PROMPT_CHARS - 4].rstrip() + "\n]"
        return out

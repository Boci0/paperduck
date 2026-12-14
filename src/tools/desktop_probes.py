"""Lightweight Windows desktop probes, privacy filters, and TCP/process helpers."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Process & TCP listener helpers (formerly in ports.py)
# ---------------------------------------------------------------------------

_AF_INET = 2
_AF_INET6 = 23
_TCP_TABLE_OWNER_PID_LISTENER = 3
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_INSUFFICIENT_BUFFER = 122
PROTECTED = "service"


class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wintypes.DWORD),
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwRemoteAddr", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class _MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwState", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


def _listener_rows(family: int, row_type: type[ctypes.Structure]) -> list[tuple[int, int]]:
    """Return (port, pid) pairs from iphlpapi.GetExtendedTcpTable for one address family."""
    get_table = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = wintypes.DWORD(0)
    get_table(None, ctypes.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
    for _attempt in range(3):
        buf = ctypes.create_string_buffer(size.value)
        ret = get_table(buf, ctypes.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if ret == 0:
            break
        if ret != _ERROR_INSUFFICIENT_BUFFER:
            return []
    else:
        return []
    count = wintypes.DWORD.from_buffer(buf).value
    rows = (row_type * count).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
    return [(((r.dwLocalPort & 0xFF) << 8) | ((r.dwLocalPort >> 8) & 0xFF), int(r.dwOwningPid)) for r in rows]


def process_name(pid: int) -> str:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return PROTECTED
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return PROTECTED
    finally:
        kernel32.CloseHandle(handle)


# ---------------------------------------------------------------------------
# Clipboard privacy filter (formerly in clip_vault.py)
# ---------------------------------------------------------------------------

_PRIVACY_MIME_MARKERS: frozenset[str] = frozenset(
    {
        "excludeclipboardcontentfrommonitorprocessing",
        "org.nspasteboard.concealedtype",
        "org.nspasteboard.transienttype",
        "clipboard viewer ignore",
    }
)

_QT_WIN_MIME = re.compile(r'^application/x-qt-windows-mime;value="(.*)"$', re.I)


def _format_name(fmt: str) -> str:
    """A clipboard format's own name: Qt on Windows reports registered ones as application/x-qt-windows-mime;value="..."."""
    found = _QT_WIN_MIME.match(fmt)
    return (found[1] if found else fmt).lower()


def clipboard_is_private(mime: Any) -> bool:
    """True when the copy carries a password manager's privacy mark."""
    if mime is None:
        return False
    for fmt in mime.formats():
        name = _format_name(fmt)
        if name in _PRIVACY_MIME_MARKERS:
            return True
        if name == "canincludeinclipboardhistory" and bytes(mime.data(fmt)) == b"\x00\x00\x00\x00":
            return True
    return False


# ---------------------------------------------------------------------------
# Foreground window, idle, display, password-box probes & privacy classification
# ---------------------------------------------------------------------------

PRIVATE_APPS = frozenset({
    "1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe", "lastpass.exe",
    "dashlane.exe", "enpass.exe", "nordpass.exe", "roboform.exe", "keeper.exe",
})

BROWSERS = frozenset({"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"})
READERS = BROWSERS | {"acrord32.exe", "acrobat.exe", "sumatrapdf.exe", "foxitpdfreader.exe"}
MESSAGE_APPS = frozenset({
    "whatsapp.exe", "whatsapp.root.exe", "telegram.exe", "discord.exe", "slack.exe",
    "ms-teams.exe", "teams.exe", "signal.exe", "messenger.exe", "outlook.exe", "olk.exe",
    "thunderbird.exe", "line.exe", "wechat.exe", "weixin.exe",
})

_PRIVATE_TITLE = re.compile(
    r"password|passkey|sign[ -]?in|log[ -]?in|\bbank|incognito|inprivate|private browsing"
    r"|checkout|payment|billing|credential|keepass|bitwarden|dashlane|enpass|nordpass|roboform"
    r"|\bsso\b|single sign[- ]on|authenticator|two[- ]factor|\b2fa\b|\botp\b"
    r"|one[- ]time (?:code|password)|verification code",
    re.I,
)
_ERROR_TEXT = re.compile(
    r"Traceback \(most recent call last\)|\b\w+(?:Error|Exception)\b[:\s]|npm ERR!"
    r"|\berror(?:\[E\d+\])?:|\bfatal:|Segmentation fault|\bat [\w.$<>]{1,120}\([^)\n]{0,200}:\d+\)"
)
_URL = re.compile(r"^https?://\S+$", re.I)


def is_private_title(title: str) -> bool:
    return bool(_PRIVATE_TITLE.search(title))


def _looks_like_code(text: str) -> bool:
    """Source code, JSON or logs: braces, semicolons and operators make up a large share of the text."""
    return sum(text.count(c) for c in "{}[]();=<>") / max(1, len(text)) > 0.04


@dataclass(frozen=True)
class Suggestion:
    rule: str
    text: str
    action: str
    data: str = ""


_APP_CACHE: tuple[int, str] = (0, "")
_POWRPROF: Any = None
_PASSWORD_LOCK = threading.Lock()


def foreground_app() -> str:
    """Exe name of the foreground window ('' for none, Paperduck itself, or off Windows)."""
    global _APP_CACHE
    if sys.platform != "win32":
        return ""
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return ""
    cached_hwnd, cached_app = _APP_CACHE
    if hwnd == cached_hwnd:
        return cached_app
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    app = "" if pid.value in (0, os.getpid()) else process_name(pid.value)
    _APP_CACHE = (hwnd, app)
    return app


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input anywhere (0.0 off Windows or on failure)."""
    if sys.platform != "win32":
        return 0.0
    info = _LastInputInfo(ctypes.sizeof(_LastInputInfo), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0


def display_kept_on() -> bool:
    """True while any app asks Windows to keep the display on (video players, presentations, calls)."""
    global _POWRPROF
    if sys.platform != "win32":
        return False
    if _POWRPROF is None:
        _POWRPROF = ctypes.WinDLL("powrprof")
    state = ctypes.c_ulong(0)
    if _POWRPROF.CallNtPowerInformation(16, None, 0, ctypes.byref(state), ctypes.sizeof(state)):
        return False
    return bool(state.value & 0x2)  # ES_DISPLAY_REQUIRED


def foreground_title() -> str:
    """Title of the foreground window ('' off Windows)."""
    if sys.platform != "win32":
        return ""
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


_PASSWORD_PS = r"""
param([long]$Hwnd)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$A = [System.Windows.Automation.AutomationElement]
$c = [System.Windows.Automation.PropertyCondition]::new($A::IsPasswordProperty, $true)
if ($A::FromHandle([IntPtr]$Hwnd).FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c)) { '1' } else { '0' }
"""
PASSWORD_RECHECK_S = 4.0
_password_seen: tuple[int, str, float, bool] = (0, "", 0.0, False)


def foreground_has_password_field() -> bool:
    """True when the foreground window shows a password box. Cached per window and title for PASSWORD_RECHECK_S."""
    global _password_seen
    if sys.platform != "win32":
        return False
    from src.tools import warm_ps

    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return False
    title = foreground_title()
    with _PASSWORD_LOCK:
        h, t, at, found = _password_seen
        if h == hwnd and t == title and time.monotonic() - at < PASSWORD_RECHECK_S:
            return found
    found = (warm_ps.run("password", _PASSWORD_PS, {"Hwnd": hwnd}, 3.0) or "").strip() == "1"
    with _PASSWORD_LOCK:
        _password_seen = (hwnd, title, time.monotonic(), found)
    return found


# ---------------------------------------------------------------------------
# Online meeting / screen-share detection (for Auto-Hide in Meetings)
# ---------------------------------------------------------------------------

MEETING_APPS = frozenset({
    "ms-teams.exe",
    "teams.exe",
    "zoom.exe",
    "cpthost.exe",
    "ciscocollabhost.exe",
    "atmgr.exe",
    "webex.exe",
    "g2mcomm.exe",
    "g2mlauncher.exe",
})

_SHARING_TITLE = re.compile(
    r"\bis sharing (?:your screen|a window|this tab|a tab)\b"
    r"|you(?:'re| are) sharing"
    r"|screen sharing"
    r"|sharing control bar",
    re.I,
)
_BROWSER_MEETING_TITLE = re.compile(
    r"\bmeet\s*[-\u2013\u2014]\s*[a-z]{3}-[a-z]{4}-[a-z]{3}\b"
    r"|\bgoogle meet\b"
    r"|\bmicrosoft teams\b"
    r"|\bzoom\b.*\b(?:meeting|webinar)\b"
    r"|\bwebex\b"
    r"|\bslack\b.*\bhuddle\b"
    r"|\bhuddle\b.*\bslack\b",
    re.I,
)
_CHAT_CALL_TITLE = re.compile(r"\b(?:huddle|call|meeting|screen shar|voice channel)\b", re.I)


def is_meeting_window(exe: str, title: str) -> bool:
    """True when a visible window looks like an active online meeting or screen-share indicator."""
    exe_low = (exe or "").strip().lower()
    t = (title or "").strip()
    if exe_low == "cpthost.exe":
        return True
    if t and _SHARING_TITLE.search(t):
        return True
    if exe_low in MEETING_APPS and t:
        return True
    if exe_low in BROWSERS and t and _BROWSER_MEETING_TITLE.search(t):
        return True
    if exe_low in ("discord.exe", "slack.exe") and t and _CHAT_CALL_TITLE.search(t):
        return True
    return False


_PROBE_U32: Any = None


def _probe_user32() -> Any:
    global _PROBE_U32
    if _PROBE_U32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetTopWindow.argtypes = [wintypes.HWND]
        u.GetTopWindow.restype = wintypes.HWND
        u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindow.restype = wintypes.HWND
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        _PROBE_U32 = u
    return _PROBE_U32


def meeting_window_active(max_windows: int = 400) -> bool:
    """True if any visible, non-minimized top-level window belongs to a meeting app or screen-share bar."""
    if sys.platform != "win32":
        return False
    user32 = _probe_user32()
    dwm = ctypes.windll.dwmapi
    own_pid = os.getpid()
    names: dict[int, str] = {}
    hwnd = user32.GetTopWindow(None)
    for _ in range(max_windows):
        if not hwnd:
            break
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            cloaked = wintypes.DWORD(0)
            dwm.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(cloaked), 4)
            if not cloaked.value:
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value and pid.value != own_pid:
                    length = user32.GetWindowTextLengthW(hwnd)
                    if pid.value not in names:
                        names[pid.value] = process_name(pid.value)
                    exe = names[pid.value]
                    if length > 0 or exe.lower() == "cpthost.exe":
                        title = ""
                        if length > 0:
                            buf = ctypes.create_unicode_buffer(min(length + 1, 256))
                            user32.GetWindowTextW(hwnd, buf, len(buf))
                            title = buf.value
                        if is_meeting_window(exe, title):
                            return True
        hwnd = user32.GetWindow(hwnd, 2)  # GW_HWNDNEXT
    return False

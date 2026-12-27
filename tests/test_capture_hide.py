"""Tests for Hide from Screen Share (WDA_EXCLUDEFROMCAPTURE) and Auto-Hide in Meetings."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QLabel, QWidget

from src.engine.models import PetState, PetStats
from src.engine.pet_state import PetStateMachine
from src.graphics.animation_controller import AnimationController
from src.main import PaperduckApp
from src.storage.storage_manager import StorageManager
from src.tools import computer, desktop_probes
from src.ui import ai_tool_host, pet_ai, pet_remote, pet_window, quick_tools
from src.ui.capture_guard import CaptureGuard
from src.ui.menu_layout import MenuLayout, PINNABLE_ACTIONS
from src.ui.pet_window import PetWindow


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Meeting / screen-share window detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exe", "title", "expected"),
    [
        ("chrome.exe", "Meet - abc-defg-hij - Google Chrome", True),
        ("msedge.exe", "Google Meet - Microsoft Edge", True),
        ("chrome.exe", "meet.google.com is sharing your screen.", True),
        ("msedge.exe", "teams.microsoft.com is sharing a window.", True),
        ("ms-teams.exe", "Daily Standup | Microsoft Teams", True),
        ("Teams.exe", "Microsoft Teams", True),
        ("Zoom.exe", "Zoom Meeting", True),
        ("CptHost.exe", "", True),
        ("CiscoCollabHost.exe", "Webex Meeting", True),
        ("chrome.exe", "Calendar | Microsoft Teams - Google Chrome", True),
        ("discord.exe", "Voice Channel - General - Discord", True),
        ("slack.exe", "Huddle - #eng - Slack", True),
        ("chrome.exe", "GitHub - Paperduck - Google Chrome", False),
        ("code.exe", "pet_window.py - desktop_pet - Visual Studio Code", False),
        ("discord.exe", "#general - Discord", False),
        ("slack.exe", "#engineering - Slack", False),
        ("notepad.exe", "meeting notes.txt - Notepad", False),
        ("ms-teams.exe", "", False),
    ],
)
def test_is_meeting_window(exe: str, title: str, expected: bool) -> None:
    assert desktop_probes.is_meeting_window(exe, title) is expected


# ---------------------------------------------------------------------------
# CaptureGuard event filter and top-level window syncing
# ---------------------------------------------------------------------------


def test_hidden_popup_deferred_until_reopened(qapp: QApplication) -> None:
    calls = []
    guard = CaptureGuard(apply_fn=lambda hwnd, on: calls.append((hwnd, on)) or True).install(qapp)
    popup = QWidget(None, Qt.WindowType.Popup)
    popup.resize(291, 192)
    try:
        hwnd = int(popup.winId())
        guard.set_active(True)
        assert (hwnd, True) not in calls
        popup.show()
        assert (hwnd, True) in calls
        popup.hide()
        calls.clear()
        guard.set_active(False)
        assert (hwnd, False) not in calls
        assert popup.isHidden()
        popup.show()
        assert calls.count((hwnd, False)) == 1
        popup.hide()
        popup.show()
        assert calls.count((hwnd, False)) == 1
    finally:
        guard.uninstall()
        popup.close()
        popup.deleteLater()


def test_capture_guard_applies_to_existing_new_and_recreated_windows(qapp: QApplication) -> None:
    calls: list[tuple[int, bool]] = []
    guard = CaptureGuard(apply_fn=lambda hwnd, on: calls.append((hwnd, on)) or True).install(qapp)

    w1 = QWidget()
    child = QLabel("hi", w1)
    w1.show()
    qapp.processEvents()
    w1_id = int(w1.winId())

    w2: QWidget | None = None
    try:
        assert guard.set_active(True) is True
        assert (w1_id, True) in calls
        # Child widgets are never passed to SetWindowDisplayAffinity
        assert all(hwnd != int(child.winId()) for hwnd, _ in calls if child.testAttribute(Qt.WidgetAttribute.WA_WState_Created))

        calls.clear()
        w2 = QWidget()
        w2.show()
        qapp.processEvents()
        w2_id = int(w2.winId())
        assert (w2_id, True) in calls

        # Recreating window flags (WinIdChange / Show) re-applies exclusion
        calls.clear()
        w2.setWindowFlags(w2.windowFlags() | Qt.WindowType.FramelessWindowHint)
        w2.show()
        qapp.processEvents()
        assert (int(w2.winId()), True) in calls

        calls.clear()
        assert guard.set_active(False) is True
        assert (w1_id, False) in calls
        assert (int(w2.winId()), False) in calls
    finally:
        guard.uninstall()
        w1.deleteLater()
        if w2 is not None:
            w2.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# Persistence, context menu, hotkey, and MenuLayout integration
# ---------------------------------------------------------------------------


def test_storage_roundtrip_and_defaults_for_capture_hide(tmp_path: Path) -> None:
    store = StorageManager(tmp_path / "state.json")
    assert store.save(
        stats=PetStats(),
        state=PetState.IDLE,
        position=(120, 240),
        hide_from_capture=True,
        auto_hide_in_meetings=True,
    )
    loaded = store.load()
    assert loaded.hide_from_capture is True
    assert loaded.auto_hide_in_meetings is True

    # Older state files without the new keys default safely to False
    old = tmp_path / "old_state.json"
    old.write_text('{"version": 2, "state": "idle", "stats": {}, "window": {"always_on_top": true}}', encoding="utf-8")
    loaded_old = StorageManager(old).load()
    assert loaded_old.hide_from_capture is False
    assert loaded_old.auto_hide_in_meetings is False


def test_menu_hotkey_and_pinnable_action_registered() -> None:
    assert "stealth" in quick_tools.HOTKEY_ACTIONS
    assert (9, ("H", "stealth")) in quick_tools.HOTKEY_MODES.items()
    assert ("Interview Mode", "pet:toggle_capture_hide") in PINNABLE_ACTIONS

    layout = MenuLayout()
    layout.set_pinned("pet:toggle_capture_hide", True)
    assert layout.is_pinned("pet:toggle_capture_hide")


def test_pet_window_manual_and_auto_meeting_hide(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(computer, "exclude_from_capture", lambda hwnd, on: calls.append((hwnd, on)) or True)
    meeting_on = [False]
    monkeypatch.setattr(pet_window, "meeting_window_active", lambda: meeting_on[0])
    monkeypatch.setattr(pet_ai, "meeting_window_active", lambda: meeting_on[0])

    storage = StorageManager(tmp_path / "state.json")
    controller = PaperduckApp(app=qapp, storage=storage, enable_tray=False)
    try:
        win = controller.window
        win.show()
        qapp.processEvents()
        assert not win.hide_from_capture
        assert not win.auto_hide_in_meetings
        assert not win.capture_excluded

        # Context menu exposes both toggles and attaches the hotkey hint
        menu = win.build_context_menu()
        assert menu.hide_from_capture_action is not None
        assert menu.auto_hide_in_meetings_action is not None
        assert not menu.hide_from_capture_action.isChecked()
        assert "\tCtrl+Shift+Alt+H" in menu.hide_from_capture_action.text()
        menu.deleteLater()

        # Hotkey / tool action toggles manual hide
        win.trigger_snip("stealth")
        assert win.hide_from_capture is True
        assert win.capture_excluded is True
        assert (int(win.winId()), True) in calls

        # Tray balloons are suppressed while capture_excluded is active
        shown_balloons: list[str] = []
        controller.tray_icon = SimpleNamespace(
            showMessage=lambda _t, msg, *_a: shown_balloons.append(msg),
            hide=lambda: None,
            deleteLater=lambda: None,
        )  # type: ignore[assignment]
        controller._show_tray_message("secret alert")
        assert shown_balloons == []

        # Toggle off via menu callback id -> balloons resume
        win.trigger_tool_action("pet:toggle_capture_hide")
        assert win.hide_from_capture is False
        assert win.capture_excluded is False
        controller._show_tray_message("normal alert")
        assert shown_balloons == ["normal alert"]

        # Auto-Hide in Meetings reacts when meeting starts and ends
        calls.clear()
        menu = win.build_context_menu()
        menu.auto_hide_in_meetings_action.trigger()
        menu.auto_hide_in_meetings_action.trigger()
        assert not win.auto_hide_in_meetings
        assert not calls
        menu.auto_hide_in_meetings_action.trigger()
        menu.deleteLater()
        assert win.auto_hide_in_meetings is True
        assert win.capture_excluded is False

        meeting_on[0] = True
        win._poll_meeting_hide()
        assert win.capture_excluded is True
        win.set_auto_hide_in_meetings(False)
        assert not win.capture_excluded
        assert (int(win.winId()), False) in calls
        win.set_auto_hide_in_meetings(True)
        assert win.capture_excluded

        meeting_on[0] = False
        win._poll_meeting_hide()
        assert win.capture_excluded is False

        # Save persists both flags
        win.set_hide_from_capture(True)
        assert controller.save_state() is True
    finally:
        controller.shutdown()

    reloaded = storage.load()
    assert reloaded.hide_from_capture is True
    assert reloaded.auto_hide_in_meetings is True


# ---------------------------------------------------------------------------
# Internal screenshots preserve capture_excluded
# ---------------------------------------------------------------------------


def test_grab_screen_and_remote_capture_preserve_capture_excluded(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(computer, "exclude_from_capture", lambda hwnd, on: calls.append((hwnd, on)) or True)
    monkeypatch.setattr(computer, "front_app", lambda: 0)
    monkeypatch.setattr(ai_tool_host.login_vault, "typed_password_shown", lambda: False)

    sm = PetStateMachine()
    win = PetWindow(state_machine=sm, animation_controller=AnimationController(size=32), hide_from_capture=True)
    monkeypatch.setattr(ai_tool_host.QTimer, "singleShot", lambda _ms, fn: fn())
    try:
        win.show()
        qapp.processEvents()
        assert win.capture_excluded is True

        # grab_screen must NOT clear exclude_from_capture when capture_excluded is True
        calls.clear()
        got: list[object] = []
        ai_tool_host.grab_screen(win, got.append, primary=False, window=False)
        assert len(got) == 1
        assert all(on is True for _hwnd, on in calls)

        # Remote _capture_monitor must also preserve exclude_from_capture
        calls.clear()
        got_remote: list[object] = []
        pet_remote._capture_monitor(win, 0, got_remote.append)
        assert len(got_remote) == 1
        assert all(on is True for _hwnd, on in calls)

        # Once hide_from_capture is turned OFF, grab_screen restores False after capture
        win.set_hide_from_capture(False)
        assert win.capture_excluded is False
        calls.clear()
        ai_tool_host.grab_screen(win, got.append, primary=False, window=False)
        assert (int(win.winId()), True) in calls
        assert (int(win.winId()), False) in calls
    finally:
        win.shutdown()
        win.deleteLater()
        qapp.processEvents()

"""Offline desktop recovery scenarios with synthetic inputs and no live cursor events."""
import threading
from types import SimpleNamespace

import pytest
from PyQt6.QtGui import QImage

from src.tools.ai_assist import _UIRecovery
from src.ui import ai_tool_host as host


@pytest.mark.parametrize("first,retry", [
    (dict(name="Send  now", near="Row A"), dict(name=" SEND now ", near="row a", action="invoke")),
    (dict(id=4), dict(id=4, action="invoke")),
    (dict(x=5, y=7), dict(x=5, y=7, action="invoke")),
])
def test_uncertain_click_blocks_equivalent_invoke(first, retry):
    guard = _UIRecovery()
    guard.record("computer_batch", {"steps": [dict(tool="mouse_click", **first)]}, "error: steps ran but unconfirmed")
    guard.record("screen_map", {}, "fresh view")
    assert "already ran" in guard.refusal("ui_action", retry)
    assert "already ran" in guard.refusal("computer_batch", {"steps": [
        dict(tool="wait", ms=100), dict(tool="mouse_click", button="left", double=False, **first)]})
    assert not guard.refusal("ui_action", dict(retry, action="focus"))
    assert not guard.refusal("mouse_click", dict(first, button="right"))
    assert not guard.refusal("mouse_click", dict(name="Send now", near="Row B"))


def test_completed_prefix_protects_shortcut_but_allows_unfinished_step():
    guard = _UIRecovery()
    guard.record("computer_batch", {"steps": [dict(tool="press_key", keys="ctrl+s"),
                 dict(tool="mouse_click", name="Close")]}, "error: inspect\nerror: stopped at step 2 of 2")
    guard.record("screen_map", {}, "fresh view")
    assert "already ran" in guard.refusal("press_key", {"keys": " CTRL + S "})
    assert not guard.refusal("mouse_click", {"name": "Close"})


def test_click_loop_shared_between_invoke_and_click():
    guard = _UIRecovery()
    for n in range(3):
        if n == 1:
            guard.record("ui_action", dict(name="Next", action="invoke"), "invoked")
        else:
            guard.record("mouse_click", dict(name="next", double=False), "clicked")
    assert "repeated clicks" in guard.refusal("mouse_click", dict(name=" NEXT "))
    guard.record("wait_for_ui", {"control": "Ready"}, 'control "Ready" appeared')
    assert not guard.refusal("mouse_click", dict(name="Next"))


@pytest.mark.parametrize("actual,password,cropped", [(8, False, False), (7, True, False), (7, False, True)])
def test_verification_never_falls_back_to_monitor(monkeypatch, actual, password, cropped):
    calls, results = [], []
    checks = iter([False, password])
    monkeypatch.setattr(host.login_vault, "typed_password_shown", lambda: next(checks))
    monkeypatch.setattr(host, "_ours", lambda _: [])
    monkeypatch.setattr(host, "QTimer", SimpleNamespace(singleShot=lambda ms, fn: fn()))
    monkeypatch.setattr(host.computer, "front_app", lambda: actual)
    monkeypatch.setattr(host.computer, "focus_front_app", lambda: pytest.fail("changed focus"))
    monkeypatch.setattr(host, "_front_window_shot", lambda hwnd: calls.append(hwnd))
    monkeypatch.setattr(host, "QGuiApplication", SimpleNamespace(primaryScreen=lambda: pytest.fail("monitor fallback")))
    host.grab_screen(None, results.append, primary=True, expected_hwnd=7)
    assert results == [(None, actual)]
    assert calls == ([7] if cropped else [])


def test_settle_timer_restarts_on_identical_title_window_switch(monkeypatch):
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    image.fill(0)
    clock = [0.0]
    captures = []
    def capture(done, primary, expected_hwnd):
        captures.append(expected_hwnd)
        return image, expected_hwnd

    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(host.computer, "front_app", lambda: 7 if not clock[0] else 8)
    monkeypatch.setattr(host.computer, "front_state", lambda: ("Editor", False))
    fake = SimpleNamespace(cancel=threading.Event(), _on_gui=lambda fn: fn(None), _grab_screen=capture)
    fake.cancel.wait = lambda delay: clock.__setitem__(0, clock[0] + delay)
    result = host.AiToolHost._wait_for_ui(fake, {"settle_ms": 250, "timeout_s": 2})
    assert "settled" in result and captures == [7, 8, 8]


@pytest.mark.parametrize("baseline", ["", "0,0,40,16\tButton\tOrder   RECEIVED"])
def test_new_receipt_needs_readable_baseline_without_old_success(monkeypatch, baseline):
    monkeypatch.setattr(host.computer, "front_app", lambda: 42)
    monkeypatch.setattr(host.computer, "ui_elements", lambda *a, **kw: baseline)
    monkeypatch.setattr(host.login_vault, "typed_password_shown", lambda: False)
    fake = SimpleNamespace(cancel=threading.Event(), _allowed=lambda *_: True,
                           _computer=lambda *a, **kw: pytest.fail("stale receipt accepted"))
    result = host.AiToolHost._batch(fake, [dict(tool="press_key", keys="enter")],
                                    expect={"new_control": "Order received"})
    assert result.startswith("error") and "No input sent" in result


@pytest.mark.parametrize("changed", [False, True])
def test_new_receipt_checks_same_window_once(monkeypatch, changed):
    dispatched = []
    monkeypatch.setattr(host.login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(host.computer, "front_app", lambda: 43 if dispatched and changed else 42)
    monkeypatch.setattr(host.computer, "front_state", lambda: ("Same title", False))
    monkeypatch.setattr(host.computer, "ui_elements", lambda *a, **kw:
                        "10,20,20,20\tButton\t" + ("Receipt" if dispatched else "Submit"))
    fake = SimpleNamespace(cancel=threading.Event(), _allowed=lambda *_: True, desktop=host.DesktopProgress(),
                           _computer=lambda *a, **kw: dispatched.append(a) or "pressed")
    fake._wait_for_ui = lambda *a, **kw: host.AiToolHost._wait_for_ui(fake, *a, **kw)
    result = host.AiToolHost._batch(fake, [dict(tool="press_key", keys="enter")], expect={"new_control": "Receipt"})
    assert len(dispatched) == fake.desktop.dispatched == 1 and fake._pointer_target is None
    assert fake.desktop.outcome == ("uncertain" if changed else "verified")
    assert ("Verified:" in result) != changed
    assert "Receipt" not in host.AiToolHost.state_anchor(fake)


def test_changed_foreground_invalidates_numbered_uia_target(monkeypatch):
    monkeypatch.setattr(host.computer, "front_app", lambda: 43)
    fake = SimpleNamespace(_items={1: (20, 20, 50, 22, "Send")}, _item_source=(object(), 42),
                           _allowed=lambda *_: True, desktop=host.DesktopProgress(generation=1, hwnd=42))
    result = host.AiToolHost._computer(fake, "ui_action", {"id": 1, "action": "invoke"})
    assert "window changed" in result and not fake._items and not fake.desktop.hwnd


def test_drag_destination_cannot_outlive_the_map_approved_by_user():
    fake = SimpleNamespace(_items={1: (20, 20, 50, 22, "Destination")}, _item_source=(object(), 42))

    def approve(*_):
        fake._item_source = (object(), 42)
        return True

    fake._allowed = approve
    result = host.AiToolHost._computer(fake, "mouse_drag", {"x": 5, "y": 6, "to_id": 1})
    assert "map changed during approval" in result


def test_reset_discards_bound_tab_and_map_without_retaining_input():
    fake = SimpleNamespace(_browser_target=object(), _items={1: "private"}, _ref=object(),
                           _item_source=(object(), 42), desktop=host.DesktopProgress(3, 42, 2, "verified"))
    host.AiToolHost.reset_answer(fake, threading.Event())
    assert fake._browser_target is fake._item_source is fake._ref is None
    assert not fake._items and not fake.desktop.summary()


def test_timeout_protects_input_and_browser_uncertainty_halts():
    from src.tools.ai_assist import STEER_STOP

    guard = _UIRecovery()
    guard.record("mouse_click", {"id": 5}, "error: the action did not finish in time")
    guard.record("screen_map", {}, "new view")
    assert guard.refusal("ui_action", {"id": 5, "action": "invoke"})
    guard.record("browser_type", {"submit": True}, "error: browser action uncertain. Check it.")
    assert guard.blocked == STEER_STOP and guard.observe_first


def test_bound_tab_cannot_switch_to_same_title_or_prefix(monkeypatch):
    from src.tools import browser_cdp as cdp

    bound = cdp.CdpTab("A", "Same title", "https://example.org", "ws://127.0.0.1:9222/A", 9222)
    other = cdp.CdpTab("AB", bound.title, bound.url, "ws://127.0.0.1:9222/AB", 9222)
    tabs = [other, bound]
    monkeypatch.setattr(cdp, "list_tabs", lambda port: (9222, tabs))
    assert cdp.resolve_tab(bound) == bound
    tabs.pop()
    with pytest.raises(ValueError, match="changed or closed"):
        cdp.resolve_tab(bound)


@pytest.mark.parametrize("initial,retry", [
    ({"id": 1}, {"x": 26, "y": 35}),
    ({"name": "  Send   now "}, {"id": 7}),
    ({"x": 26, "y": 35}, {"name": "Send now"}),
])
def test_recovery_tracks_unique_target_across_map_replacement(monkeypatch, initial, retry):
    monkeypatch.setattr(host.computer, "front_app", lambda: 42)
    box = (10, 20, 60, 30, "Send now")
    fake = SimpleNamespace(_item_source=(object(), 42), _items={1: box}, _ocr_ids=set())
    guard = _UIRecovery(alias=lambda click: host.AiToolHost.replay_alias(fake, click))
    batch = {"steps": [dict(tool="mouse_click", **initial), dict(tool="mouse_click", name="Finish")]}
    assert not guard.refusal("computer_batch", batch)
    fake._items = {7: box, 8: (80, 20, 60, 30, "Finish")}
    guard.record("computer_batch", batch, "error: inspect\nerror: stopped at step 2 of 2")
    guard.record("screen_map", {}, "fresh view")
    assert "already ran" in guard.refusal("ui_action", dict(action="invoke", **retry))
    assert not guard.refusal("mouse_click", dict(button="right", **retry))
    assert not guard.refusal("mouse_click", {"id": 8})


def test_recovery_does_not_guess_at_ambiguous_targets(monkeypatch):
    monkeypatch.setattr(host.computer, "front_app", lambda: 42)
    box = (10, 20, 60, 30, "Send")
    fake = SimpleNamespace(_item_source=(object(), 42), _items={1: box}, _ocr_ids=set())
    guard = _UIRecovery(alias=lambda click: host.AiToolHost.replay_alias(fake, click))
    args = {"id": 1}
    assert not guard.refusal("mouse_click", args)
    guard.record("mouse_click", args, "clicked")
    guard.record("wait_for_ui", {}, "timeout after 1s")
    guard.record("screen_map", {}, "fresh view")
    assert guard.refusal("mouse_click", {"name": "Send"})
    fake._items[2] = (10, 80, 60, 30, "Send")
    assert not guard.refusal("mouse_click", {"name": "Send", "near": "Order B"})
    assert not guard.refusal("mouse_click", {"id": 2})
    fake._items = {2: box}
    fake._ocr_ids = {2}
    assert not guard.refusal("mouse_click", {"id": 2})
    fake._ocr_ids.clear()
    fake._item_source = (object(), 43)
    assert not guard.refusal("mouse_click", {"id": 2})

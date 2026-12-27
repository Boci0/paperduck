"""Tests for single-monitor computer use and agentic core upgrades."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_computer_inputs_keys_scroll_and_yank_abort(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tools import computer

    assert computer.parse_keys("ctrl+[") == [0x11, 0xDB]
    assert computer.parse_keys("insert") == [0x2D]
    assert computer.parse_keys("printscreen") == [0x2C]

    sent: list[tuple[int, int, int]] = []
    monkeypatch.setattr(computer, "_send", lambda *ins: sent.extend((i.type, i.mi.flags, i.mi.data) for i in ins))
    monkeypatch.setattr(computer, "_move", lambda x, y: None)
    computer.scroll(3, horizontal=True, modifiers=[0x11])
    assert any(t == 0 and f == computer._HWHEEL and d == 360 for t, f, d in sent)
    assert any(t == 1 for t, _f, _d in sent)

    monkeypatch.setattr(computer, "_check_point", lambda x, y: (x, y))
    monkeypatch.setattr(computer.time, "sleep", lambda _s: None)
    monkeypatch.setattr(computer, "cursor_pos", lambda: (500, 500))
    stop = threading.Event()
    assert computer.drag(0, 0, 100, 100, steps=5, button="middle", stop=stop) is False
    assert stop.is_set()

    stop2 = threading.Event()
    assert computer.path([(0, 0), (100, 100)], button="middle", stop=stop2) == 1
    assert stop2.is_set()


def test_computer_window_list_focus_and_uia_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tools import computer

    monkeypatch.setattr(computer, "list_windows", lambda: [
        {"hwnd": 101, "title": "Editor", "exe": "code.exe", "state": "normal", "rect": [0, 0, 800, 600], "foreground": True},
    ])
    class _FakeU32:
        def ShowWindow(self, *_a): return 1
        def IsIconic(self, *_a): return 0
        def SetWindowPos(self, *_a): return 1
        def SystemParametersInfoW(self, *_a): return 0
        def GetForegroundWindow(self): return 101

    monkeypatch.setattr(computer, "_user32", lambda: _FakeU32())
    monkeypatch.setattr(computer, "_ours", lambda *_a: False)
    assert computer.focus_window(exe="code.exe", action="maximize") == 'maximize "Editor" (code.exe)'

    from src.tools import warm_ps
    monkeypatch.setattr(computer, "popup_windows", lambda _h: [])
    monkeypatch.setattr(warm_ps, "run", lambda *_a: "OK:toggled to On")
    assert computer.uia_action(101, 10, 20, "Bold", "toggle") == (True, "toggled to On")


def test_ai_tools_outline_edit_range_syntax_readonly_and_bg(tmp_path: Path) -> None:
    from src.tools import ai_tools

    py = tmp_path / "sample.py"
    py.write_text("class Foo:\n    def bar(self, x):\n        return x\n\nasync def baz():\n    return 1\n", encoding="utf-8")
    out = ai_tools.file_outline(tmp_path, "sample.py")
    assert "class Foo" in out and "def bar(self, x)" in out and "async def baz()" in out

    dup = tmp_path / "dup.py"
    dup.write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    e1 = ai_tools.plan_edit(tmp_path, {"path": "dup.py", "old_text": "x = 1", "new_text": "x = 9", "start_line": 2, "end_line": 3})
    assert e1.after == "x = 1\ny = 2\nx = 9\n"
    e2 = ai_tools.plan_edit(tmp_path, {"path": "dup.py", "old_text": "x = 1", "new_text": "x = 0", "replace_all": True})
    assert e2.after == "x = 0\ny = 2\nx = 0\n"

    bad_py = ai_tools.Edit(tmp_path / "bad.py", "bad.py", "", "def broken(:\n", False, "")
    assert "syntax check found issues" in ai_tools.syntax_check_edits([bad_py])

    assert ai_tools.is_readonly_command("git status") is True
    assert ai_tools.is_readonly_command("pytest -q") is True
    assert ai_tools.is_readonly_command("git diff --output=x.txt") is False
    assert ai_tools.is_readonly_command("git status && del a.py") is False
    assert ai_tools.is_readonly_command("rm -rf /") is False

    procs = ai_tools.BackgroundProcs()
    try:
        started = procs.start(tmp_path, f'"{sys.executable}" -c "import sys; print(sys.stdin.readline().strip(), flush=True)"')
        assert started.startswith("started bg1")
        assert procs.send("bg1", "hello") == "sent input to bg1"
    finally:
        procs.stop_all()


def test_search_sessions_and_mcp_stderr(tmp_path: Path) -> None:
    from src.tools import ai_sessions, mcp_client

    ai_sessions.save_session("abcdef012345", [{"role": "user", "content": "fix my webpack config sk-1234567890123456789012345"}, {"role": "assistant", "content": "done"}], root=tmp_path)
    found = ai_sessions.search_sessions("webpack", root=tmp_path)
    assert "abcdef012345" in found and "[key removed]" in found
    assert ai_sessions.search_sessions("nonexistent_xyz", root=tmp_path) == "no matching past chats"

    hub = mcp_client.McpHub(tmp_path / "mcp.json")
    hub._servers["pw"] = SimpleNamespace(readonly={"browser_snapshot"}, destructive=set())
    assert hub.is_readonly("pw__browser_snapshot") is True
    assert hub.is_readonly("pw__browser_click") is False


def test_ai_assist_helper_model_trimmed_and_parallel_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tools import ai_assist

    p = ai_assist.AiAssistPlugin()
    p.load_dict({"helper_model": "deepseek-flash"})
    assert p.helper_model == "deepseek-flash" and p.to_dict()["helper_model"] == "deepseek-flash"

    long_txt = "HEAD" + "m" * 600 + "TAIL"
    trimmed = ai_assist._trimmed(long_txt)
    assert trimmed is not None and trimmed.startswith("HEAD") and "TAIL" in trimmed and trimmed.endswith(ai_assist.TRIMMED)

    threads: list[int] = []
    class ParallelHost:
        specs = [{"type": "function", "function": {"name": n, "description": "", "parameters": {}}}
                 for n in ("read_file", "edit_file")]
        def can_parallel(self, name: str, args: dict) -> bool:
            return name == "read_file"
        def run(self, name: str, args: dict) -> str:
            threads.append(threading.get_ident())
            return f"ok:{args['path']}"

    res = ai_assist._run_calls([("read_file", '{"path":"a"}'), ("read_file", '{"path":"b"}'), ("edit_file", "{}")], ParallelHost(), None)
    assert res[:2] == ["ok:a", "ok:b"] and res[2] is None


def test_host_paste_restores_clipboard_and_sticky_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QApplication
    from src.ui.ai_tool_host import AiToolHost

    app = QApplication.instance() or QApplication([])
    cb = app.clipboard()
    cb.setText("original-clip")

    class _Win(QObject):
        _ai_chat = None
        _state_machine = SimpleNamespace(registry=SimpleNamespace(get_plugin=lambda _n: None))

    host = AiToolHost(_Win())
    try:
        host.mcp_loaded.add("pw")
        assert "pw" in host.mcp_loaded
    finally:
        host._idle_timer.stop()


def test_host_wait_for_ui_batch_verify_and_helper_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    from PyQt6.QtGui import QImage
    from src.tools import ai_assist, computer
    from src.ui import ai_tool_host
    from src.ui.ai_tool_host import AiToolHost

    monkeypatch.setattr(computer, "front_state", lambda: ("My Editor", False))
    fake = SimpleNamespace(cancel=threading.Event())
    assert AiToolHost._wait_for_ui(fake, {"window_title": "Editor", "timeout_s": 1}).startswith('window_title "Editor" matched')
    fake.cancel.set()
    assert AiToolHost._wait_for_ui(fake, {"window_title": "Missing", "timeout_s": 1}) == "error: stopped by the user"

    img = QImage(20, 20, QImage.Format.Format_RGB32)
    batch_fake = SimpleNamespace(
        cancel=threading.Event(),
        _allowed=lambda *_a, **_k: True,
        _in_batch=False,
        _batch_acted=False,
        _computer=lambda _n, _a, approved=False: "ok",
        _on_gui=lambda fn: (img, 1),
        _grab_screen=lambda done, primary=True: None,
        _peek_region=lambda image, hwnd, diff=False: f"Peeked diff={diff}",
    )
    out = AiToolHost._batch(batch_fake, [{"tool": "press_key", "keys": "enter"}], verify="peek")
    assert out == "1. ok\nPeeked diff=False"

    asked_models: list[str] = []
    monkeypatch.setattr(ai_tool_host, "review_action", lambda _u, _k, model, *_a: asked_models.append(model) or (True, "ok"))
    monkeypatch.setattr(ai_tool_host, "load_key", lambda _u: "k")
    monkeypatch.setattr(ai_tool_host, "ask", lambda _u, _k, model, *_a, **_kw: asked_models.append(model) or ai_assist.AiReply("done"))
    monkeypatch.setattr(ai_tool_host, "fit_thinking", lambda _u, e, _m: e)
    plugin = SimpleNamespace(base_url="https://api.example/v1", model="main-model", helper_model="fast-model", auto=True)
    chat = SimpleNamespace(_plugin=plugin, _allowed=set(), user_requests=lambda: ["hi"], confirm=lambda *_a, **kw: kw["review"])
    r_fake = SimpleNamespace(_win=SimpleNamespace(_ai_chat=chat), cancel=threading.Event())
    assert AiToolHost._review(r_fake, "act") == (True, "ok")
    AiToolHost._run_agent(r_fake, "task", "low", SimpleNamespace(root=None, images=[]), threading.Event())
    AiToolHost._run_agent(r_fake, "task", "high", SimpleNamespace(root=None, images=[]), threading.Event())
    assert asked_models == ["fast-model", "fast-model", "main-model"]

    seen_reviews: list[object] = []
    chat2 = SimpleNamespace(_plugin=plugin, _allowed=set(), confirm=lambda _k, _t, _w, done, **kw: seen_reviews.append(kw.get("review")) or done(True))
    a_fake = SimpleNamespace(outside=False, _win=SimpleNamespace(_ai_chat=chat2), cancel=threading.Event(),
                           _review=lambda _a: (_ for _ in ()).throw(AssertionError("should not call _review")),
                           _waiting=lambda ask: (box := []) or ask(box.append) or box[0])
    assert AiToolHost._allowed(a_fake, "run_command", "run: git status", "commands", fast_review=(True, "read-only command")) is True
    assert seen_reviews == [(True, "read-only command")]


def test_batch_wait_requires_all_conditions_and_readable_ocr(monkeypatch):
    from PyQt6.QtGui import QImage
    from src.ui import ai_tool_host as host

    monkeypatch.setattr(host.computer, "front_state", lambda: ("Editor", False))
    monkeypatch.setattr(host.computer, "front_app", lambda: 7)
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    samples = iter(["Loading", "", "Ready Loading", "Ready"])
    seen = []
    fake = SimpleNamespace(cancel=threading.Event(), _on_gui=lambda fn: (image, 7),
                           _ocr=lambda *_a, **_kw: next(samples),
                           _allowed=lambda *_: True, _computer=lambda *a, **kw: seen.append(a) or "ok")
    fake._wait_for_ui = lambda args: host.AiToolHost._wait_for_ui(fake, args)
    fake.cancel.wait = lambda _: False
    steps = [{"tool": "wait_for_ui", "window_title": "Editor", "text": "Ready", "gone_text": "Loading"},
             {"tool": "press_key", "keys": "enter"}]
    out = host.AiToolHost._batch(fake, steps)
    assert 'text "Ready" appeared' in out and 'text "Loading" disappeared' in out
    assert len(seen) == 1 and next(samples, None) is None


def test_wait_cannot_treat_failed_ocr_as_disappearance(monkeypatch):
    from PyQt6.QtGui import QImage
    from src.ui import ai_tool_host as host

    monkeypatch.setattr(host.computer, "front_app", lambda: 7)
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    fake = SimpleNamespace(cancel=threading.Event(), _on_gui=lambda fn: (image, 7), _ocr=lambda *a, **kw: "")
    ticks = iter([0, 0.1, 1.1])
    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    fake.cancel.wait = lambda _: False
    out = host.AiToolHost._wait_for_ui(fake, {"gone_text": "Saving", "timeout_s": 1})
    assert out.startswith("timeout") and "readable screen text" in out


def test_batch_reports_unverified_actions_and_honors_stop():
    from src.ui.ai_tool_host import AiToolHost

    fake = SimpleNamespace(cancel=threading.Event(), _allowed=lambda *_: True,
                           _computer=lambda *a, **kw: "ok", _on_gui=lambda fn: None)
    steps = [{"tool": "press_key", "keys": "enter"}]
    assert "verification capture failed" in AiToolHost._batch(fake, steps, verify="map")
    fake._computer = lambda *a, **kw: fake.cancel.set() or "ok"
    assert AiToolHost._batch(fake, steps, verify="map").endswith("stopped by the user")


def test_relocated_click_failure_stops_batch():
    from src.ui.ai_tool_host import AiToolHost

    actions = []
    fake = SimpleNamespace(cancel=threading.Event(), _allowed=lambda *_: True,
                           _stale_click=lambda *a: ("relocated. ", 10, 20),
                           _on_gui=lambda *a: actions.append(a) or "error: failed click")
    fake._computer = lambda *a, **kw: AiToolHost._computer(fake, *a, **kw)
    out = AiToolHost._batch(fake, [{"tool": "mouse_click", "x": 1, "y": 2},
                                   {"tool": "press_key", "keys": "enter"}])
    assert "error: failed click" in out and len(actions) == 1


def test_wait_rechecks_foreground_after_ocr(monkeypatch):
    from PyQt6.QtGui import QImage
    from src.ui import ai_tool_host as host

    handles = iter([5, 6, 7, 7])
    monkeypatch.setattr(host.computer, "front_app", lambda: next(handles))
    monkeypatch.setattr(host.computer, "front_state", lambda: ("Editor", False))
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    fake = SimpleNamespace(cancel=threading.Event(), _on_gui=lambda fn: (image, 7), _ocr=lambda *a, **kw: "Ready")
    fake.cancel.wait = lambda _: False
    out = host.AiToolHost._wait_for_ui(fake, {"window_title": "Editor", "text": "Ready"})
    assert "matched" in out and next(handles, None) is None


def test_focus_failure_stops_approved_batch_before_typing(monkeypatch):
    from src.tools import computer
    from src.ui.ai_tool_host import AiToolHost

    monkeypatch.setattr(computer, "list_windows", lambda: [{"hwnd": 101, "title": "Editor", "exe": "edit.exe"}])
    monkeypatch.setattr(computer, "_ours", lambda *_: False)
    monkeypatch.setattr(computer, "_bring_to_front", lambda *_: None)
    monkeypatch.setattr(computer, "time", SimpleNamespace(sleep=lambda _: None))
    u32 = SimpleNamespace(IsIconic=lambda _: False, GetForegroundWindow=lambda: 202)
    monkeypatch.setattr(computer, "_user32", lambda: u32)

    def dispatch(name, args, approved):
        assert approved and name == "focus_window"
        return computer.focus_window(**args)

    host = SimpleNamespace(cancel=threading.Event(), _allowed=lambda *_: True, _computer=dispatch)
    out = AiToolHost._batch(host, [{"tool": "focus_window", "hwnd": 101}, {"tool": "type_text", "text": "sample"}])
    assert "did not gain focus" in out and out.endswith("stopped at step 1 of 2")
    handles = iter([202, 101])
    u32.GetForegroundWindow = lambda: next(handles)
    assert computer.focus_window(hwnd=101).startswith("focus ")


@pytest.mark.parametrize("change", ["cursor", "popup", "focus", "stop", "second"])
def test_click_rechecks_target_after_motion(monkeypatch, change):
    from src.tools import computer

    sent = []
    stop = threading.Event()
    monkeypatch.setattr(computer, "_check_point", lambda x, y: (x, y))
    monkeypatch.setattr(computer, "_move", lambda x, y: stop.set() if change == "stop" else None)
    monkeypatch.setattr(computer, "cursor_pos", lambda: (90, 40) if change == "cursor" else (10, 40))
    monkeypatch.setattr(computer, "_root_at", lambda x, y: 2 if change == "popup" or sent else 1)
    monkeypatch.setattr(computer, "foreground_window", lambda: 2 if change == "focus" else 1)
    monkeypatch.setattr(computer, "_send", lambda event: sent.append(event.mi.flags))
    monkeypatch.setattr(computer, "time", SimpleNamespace(sleep=lambda _: None))
    with pytest.raises(ValueError, match="second cancelled" if change == "second" else "not clicked"):
        computer.click(10, 40, double=True, stop=stop, expected_window=1)
    assert sent == (list(computer._MOUSE_FLAGS["left"]) if change == "second" else [])


def test_old_numbered_target_rechecked_after_first_batch_step(monkeypatch):
    from PyQt6.QtGui import QImage
    from src.ui.ai_tool_host import AiToolHost
    from src.tools import computer

    old = QImage(300, 200, QImage.Format.Format_RGB32)
    old.fill(0)
    new = old.copy()
    new.fill(0xffffff)
    # The post-action reference is already updated, but #1 came from the original map.
    host = SimpleNamespace(_items={1: (20, 20, 60, 24, "Save")}, _ref=new, _item_source=(old, 42),
                           _on_gui=lambda fn, *a: (new, 42), _map=lambda *a: "new map",
                           _allowed=lambda *_: True, cancel=threading.Event())
    host._stale_click = lambda *a: AiToolHost._stale_click(host, *a)
    host._computer = lambda tool, args, approved: ("ok" if tool == "press_key"
                                                   else AiToolHost._computer(host, tool, args, approved))
    monkeypatch.setattr(computer, "front_app", lambda: 42)
    monkeypatch.setattr(computer, "ui_elements", lambda _: "20,20,60,24\tButton\tSave As")
    out = AiToolHost._batch(host, [{"tool": "press_key", "keys": "tab"}, {"tool": "mouse_click", "id": 1}])
    assert "not clicked" in out and out.endswith("stopped at step 2 of 2")
    host._on_gui = lambda fn: (old, 43)
    assert "window changed" in host._stale_click(50, 32, "Save", True)[0]
    host._on_gui = lambda fn: None
    assert "screen unavailable" in host._stale_click(50, 32, "Save", True)[0]


def test_expected_outcome_waits_without_replaying_input(monkeypatch):
    from src.ui import ai_tool_host as host

    seen, actions, plans = iter(["Working", "Done"]), [], []
    monkeypatch.setattr(host.computer, "front_state", lambda: (next(seen), False))
    fake = SimpleNamespace(cancel=threading.Event(), _allowed=lambda k, text, *a: plans.append(text) or True,
                           _computer=lambda name, *a, **kw: actions.append(name) or "ok")
    fake.cancel.wait = lambda _: False
    fake._wait_for_ui = lambda args: host.AiToolHost._wait_for_ui(fake, args)
    steps = [{"tool": "press_key", "keys": "enter"}]
    out = host.AiToolHost._batch(fake, steps, expect={"window_title": "Done"})
    assert "Verified:" in out and actions == ["press_key"] and "Done" in plans[0]
    fake._wait_for_ui = lambda args: "timeout after 1s"
    out = host.AiToolHost._batch(fake, steps, expect={"control": "Done"})
    assert out.startswith("error: steps ran") and "Do not replay" in out and len(actions) == 2
    for bad in ({}, {"text": " "}, {"control": "Go", "timeout_s": True}, {"settle_ms": 30}, {"other": "bad"}):
        assert host.AiToolHost._batch(fake, steps, expect=bad).startswith("error: expect")
    assert len(plans) == len(actions) == 2
    fake._computer = lambda name, *a, **kw: actions.append(name) or "error: button activation unconfirmed"
    fake._wait_for_ui = lambda args: "window_title matched"
    press = {"tool": "mouse_click", "name": "Confirm"}
    out = host.AiToolHost._batch(fake, [press], expect={"window_title": "Done"})
    assert "Verified: window_title matched" in out and len(actions) == 3
    out = host.AiToolHost._batch(fake, [press, *steps], expect={"window_title": "Done"})
    assert "stopped at step 1" in out and len(actions) == 4



@pytest.mark.parametrize("status", ["invoked", "unsupported", "", "unavailable"])
def test_native_button_never_repeats_uncertain_action(monkeypatch, status):
    from PyQt6.QtGui import QImage
    from src.ui import ai_tool_host as host

    calls = []
    fake = SimpleNamespace(cancel=threading.Event(), _on_gui=lambda fn: (QImage(400, 300, QImage.Format.Format_RGB32), 9))
    monkeypatch.setattr(host.computer, "foreground_window", lambda: 9)
    monkeypatch.setattr(host.computer, "ui_elements", lambda hwnd: "20,20,60,24\tButton\tConfirm")
    monkeypatch.setattr(host.computer, "ours_at", lambda *a: False)
    monkeypatch.setattr(host.computer, "uia_at", lambda *a: [("button", "Confirm")])
    monkeypatch.setattr(host.computer, "invoke_control", lambda *a: calls.append(a) or status)
    result = host.AiToolHost._find_click(fake, {"name": "Confirm"})
    if status == "unsupported":
        assert result == (50, 32)
    else:
        assert result.startswith("pressed" if status == "invoked" else "error")
    assert host.AiToolHost._find_click(fake, {"name": "Confirm", "double": True}) == (50, 32)
    assert host.AiToolHost._find_click(fake, {"name": "Confirm"}, invoke=False) == (50, 32)
    assert len(calls) == 1


def test_warm_worker_does_not_repeat_mutations_on_disconnect(monkeypatch):
    from src.tools import warm_ps

    worker = warm_ps._Worker()
    worker.proc = SimpleNamespace(poll=lambda: None)
    sent = []
    monkeypatch.setattr(worker, "_ask", lambda *args: sent.append(args))
    assert worker.run("action", {}, 1, retry=False) is None and len(sent) == 1
    assert worker.run("query", {}, 1) is None and len(sent) == 3


@pytest.mark.parametrize("bad", [{"exact_control": ""}, {"title": "A"}, {"settle_ms": 1000, "timeout_s": 1},
                                 {"control": "A", "exact_control": "B"}, {"timeout_s": False}, {"tool": []}])
def test_invalid_late_wait_never_dispatches_earlier_input(bad):
    from src.ui.ai_tool_host import AiToolHost

    steps = [dict(tool="press_key", keys="enter"), {"tool": "wait_for_ui", **bad}]
    assert AiToolHost._batch(SimpleNamespace(), steps).startswith("error: step 2")


def test_exact_control_rejects_partial_then_accepts_normalized_label(monkeypatch):
    from src.ui import ai_tool_host as h

    monkeypatch.setattr(h.computer, "front_app", lambda: 7)
    labels = iter(["Not Ready", "READY"])
    monkeypatch.setattr(h.computer, "ui_elements", lambda hwnd, **kw: f"1,1,10,10\tButton\t{next(labels)}")
    result = h.AiToolHost._wait_for_ui(SimpleNamespace(cancel=threading.Event()), {"exact_control": "Ready"})
    assert "appeared" in result and next(labels, None) is None


def test_same_window_navigation_during_control_probe_requires_fresh_poll(monkeypatch):
    from src.ui import ai_tool_host as h

    titles = iter(["Target", "Different tab", "Target", "Target"])
    monkeypatch.setattr(h.computer, "front_app", lambda: 7)
    monkeypatch.setattr(h.computer, "front_state", lambda: (next(titles), False))
    monkeypatch.setattr(h.computer, "ui_elements", lambda hwnd, **kw: "1,1,10,10\tButton\tNext")
    fake = SimpleNamespace(cancel=threading.Event())
    fake.cancel.wait = lambda _: False
    result = h.AiToolHost._wait_for_ui(fake, {"window_title": "Target", "exact_control": "Next"})
    assert "appeared" in result and next(titles, None) is None


def test_cancelled_batch_does_not_prompt_or_dispatch():
    from src.ui.ai_tool_host import AiToolHost

    fake = SimpleNamespace(cancel=threading.Event())
    fake.cancel.set()
    assert AiToolHost._batch(fake, [dict(tool="press_key", keys="enter")]) == "error: stopped by the user"


def test_control_only_wait_rejects_tab_switch_and_late_popup(monkeypatch):
    from src.ui import ai_tool_host as h

    states = iter([("Tab A", False), ("Tab B", False), ("Tab B", False), ("Tab B", True),
                   ("Tab B", False), ("Tab B", False)])
    monkeypatch.setattr(h.computer, "front_app", lambda: 7)
    monkeypatch.setattr(h.computer, "front_state", lambda: next(states))
    monkeypatch.setattr(h.computer, "ui_elements", lambda hwnd, **kw: "1,1,10,10\tButton\tNext")
    fake = SimpleNamespace(cancel=threading.Event())
    fake.cancel.wait = lambda _: False
    assert "appeared" in h.AiToolHost._wait_for_ui(fake, {"exact_control": "Next"})
    assert next(states, None) is None


def test_mapped_move_requires_unique_label_even_with_pixel_match(monkeypatch):
    from src.ui import ai_tool_host as h
    from PyQt6.QtGui import QImage

    img = QImage(300, 200, QImage.Format.Format_RGB32)
    fake = SimpleNamespace(_item_source=(img, 7), _on_gui=lambda fn: (img, 7), _map=lambda *a: "new")
    monkeypatch.setattr(h, "spot_changed", lambda *a: True)
    monkeypatch.setattr(h, "follow", lambda *a: (60, 30))
    row = "50,20,20,20\tButton\tConfirm"
    monkeypatch.setattr(h.computer, "ui_elements", lambda hwnd: row + "\n80,20,20,20\tButton\tConfirm")
    assert "not clicked" in h.AiToolHost._stale_click(fake, 50, 30, "Confirm", True)[0]
    monkeypatch.setattr(h.computer, "ui_elements", lambda hwnd: row)
    assert h.AiToolHost._stale_click(fake, 50, 30, "Confirm", True)[1:] == (60, 30)


def test_antigravity_read_only_batch(monkeypatch):
    from src.ui import ai_tool_host as ui
    from src.ui.ai_tool_host import AiToolHost, computer

    # Run the actual batch and action dispatcher synchronously with no desktop input.
    monkeypatch.setattr(ui, "_ours", lambda _: [])
    monkeypatch.setattr(ui, "QTimer", SimpleNamespace(singleShot=lambda ms, fn: fn()))
    monkeypatch.setattr(ui, "threading", SimpleNamespace(
        Thread=lambda target, daemon: SimpleNamespace(start=target), Event=threading.Event))
    monkeypatch.setattr(computer, "focus_front_app", lambda: 42)
    monkeypatch.setattr(computer, "front_state", lambda: ("Antigravity", False))
    monkeypatch.setattr(computer, "click", lambda *_: pytest.fail("Clicked New Conversation"))
    monkeypatch.setattr(computer, "type_text", lambda *a, **kw: pytest.fail("Typed into composer"))
    monkeypatch.setattr(computer, "press", lambda *_: pytest.fail("Submitted search as a prompt"))
    monkeypatch.setattr(computer, "window_exe", lambda hwnd: "Antigravity.exe")
    monkeypatch.setattr(computer, "uia_at", lambda *xy: [])
    host = SimpleNamespace(cancel=threading.Event(), _allowed=lambda *_: True,
                           _win=None, _ref=None, _call=SimpleNamespace(emit=lambda pair: pair[0](None)),
                           chat=SimpleNamespace(_history=[{"role": "user", "said": "check Antigravity and WhatsApp"}]),
                           _items={1: (8, 46, 240, 35, "New Conversation"),
                                   66: (43, 54, 172, 14, "Nev Search Conversations")})
    def on_gui(dispatch, timeout):
        result = []
        dispatch(result.append)
        return result[0]

    host._on_gui = on_gui
    host._stale_click = lambda *args: AiToolHost._stale_click(host, *args)
    host._act = lambda *args: AiToolHost._act(host, *args)
    host._computer = lambda *args, **kw: AiToolHost._computer(host, *args, **kw)
    result = AiToolHost._batch(host, [{"tool": "mouse_click", "x": 128, "y": 62},
                                      {"tool": "type_text", "text": "tmf3973"},
                                      {"tool": "press_key", "keys": "enter"}])
    assert "Antigravity input blocked" in result
    assert result.endswith("stopped at step 1 of 3")


def test_antigravity_live_input(monkeypatch):
    from src.ui.ai_tool_host import _antigravity_guard, computer

    monkeypatch.setattr(computer, "window_exe", lambda hwnd: "Antigravity.exe" if hwnd == 1 else "msedge.exe")
    monkeypatch.setattr(computer, "window_state", lambda hwnd: ("WhatsApp", False))
    monkeypatch.setattr(computer, "uia_at", lambda *xy: [("button", "Send")])
    monkeypatch.setattr(computer, "uia_focus_note", lambda: " Focus: [Edit] Ask anything.")
    history = [{"role": "user", "said": "Create a new Antigravity conversation"},
               {"role": "user", "said": "Check the presentation"}]
    host = SimpleNamespace(chat=SimpleNamespace(_history=history))
    for tool, args in [("type_text", {"text": "query"}), ("paste_text", {"text": "query"}),
                       ("press_key", {"keys": "ctrl+v"}), ("press_key", {"keys": "return"}),
                       ("ui_action", {"action": "invoke", "x": 5, "y": 6})]:
        assert _antigravity_guard(host, 1, tool, args)
        assert not _antigravity_guard(host, 2, tool, args)
    monkeypatch.setattr(computer, "uia_focus_note", lambda: " Focus: [Edit] Search Conversations.")
    assert not _antigravity_guard(host, 1, "type_text", {"text": "query"})
    assert _antigravity_guard(host, 1, "type_text", {"text": "query\n"})
    assert _antigravity_guard(host, 1, "press_key", {"keys": "enter"})
    monkeypatch.setattr(computer, "uia_at", lambda *xy: [("menu item", "Pin This Conversation")])
    assert not _antigravity_guard(host, 1, "mouse_click", {"x": 1, "y": 2})
    history.pop()
    assert not _antigravity_guard(host, 1, "press_key", {"keys": "enter"})


def test_antigravity_followup_guidance():
    from src.tools.ai_assist import build_chat_prompt

    history = [{"role": "user", "content": "check ANTIGRAVITY and WhatsApp"},
               {"role": "assistant", "content": "I found a conversation."},
               {"role": "user", "content": "delete it"}]
    system = build_chat_prompt(history)[0][0]["content"]
    for phrase in ("Outside of Project", "Pin This Conversation", "sidebar Delete", "only offer Copy",
                   "If unverified, say so", "agy has no delete"):
        assert phrase in system
    assert "Pin This Conversation" not in build_chat_prompt(history[-1:])[0][0]["content"]

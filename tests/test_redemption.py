"""Offline submission, observation and bounded recovery tests."""
import threading
from types import SimpleNamespace

import pytest
from PyQt6.QtGui import QImage

from scripts import redemption_sim as sim
from src.tools import ai_assist as ai
from src.tools.redemption import Redemptions, fingerprint, receipt, submission
from src.ui import ai_tool_host as ui


def test_scripted_twenty_item_workflow():
    sim.offline()


@pytest.mark.parametrize("outcome,line", sim.CASES[:-1])
def test_receipt_matching(outcome, line):
    assert receipt(["  " + line.upper() + "  "]) == outcome


def test_no_false_success():
    assert not receipt(["Not redeemed successfully", "Code expired yesterday?", "Redeem", "Invalid", "Success"])
    assert receipt(["Code expired", "Code redeemed successfully"]) == "ambiguous"


def test_stale_or_ambiguous_receipt_never_submits(monkeypatch):
    monkeypatch.setattr(ui.computer, "front_state", lambda: ("Desk", False))
    monkeypatch.setattr(ui.computer, "foreground_window", lambda: 42)
    monkeypatch.setattr(ui.login_vault, "typed_password_shown", lambda: False)
    rows = ["1,1,10,10\tText\tCode expired", "1,1,10,10\tText\tInvalid code"]
    monkeypatch.setattr(ui.computer, "ui_elements", lambda *a, **kw: "\n".join(rows))
    actions = []
    host = SimpleNamespace(redemptions=Redemptions(), cancel=threading.Event(), _allowed=lambda *a: True,
                           _computer=lambda name, *a, **kw: actions.append(name) or "ok")
    host._receipt = lambda *a, **kw: ui.AiToolHost._receipt(host, *a, **kw)
    steps = [dict(tool="type_text", text="ONE"), dict(tool="press_key", keys="enter")]
    for _ in range(2):
        result = ui.AiToolHost._batch(host, steps, expect=dict(window_title="Desk", redemption="uia"))
        assert "No submission sent" in result and host._pointer_target is None
        rows.pop()
    assert not actions and not host.redemptions.items


def test_stop_and_window_change_during_ocr(monkeypatch):
    monkeypatch.setattr(ui.computer, "foreground_window", lambda: 42)
    monkeypatch.setattr(ui.login_vault, "typed_password_shown", lambda: False)
    host = SimpleNamespace(cancel=threading.Event(), _on_gui=lambda *a, **kw: QImage(5, 5, QImage.Format.Format_RGB32),
                           _ocr=lambda *a, **kw: "Code expired")
    target = (42, ("Desk", False))
    states = iter([target[1], ("Other tab", False)])
    monkeypatch.setattr(ui.computer, "front_state", lambda: next(states))
    assert ui.AiToolHost._receipt(host, target, "ocr", 2) == "uncertain"
    monkeypatch.setattr(ui.computer, "front_state", lambda: target[1])
    assert ui.AiToolHost._receipt(host, target, "ocr", 2) == "expired"
    host._ocr = lambda *a, **kw: host.cancel.set() or "Code expired"
    assert ui.AiToolHost._receipt(host, target, "ocr", 2) == "uncertain"


def test_reject_bad_tracking_before_approval():
    steps = [dict(tool="type_text", text="ONE"), dict(tool="press_key", keys="enter")]
    fake = SimpleNamespace(cancel=threading.Event())
    for expect in [dict(redemption=True), dict(redemption="uia"), dict(redemption="ocr", window_title="D", text="x")]:
        assert ui.AiToolHost._batch(fake, steps, expect=expect).startswith("error")
    assert submission(steps) == fingerprint("one")
    assert not submission(steps * 2)
    assert not submission([steps[0], dict(tool="mouse_click", double=True)])


def test_recovery_ignores_cosmetic_action_changes():
    guard = ai._UIRecovery()
    for i in range(3):
        args = dict(steps=[dict(tool="wait", ms=i+100), dict(tool="mouse_click", x=90, y=100)])
        assert not guard.refusal("computer_batch", args)
        guard.record("computer_batch", args, "clicked")
    assert "repeated clicks" in guard.refusal("mouse_click", dict(y=100, x=90))
    guard.record("wait_for_ui", {"exact_control": "Done"}, 'control "Done" appeared')
    assert not guard.refusal("mouse_click", dict(y=100, x=90))
    guard.record("computer_batch", dict(steps=[dict(tool="type_text", text="ABC")]), "error: steps ran but unconfirmed")
    assert "already ran" in guard.refusal("paste_text", dict(text="abc"))


def test_receipt_book_is_scoped_and_does_not_expose_values():
    book = Redemptions()
    book.items[fingerprint("EXAMPLE")] = "expired"
    assert "expired" in book.duplicate([dict(tool="ui_action", action="set_value", value="Example")])
    assert "EXAMPLE" not in book.report()
    assert not Redemptions().duplicate([dict(tool="type_text", text="EXAMPLE")])

"""Reversible answers: the snapshot taken before an answer's first edit is one click away."""

from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist, checkpoints
from src.ui.ai_chat import AiChat, _ClickLabel


_APP = None


def _chat() -> AiChat:
    global _APP
    _APP = QApplication.instance() or QApplication([])  # kept alive: a garbage-collected QApplication crashes Qt
    return AiChat(ai_assist.AiAssistPlugin())


def test_undo_link_restores_the_answers_checkpoint(monkeypatch) -> None:
    chat = _chat()
    checkpoint = SimpleNamespace(id="abc123", root=None)
    chat._tool_host = SimpleNamespace(checkpoint=checkpoint, approve_s=0)
    calls: list[object] = []
    monkeypatch.setattr(checkpoints, "revert_checkpoint",
                        lambda cp: calls.append(cp) or "reverted checkpoint abc123 (removed 1 new file(s))")

    row, _label = chat._add_row("assistant", "edited three files", markdown=True)
    chat._add_undo_row(row)
    link = [w for w in row.findChildren(_ClickLabel) if w.text() == "Undo file changes"][0]
    link.clicked.emit()

    assert calls == [checkpoint]
    assert chat._tool_host.checkpoint is None  # one undo per answer
    assert link.text() == "Undone"


def test_undo_failure_is_reported_and_does_not_raise(monkeypatch) -> None:
    chat = _chat()
    checkpoint = SimpleNamespace(id="def456", root=None)
    chat._tool_host = SimpleNamespace(checkpoint=checkpoint, approve_s=0)
    monkeypatch.setattr(checkpoints, "revert_checkpoint", lambda _cp: "error: git reset failed: dirty index")

    row, _label = chat._add_row("assistant", "edited files", markdown=True)
    chat._add_undo_row(row)
    link = [w for w in row.findChildren(_ClickLabel) if w.text() == "Undo file changes"][0]
    link.clicked.emit()

    assert link.text() == "Undo failed"

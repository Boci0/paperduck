"""Unit tests for the Hydrogen low-effort power-maximizing agentic harness upgrades."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication

from src.tools import ai_assist, ai_tools
from src.tools.agents import EXPLORER_TOOLS, READ_TOOLS, ReadOnlyHost
from src.tools.memory_store import MemoryStore
from src.ui.ai_tool_host import AiToolHost


def test_read_symbol_and_find_references(tmp_path: Path) -> None:
    (tmp_path / "billing.py").write_text(
        "class User:\n"
        "    def tax(self):\n"
        "        return 1\n\n"
        "class Invoice:\n"
        "    def tax(self):\n"
        "        return 2\n",
        encoding="utf-8",
    )
    (tmp_path / "app.py").write_text("from billing import Invoice\nprint(Invoice().tax())\n", encoding="utf-8")
    (tmp_path / ".env").write_text("tax=secret\n", encoding="utf-8")
    (tmp_path / "widget.ts").write_text("export function renderCard(x: number) {\n  return x + 1;\n}\n", encoding="utf-8")

    # Ambiguous bare name lists qualified choices; qualified name returns exact lines
    ambig = ai_tools.read_symbol(tmp_path, {"path": "billing.py", "symbol": "tax"})
    assert "multiple matches" in ambig and "User.tax" in ambig and "Invoice.tax" in ambig
    exact = ai_tools.read_symbol(tmp_path, {"path": "billing.py", "symbol": "Invoice.tax"})
    assert "6:     def tax(self):" in exact and "7:         return 2" in exact
    assert "error: that looks like a secrets file" in ai_tools.read_symbol(tmp_path, {"path": ".env", "symbol": "tax"})
    ts = ai_tools.read_symbol(tmp_path, {"path": "widget.ts", "symbol": "renderCard"})
    assert "1: export function renderCard" in ts

    refs = ai_tools.find_references(tmp_path, {"symbol": "tax"})
    assert "Definitions:" in refs and "Usages:" in refs
    assert "billing.py:2:" in refs and "app.py:2:" in refs and ".env" not in refs

    assert "read_symbol" in EXPLORER_TOOLS and "find_references" in EXPLORER_TOOLS
    assert "read_symbol" not in READ_TOOLS


def test_traceback_context_note_quotes_project_frames_only(tmp_path: Path) -> None:
    src = tmp_path / "calc.py"
    src.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 20)), encoding="utf-8")
    scratch = tmp_path / "scratch.py"
    scratch.write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("KEY=123\n", encoding="utf-8")
    outside = tmp_path.parent / "outside.py"
    outside.write_text("secret = 1\n", encoding="utf-8")

    out = (
        f'File "{outside}", line 1, in <module>\n'
        f'File "{tmp_path / ".env"}", line 1, in <module>\n'
        f'File "{scratch}", line 1, in <module>\n'
        f'File "{src}", line 10, in run\n'
        "ValueError: boom"
    )
    note = ai_tools.traceback_context_note(out, tmp_path, exclude=scratch)
    assert "calc.py:10" in note and ">>> 10: line_10 = 10" in note
    assert "outside.py" not in note and ".env" not in note and "scratch.py" not in note


def test_forgiving_edit_matching_and_ambiguous_line_numbers(tmp_path: Path) -> None:
    p = tmp_path / "mod.py"
    p.write_text("def a():\n    x = 1\n    y = 2\n    return x + y\n", encoding="utf-8")

    # Line-number prefix strip fallback
    e1 = ai_tools.plan_edit(tmp_path, {
        "path": "mod.py",
        "old_text": "2:     x = 1\n3:     y = 2",
        "new_text": "2:     x = 10\n3:     y = 20",
    })
    assert not ai_tools.apply_edit(e1).startswith("error")
    assert "    x = 10\n    y = 20\n" in p.read_text("utf-8")

    # Unique whitespace/indentation-normalized fallback
    e2 = ai_tools.plan_edit(tmp_path, {
        "path": "mod.py",
        "old_text": "x = 10\ny = 20",
        "new_text": "x = 100\ny = 200",
    })
    ai_tools.apply_edit(e2)
    assert "    x = 100\n    y = 200\n" in p.read_text("utf-8")

    # Ambiguous match lists exact line numbers
    dup = tmp_path / "dup.py"
    dup.write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at lines 1, 3"):
        ai_tools.plan_edit(tmp_path, {"path": "dup.py", "old_text": "x = 1", "new_text": "x = 2"})

    # Mixed CRLF/LF preserved with whitespace fallback
    mixed = tmp_path / "mixed.py"
    mixed.write_bytes(b"def f():\r\n    alpha = 1\n    beta = 2\r\n")
    e3 = ai_tools.plan_edit(tmp_path, {
        "path": "mixed.py",
        "old_text": "alpha = 1\nbeta = 2",
        "new_text": "alpha = 9\nbeta = 8",
    })
    ai_tools.apply_edit(e3)
    assert mixed.read_bytes() == b"def f():\r\n    alpha = 9\r\n    beta = 8\r\n"


def test_syntax_check_edits_py_compile_and_ps1(tmp_path: Path) -> None:
    bad_py = ai_tools.Edit(tmp_path / "bad.py", "bad.py", "", "return 1\n", False, "")
    assert "return" in ai_tools.syntax_check_edits([bad_py])

    bad_ps1 = ai_tools.Edit(tmp_path / "bad.ps1", "bad.ps1", "", "if ($true) {\n  Write-Output 'hi'\n", False, "")
    assert "unclosed '{'" in ai_tools.syntax_check_edits([bad_ps1])

    com_ps1 = ai_tools.Edit(tmp_path / "com.ps1", "com.ps1", "", "$doc.Close(0)\n", False, "")
    assert "[ref]0" in ai_tools.syntax_check_edits([com_ps1])


def test_strict_verify_gate_and_multi_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ai_tools.is_inspection_command("git status")
    assert ai_tools.is_inspection_command("git diff --stat")
    assert ai_tools.is_inspection_command("dir /b")
    assert not ai_tools.is_inspection_command(".venv\\Scripts\\pytest.exe -q")
    assert not ai_tools.is_inspection_command("git status && pytest")

    (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
    (tmp_path / ".venv" / "Scripts" / "pytest.exe").write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    _app = QApplication.instance() or QApplication([])
    host = AiToolHost(QObject())
    host._project = lambda: tmp_path  # type: ignore[method-assign]
    monkeypatch.setattr(host, "_allowed", lambda *a, **k: True)
    host.edit_gen = 1
    host.edited_code_files = ["src/app.py"]

    assert "tests/test_app.py" in host.verify_open

    # Inspection command must NOT clear verified_gen
    monkeypatch.setattr("src.ui.ai_tool_host.run_command", lambda *_a, **_k: "exit code 0\nnothing to commit")
    host._run_exec("run_command", {"command": "git status"})
    assert host.verified_gen == 0 and host.verify_open != ""

    # Test command clears verified_gen
    host._run_exec("run_command", {"command": ".venv\\Scripts\\pytest.exe -q"})
    assert host.verified_gen == 1 and host.verify_open == ""

    # Multi-push re-arms when edit_gen advances
    class FakeHost:
        specs = [{"type": "function", "function": {"name": "edit_file", "description": "d", "parameters": {}}}]

        def __init__(self) -> None:
            self.edit_gen = 1
            self.verified_gen = 0

        @property
        def verify_open(self) -> str:
            return "unverified edits" if self.edit_gen > self.verified_gen else ""

        def run(self, _name: str, _args: dict) -> str:
            self.edit_gen += 1
            return "edited"

    fh = FakeHost()
    replies = iter([
        {"choices": [{"message": {"role": "assistant", "content": "Done 1."}}]},
        {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "function": {"name": "edit_file", "arguments": "{}"}}]}}]},
        {"choices": [{"message": {"role": "assistant", "content": "Done 2."}}]},
        {"choices": [{"message": {"role": "assistant", "content": "Still unverified."}}]},
    ])
    monkeypatch.setattr(ai_assist, "_request", lambda *_a, **_k: next(replies))
    reply = ai_assist._post("https://api.example/v1", "k", "m", [{"role": "user", "content": "go"}], "off", 5, True, fh, web=False)
    assert reply.text == "Still unverified." and reply.wire == []


def test_modular_guidance_state_anchor_compaction_and_memory_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _app = QApplication.instance() or QApplication([])
    host = AiToolHost(QObject())
    out = host.run("search_tools", {"group": "canvas_design"})
    assert "layout_check" in out and "[Canvas & Layout Rules:" in out
    assert "[Canvas & Layout Rules:" in host.active_guidance()

    host.edit_gen = 1
    host.edited_code_files = ["a.py"]
    host.open_tasks = 2
    anchor = host.state_anchor()
    assert anchor.startswith("[Paperduck state:") and "edited a.py" in anchor and "open tasks: 2" in anchor

    # Lossless compaction includes tool summary
    msgs = ai_assist._compact_messages([
        {"role": "user", "content": "fix bug"},
        {"role": "assistant", "content": "Fixed.", "tools": [("edit_file(a.py)", "edited a.py (+1 -1)")]},
    ])
    assert "[Tools run" in msgs[1]["content"] and "edit_file(a.py)" in msgs[1]["content"]

    # Auto-recall of omitted non-project scoped notes while keeping other projects isolated
    mem = tmp_path / "memory.md"
    store = MemoryStore(mem)
    store.add_fact("Prefer dark borders in Canva", fact_type="preference", scope="topic:canva")
    store.add_fact("Beta uses port 8002", fact_type="environment", scope="project:beta")
    block = store.prompt_block("canva poster design")
    assert "Prefer dark borders in Canva" in block
    assert "Beta uses port 8002" not in block


def test_screen_map_annotate_default_tool_aliases_and_eval_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PyQt6.QtGui import QImage
    from scripts.self_improve import BenchHost

    _app = QApplication.instance() or QApplication([])
    host = AiToolHost(QObject())
    host.activate_groups(["computer_control"])
    seen_annotate: list[bool] = []
    monkeypatch.setattr(host, "_on_gui", lambda *_a, **_k: (QImage(100, 100, QImage.Format.Format_RGB32), 1))
    monkeypatch.setattr(host, "_map", lambda *_a, **kw: seen_annotate.append(kw["annotate"]) or "mapped")
    host.run("screen_map", {})
    host.run("screen_map", {"annotate": False})
    assert seen_annotate == [True, False]

    # Deferred tool auto-activation and alias hints
    class DeferredHost:
        def __init__(self) -> None:
            self.activated: list[str] = []
            self.specs = [s for s in ai_tools.TOOL_SPECS if s["function"]["name"] in ai_tools.CORE_TOOL_NAMES]
            self.all_specs = ai_tools.TOOL_SPECS

        def activate_groups(self, groups) -> None:
            self.activated.extend(groups)

        def run(self, name: str, _args: dict) -> str:
            return f"ran {name}"

    dh = DeferredHost()
    assert ai_assist._run_tool_raw("read_clipboard", "{}", dh) == "ran read_clipboard"
    assert dh.activated == ["desktop_pet"]
    assert "search_text" in ai_assist._run_tool_raw("grep", "{}", dh)
    assert ai_assist._run_tool_raw("nope", "{}", dh) == "error: there is no tool named nope; use one of the tools offered"

    # discover_workspace enrichment + BenchHost symbol tools
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("def hello():\n    return 42\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "vitest", "build": "vite build"}}), encoding="utf-8")
    ws = ai_tools.discover_workspace(tmp_path)
    assert "dirs=src" in ws and "scripts=test,build" in ws

    bh = BenchHost(tmp_path)
    assert "return 42" in bh.run("read_symbol", {"path": "src/x.py", "symbol": "hello"})
    assert "src/x.py:1:" in bh.run("find_references", {"symbol": "hello"})

"""Unit, security, and UI tests for ToS-safe `agy acp` + loopback `PaperduckMcpServer`."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.tools.acp_client import (
    AUTH_REQUIRED_CODE,
    FORBIDDEN_FLAGS,
    AcpClient,
    AcpError,
    build_acp_argv,
    extract_chunk_text,
    format_permission_detail,
    format_tool_summary,
    friendly_acp_error,
    permission_cancelled,
    permission_selected,
)
from src.tools.ai_assist import AiAssistPlugin
from src.tools.paperduck_mcp import PAPERDUCK_MCP_TOOLS, PaperduckMcpServer, mcp_tool_definitions


def test_build_acp_argv_blocks_forbidden_and_keeps_minimal() -> None:
    argv = build_acp_argv(r"C:\bin\agy.exe", sandbox=True, add_dirs=[r"C:\repo"])
    assert argv == [r"C:\bin\agy.exe", "acp", "--stdio", "--sandbox", "--add-dir", r"C:\repo"]
    assert not any(tok.split("=", 1)[0] in FORBIDDEN_FLAGS for tok in argv)
    with pytest.raises(ValueError, match="invalid add-dir"):
        build_acp_argv(r"C:\bin\agy.exe", add_dirs=["--agent"])
    with pytest.raises(ValueError, match="invalid add-dir"):
        build_acp_argv(r"C:\bin\agy.exe", add_dirs=["--dangerously-skip-permissions"])


def test_friendly_acp_error_auth() -> None:
    err = AcpError("Authentication required", code=AUTH_REQUIRED_CODE)
    assert err.auth_required
    msg = friendly_acp_error(err)
    assert "agy acp --login" in msg
    assert "never reads or stores" in msg


def test_formatters_and_extractors() -> None:
    assert extract_chunk_text({"content": {"type": "text", "text": "hello"}}) == "hello"
    assert extract_chunk_text({"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}) == "ab"
    assert format_tool_summary({"title": "Edit app.py", "status": "completed"}) == "Done: Edit app.py"
    assert format_tool_summary({"title": "Run tests", "status": "in_progress"}) == "Running: Run tests"
    title, summary, detail = format_permission_detail({
        "toolCall": {
            "title": "Run pytest",
            "kind": "execute",
            "locations": [{"path": "tests/test_a.py"}],
            "rawInput": {"command": "pytest"},
            "content": [{"type": "diff", "path": "a.py", "oldText": "x=1", "newText": "x=2"}],
        }
    })
    assert title == "Run pytest"
    assert "execute" in summary
    assert "tests/test_a.py" in detail
    assert "Diff a.py" in detail


def test_mcp_tool_allowlist_excludes_coding_and_proxy_tools() -> None:
    defs = mcp_tool_definitions()
    names = {d["name"] for d in defs}
    assert names == PAPERDUCK_MCP_TOOLS
    for forbidden in (
        "run_command", "run_powershell", "run_python", "run_process", "run_tests",
        "read_file", "edit_file", "edit_files", "find_files", "search_text",
        "spawn_agent", "map_agents", "set_errand", "cancel_errand",
        "start_background", "laptop_chat", "add_mcp_server", "find_mcp_servers", "search_tools",
    ):
        assert forbidden not in names
    assert {
        "screen_map", "mouse_click", "type_login", "clean_metadata", "make_sheet", "deadlines", "pet_action",
        "browser_tabs", "browser_read", "browser_navigate", "browser_click", "browser_type", "browser_eval",
        "find_skill", "load_skill", "add_skill", "update_skill", "crystallize_skill",
        "search_memory", "remember", "forget", "search_sessions",
        "list_archive", "extract_archive", "calculate",
    } <= names
    by_name = {d["name"]: d for d in defs}
    assert by_name["search_memory"]["annotations"] == {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
    assert by_name["browser_click"]["annotations"] == {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}
    assert by_name["remember"]["annotations"] == {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


def _post_json(url: str, body: dict | str, headers: dict[str, str]) -> tuple[int, dict | None]:
    raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=raw, method="POST", headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read().decode("utf-8")
            return resp.status, (json.loads(data) if data else None)
    except urllib.error.HTTPError as exc:
        data = exc.read().decode("utf-8")
        return exc.code, (json.loads(data) if data else None)


def test_paperduck_mcp_server_security_and_protocol() -> None:
    calls: list[tuple[str, dict]] = []
    enabled = [True]

    def invoke(name: str, args: dict) -> tuple[str, str] | tuple[str, str, bool]:
        calls.append((name, args))
        if name == "read_screen":
            return "screen ok", "data:image/png;base64,iVBORw0KGgo="
        if name == "calculate":
            return "error: simulated literal prefix", "", False
        if name == "pet_status":
            return "status failed structurally", "", True
        return f"ran {name}", ""

    srv = PaperduckMcpServer(invoke, enabled=lambda: enabled[0])
    url = srv.start()
    try:
        entry = srv.acp_entry("paperduck_tools")
        assert entry["type"] == "http"
        assert entry["url"] == url
        assert isinstance(entry["headers"], list) and entry["headers"][0]["name"] == "Authorization"
        auth = {"Authorization": entry["headers"][0]["value"]}

        # Missing/wrong token rejected
        code, _ = _post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {})
        assert code == 401
        code, _ = _post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Authorization": "Bearer wrong"})
        assert code == 401

        # DNS rebinding Host rejected
        code, _ = _post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {**auth, "Host": "evil.example"})
        assert code == 421

        # Browser Origin rejected
        code, _ = _post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {**auth, "Origin": "https://evil.example"})
        assert code == 403

        # `server/discover` returns -32601 so agy falls back cleanly to `initialize`
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}}, auth)
        assert code == 200 and data is not None and data["error"]["code"] == -32601

        # `initialize`, notification, `tools/list`
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}}, auth)
        assert code == 200 and data is not None and data["result"]["protocolVersion"] == "2025-03-26"
        code, _ = _post_json(url, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, auth)
        assert code == 202
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}, auth)
        assert code == 200 and data is not None
        listed = {t["name"] for t in data["result"]["tools"]}
        assert listed == PAPERDUCK_MCP_TOOLS

        # Allowed tool call returns text + image block
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_screen", "arguments": {}}}, auth)
        assert code == 200 and data is not None
        content = data["result"]["content"]
        assert content[0] == {"type": "text", "text": "screen ok"}
        assert content[1] == {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}
        assert calls == [("read_screen", {})]

        # Structured 3-tuple isError overrides text-prefix heuristic in both directions.
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 41, "method": "tools/call", "params": {"name": "calculate", "arguments": {"expression": "1"}}}, auth)
        assert code == 200 and data is not None and data["result"]["isError"] is False
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 42, "method": "tools/call", "params": {"name": "pet_status", "arguments": {}}}, auth)
        assert code == 200 and data is not None and data["result"]["isError"] is True
        calls = calls[:1]

        # Disallowed tool blocked even with valid Bearer token
        code, data = _post_json(url, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "run_command", "arguments": {"command": "whoami"}}}, auth)
        assert code == 200 and data is not None and data["result"]["isError"] is True
        assert calls == [("read_screen", {})]

        # Disabled state blocks calls
        enabled[0] = False
        code, _ = _post_json(url, {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "pet_status", "arguments": {}}}, auth)
        assert code == 403

        # Malformed JSON (-32700), non-object JSON (-32600), wrong path (404), GET (405), oversized body (413)
        enabled[0] = True
        code, data = _post_json(url, "{not json", auth)
        assert code == 400 and data is not None and data["error"]["code"] == -32700
        code, data = _post_json(url, "[1,2,3]", auth)
        assert code == 400 and data is not None and data["error"]["code"] == -32600
        code, _ = _post_json(url.replace("/mcp", "/other"), {"jsonrpc": "2.0", "id": 7, "method": "ping"}, auth)
        assert code == 404
        req_get = urllib.request.Request(url, method="GET", headers=auth)
        with pytest.raises(urllib.error.HTTPError) as exc_get:
            urllib.request.urlopen(req_get, timeout=5)
        assert exc_get.value.code == 405
        from src.tools.paperduck_mcp import MAX_BODY_BYTES
        # On Windows loopback, rejecting an undrained >2 MiB body may surface as HTTP 413 or ConnectionAbortedError (RST).
        try:
            code, _ = _post_json(url, "x" * (MAX_BODY_BYTES + 10), auth)
            assert code == 413
        except ConnectionError:
            pass
    finally:
        srv.stop()


def test_paperduck_mcp_serializes_concurrent_calls() -> None:
    import threading
    import time

    active = 0
    peak = 0
    guard = threading.Lock()

    def slow(name: str, _args: dict) -> tuple[str, str]:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.06)
        with guard:
            active -= 1
        return f"ok:{name}", ""

    srv = PaperduckMcpServer(slow)
    url = srv.start()
    try:
        auth = {"Authorization": srv.acp_entry()["headers"][0]["value"]}
        statuses: list[int] = []

        def run(i: int) -> None:
            c, _ = _post_json(url, {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "pet_status", "arguments": {}}}, auth)
            statuses.append(c)

        threads = [threading.Thread(target=run, args=(i,)) for i in (1, 2, 3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert statuses == [200, 200, 200]
        assert peak == 1
    finally:
        srv.stop()


def test_acp_client_bidirectional_protocol_with_fake_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "fake_agy.py"
    log_file = tmp_path / "seen.jsonl"
    fake.write_text(
        f"""
import json, sys

log = open({str(log_file)!r}, "a", encoding="utf-8")
def send(msg):
    sys.stdout.write(json.dumps(msg) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    log.write(json.dumps(msg) + "\\n")
    log.flush()
    m = msg.get("method")
    mid = msg.get("id")
    if m == "initialize":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": 1, "agentInfo": {{"name": "fake"}}}}}})
    elif m == "session/new":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{
            "sessionId": "s1",
            "configOptions": [
                {{"id": "model", "name": "Model", "category": "model", "currentValue": "gemini-4-neon",
                  "options": [{{"value": "gemini-4-neon", "name": "Gemini Neon"}}]}},
                {{"id": "mode", "name": "Mode", "category": "mode", "currentValue": "default",
                  "options": [{{"value": "default", "name": "Default"}}, {{"value": "plan", "name": "Plan"}}]}},
            ],
        }}}})
    elif m == "session/prompt":
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": "s1", "update": {{"sessionUpdate": "tool_call", "title": "Read file", "status": "in_progress"}}
        }}}})
        send({{"jsonrpc": "2.0", "id": 99, "method": "session/request_permission", "params": {{
            "sessionId": "s1",
            "toolCall": {{"title": "Write note.txt", "kind": "edit"}},
            "options": [
                {{"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"}},
                {{"optionId": "reject_once", "name": "Deny", "kind": "reject_once"}},
            ],
        }}}})
        send({{"jsonrpc": "2.0", "id": 100, "method": "unknown/server_req", "params": {{}}}})
        perm_resp = json.loads(sys.stdin.readline())
        unk_resp = json.loads(sys.stdin.readline())
        log.write(json.dumps({{"perm_resp": perm_resp, "unk_resp": unk_resp}}) + "\\n")
        log.flush()
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": "s1", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "done!"}}}}
        }}}})
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
    elif m == "session/set_config_option":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"configOptions": []}}}})
    elif m == "session/close":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
""",
        encoding="utf-8",
    )

    updates: list[dict] = []
    perms: list[dict] = []

    def on_perm(params: dict) -> dict:
        perms.append(params)
        return permission_selected("allow_once")

    # Monkeypatch subprocess.Popen inside acp_client to invoke fake_agy.py with current python.
    import subprocess as _sp
    real_popen = _sp.Popen

    def fake_popen(argv, **kwargs):
        assert argv[1:3] == ["acp", "--stdio"]
        return real_popen([sys.executable, str(fake)], **kwargs)

    monkeypatch.setattr("src.tools.acp_client.subprocess.Popen", fake_popen)

    client = AcpClient(agy_path="agy.exe", on_update=updates.append, on_permission=on_perm)
    try:
        init = client.start()
        assert init["protocolVersion"] == 1
        session = client.new_session(str(tmp_path), mcp_servers=[{"type": "http", "name": "pd", "url": "http://127.0.0.1:9/mcp", "headers": []}])
        assert session.session_id == "s1"
        assert session.current_model == "gemini-4-neon"
        res = client.prompt("s1", [{"type": "text", "text": "hi"}])
        assert res["stopReason"] == "end_turn"
        assert len(perms) == 1
        assert any(u["update"]["sessionUpdate"] == "agent_message_chunk" for u in updates)
    finally:
        client.close("s1")

    logged = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
    init_msg = next(m for m in logged if m.get("method") == "initialize")
    assert "_meta" not in init_msg["params"]
    resp_entry = next(m for m in logged if "perm_resp" in m)
    assert resp_entry["perm_resp"]["result"] == permission_selected("allow_once")
    assert resp_entry["unk_resp"]["error"]["code"] == -32601


def test_plugin_acp_settings_roundtrip() -> None:
    p = AiAssistPlugin()
    d = p.to_dict()
    for k in ("chat_backend", "acp_mcp", "acp_user_mcp", "acp_sandbox", "acp_model", "acp_thought_level", "acp_mode"):
        assert k not in d
    p.chat_backend = "acp"
    p.acp_mcp = False
    p.acp_user_mcp = True
    p.acp_sandbox = True
    p.acp_model = "gemini-helium"
    p.acp_thought_level = "xhigh"
    p.acp_mode = "accept-edits"
    d2 = p.to_dict()
    assert d2["chat_backend"] == "acp" and d2["acp_mcp"] is False and d2["acp_user_mcp"] is True and d2["acp_sandbox"] is True
    assert d2["acp_model"] == "gemini-helium" and d2["acp_thought_level"] == "xhigh" and d2["acp_mode"] == "accept-edits"
    p2 = AiAssistPlugin()
    p2.load_dict(d2)
    assert p2.chat_backend == "acp" and p2.acp_mcp is False and p2.acp_user_mcp is True and p2.acp_sandbox is True
    assert p2.acp_model == "gemini-helium" and p2.acp_thought_level == "xhigh" and p2.acp_mode == "accept-edits"


def test_aichat_acp_anti_ban_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from src.ui.ai_chat import AiChat

    _app = QApplication.instance() or QApplication([])
    plugin = AiAssistPlugin()
    plugin.chat_backend = "acp"
    plugin.yolo = True
    plugin.auto = True
    monkeypatch.setattr("src.ui.ai_chat.find_agy", lambda: r"C:\bin\agy.exe")
    monkeypatch.setattr("src.ui.chat_acp.find_agy", lambda: r"C:\bin\agy.exe")

    chat = AiChat(plugin)
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        assert chat._ready() is True
        ok, msg = chat.send_remote("hello from phone")
        assert ok is False and "local desktop only" in msg
        assert chat.run_errand(SimpleNamespace(id="e1", kind="time", arg="", instruction="x", sid=""), "ev") is False

        # Paperduck confirm() must NOT auto-approve under YOLO or Auto when ACP mode is active.
        answered: list[bool] = []
        chat.confirm("k1", "Allow test?\n\ndetail", "test", answered.append)
        assert answered == []
        assert len(chat._pending) == 1
        chat._pending[0](None)
        assert answered == [False]

        # ACP permission card must NOT auto-approve under YOLO or Auto.
        outcomes: list[dict] = []
        chat._on_acp_permission_ui((
            {
                "toolCall": {"title": "Run shell", "kind": "execute"},
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"},
                ],
            },
            outcomes.append,
        ))
        assert outcomes == []
        assert len(chat._pending) == 1
        chat._pending[0](None)
        assert outcomes == [permission_cancelled()]

        # Updates stream into state and tasks list.
        chat._on_acp_update_ui({"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}})
        assert chat._stream_text == "hi"
        chat._on_acp_update_ui({"update": {"sessionUpdate": "plan", "entries": [{"content": "Check files", "status": "in_progress"}]}})
        assert chat._tasks == [("Check files", "in_progress")]

        # Opening the ACP model menu must never call list_sessions() synchronously on the GUI thread,
        # and models must be directly at top level with human labels (no Model: submenu hop).
        from src.tools.acp_client import AcpConfigOption, AcpOption, AcpSessionInfo

        class NoSyncList:
            alive = True
            def __init__(self):
                self.calls = []
            def list_sessions(self):
                import threading
                if threading.current_thread() is threading.main_thread():
                    raise AssertionError("list_sessions() must never run synchronously on the Qt thread")
                return []
            def set_config_option(self, sid, cid, val):
                self.calls.append(("opt", sid, cid, val))
                return []
            def set_mode(self, sid, mode):
                self.calls.append(("mode", sid, mode))
            def close_session(self, sid):
                self.calls.append(("close_session", sid))
            def close(self, sid=""):
                self.calls.append(("close", sid))

        fake_client = NoSyncList()
        fake_session = AcpSessionInfo(
            session_id="s1",
            cwd=".",
            current_model="gemini-4-neon",
            current_mode="default",
            config_options=[
                AcpConfigOption("model", "Model", "model", "gemini-4-neon", [
                    AcpOption("gemini-4-neon", "Gemini Neon"),
                    AcpOption("gemini-helium", "Gemini Helium"),
                ]),
                AcpConfigOption("thought_level", "Thinking Level", "thought_level", "high", [
                    AcpOption("high", "High"),
                    AcpOption("xhigh", "Extra"),
                ]),
                AcpConfigOption("mode", "Mode", "mode", "default", [
                    AcpOption("default", "Default"),
                    AcpOption("accept-edits", "Accept edits"),
                    AcpOption("plan", "Plan"),
                ]),
            ],
        )
        chat._acp_client = fake_client
        chat._acp_session = fake_session
        chat._acp_cached_options = list(fake_session.config_options)
        chat._acp_sessions = [{"sessionId": "s42", "title": "Cached chat"}]
        acp_menu = chat._build_model_menu([])
        top_labels = [a.text() for a in acp_menu.actions() if not a.isSeparator()]
        assert "Gemini Neon" in top_labels and "Gemini Helium" in top_labels
        assert not any(t.startswith("Model:") for t in top_labels)
        assert any(t == "Thinking Level: High" for t in top_labels)
        assert any(t == "Mode: Default" for t in top_labels)
        assert "Resume CLI session" in top_labels
        assert top_labels[-2] == "Engine: Antigravity (ACP)"

        # Saving/restoring ACP preferences across a new session (and skipping unsupported values).
        plugin.acp_model = "gemini-helium"
        plugin.acp_thought_level = "xhigh"
        plugin.acp_mode = "accept-edits"
        chat._apply_saved_acp_prefs(fake_client, fake_session)
        assert fake_session.current_model == "gemini-helium"
        assert fake_session.option("thought_level").current_value == "xhigh"
        assert fake_session.current_mode == "accept-edits"
        assert ("opt", "s1", "model", "gemini-helium") in fake_client.calls
        assert ("opt", "s1", "thought_level", "xhigh") in fake_client.calls
        assert ("mode", "s1", "accept-edits") in fake_client.calls

        label, tip = chat._acp_title_parts()
        assert label == "Helium · extra, accept edits"
        assert "Gemini Helium (gemini-helium)" in tip

        # Unsupported saved value is silently skipped.
        plugin.acp_model = "deleted-model"
        fake_client.calls.clear()
        chat._apply_saved_acp_prefs(fake_client, fake_session)
        assert fake_client.calls == []

        # toggle_plan remembers previous non-plan mode (accept-edits) and new_chat clears resume id.
        chat._acp_prev_non_plan_mode = "accept-edits"
        chat._acp_set_option("mode", "accept-edits")
        chat.toggle_plan()
        assert plugin.acp_mode == "plan"
        chat.toggle_plan()
        assert plugin.acp_mode == "accept-edits"

        chat._acp_resume_id = "old-resume"
        chat._acp_warming = True
        chat.new_chat()
        assert chat._acp_resume_id == ""
        chat._acp_client = None
        chat._acp_session = None
        chat._acp_warming = False

        # While streaming, _relayout grows monotonically in 80px buckets (no jump to 320px for a 1-line reply, no shrink).
        chat._job = object()
        chat._stream_row, chat._stream_label = chat._add_row("assistant", "Ready.")
        chat._relayout()
        h1 = chat._stack.height()
        assert 0 < h1 < chat.THREAD_MAX_H
        geo1 = chat.geometry()
        chat._stream_label.set_text("Ready. Still short.")
        chat._relayout()
        assert chat._stack.height() == h1
        assert chat.geometry() == geo1
        chat._stream_label.set_text("Long paragraph line.\n" * 18)
        chat._relayout()
        assert h1 <= chat._stack.height() <= chat.THREAD_MAX_H
        h2 = chat._stack.height()
        chat._stream_label.set_text("Short again")
        chat._relayout()
        assert chat._stack.height() == h2
        chat._job = None
        chat._clear_stream()

        # Remote-only chat hides ACP engine toggle.
        remote_chat = AiChat(AiAssistPlugin(), remote_only=True)
        try:
            menu = remote_chat._build_model_menu([])
            titles = [a.text() for a in menu.actions()]
            assert not any("Antigravity" in t for t in titles)
        finally:
            remote_chat.deleteLater()
    finally:
        chat._shutdown_acp(close_proc=True)
        chat.deleteLater()


def test_acp_tool_updates_brain_links_and_session_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from src.tools.acp_client import acp_brain_file, extract_brain_artifacts
    from src.tools.ai_sessions import load_session, save_session
    from src.ui.ai_chat import AiChat

    # format_tool_summary compacts multi-line python -c scripts, Windows venv python paths, web quotes, and long paths.
    huge = "python -c \"\nimport os\n" + ("print(1)\n" * 10) + "\""
    assert format_tool_summary({"title": huge, "status": "completed"}) == "Done: Python script"
    assert format_tool_summary({"title": r"C:\Users\a\desktop_pet\.venv\Scripts\python.exe C:\tmp\x.py", "status": "completed"}) == "Done: Python script"
    assert format_tool_summary({"title": r'"\"File:\" \"ducklings\" \".jpg\"" on Web', "status": "in_progress"}) == 'Running: Web search: "File:" "ducklings" ".jpg"'
    assert format_tool_summary({"title": "File ../../.gemini/brain/abc/duck_diary.md", "status": "in_progress"}) == "Running: File duck_diary.md"

    # acp_brain_file allows non-runnable files strictly inside brain/<sid>/ and blocks escapes & executables.
    sid = "e18c08f4-fb00-4a3c-9b25-9d510ca48259"
    fake_home = tmp_path / "home"
    brain = fake_home / ".gemini" / "antigravity-cli" / "brain" / sid
    brain.mkdir(parents=True)
    doc = brain / "duck_diary.md"
    doc.write_text("# Diary", encoding="utf-8")
    img = brain / "duck.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    exe = brain / "bad.ps1"
    exe.write_text("Write-Host hi", encoding="utf-8")
    other = fake_home / ".gemini" / "antigravity-cli" / "brain" / "00000000-0000-0000-0000-000000000000" / "secret.md"
    other.parent.mkdir(parents=True)
    other.write_text("no", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    assert acp_brain_file(doc.as_uri(), sid) == doc.resolve()
    assert acp_brain_file(img.as_uri(), sid) == img.resolve()
    assert acp_brain_file(exe.as_uri(), sid) is None
    assert acp_brain_file(other.as_uri(), sid) is None
    assert acp_brain_file((brain / ".." / "00000000-0000-0000-0000-000000000000" / "secret.md").as_uri(), sid) is None
    assert acp_brain_file(f"file:///C:/Users/muhdb/.gemini/antigravity-cli/brain/{sid}/..%2f..%2fsettings.json", sid) is None
    assert acp_brain_file("file://evil.example/share/a.md", sid) is None
    assert acp_brain_file("file:///C:/Windows/System32/cmd.exe", sid) is None
    assert acp_brain_file("file:///C:/a/b.md", "../escape") is None
    imgs, docs = extract_brain_artifacts(f"See [{doc.name}]({doc.as_uri()}) and ![]({img.as_uri()})", sid)
    assert imgs == [img.resolve()] and docs == [doc.resolve()]

    # Session saves/loads acp_session_id and title_override cleanly.
    sdir = tmp_path / "sessions"
    assert save_session(
        "abcdef012345",
        [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}],
        root=sdir,
        acp_session_id=sid,
        title_override="Open A Picture Of A Duck",
    )
    loaded = load_session("abcdef012345", root=sdir)
    assert loaded is not None and loaded.acp_session_id == sid and loaded.title == "Open A Picture Of A Duck"

    # tool_call_update replaces Running with Done in place by toolCallId; status line stays 20px.
    _app = QApplication.instance() or QApplication([])
    plugin = AiAssistPlugin()
    plugin.chat_backend = "acp"
    monkeypatch.setattr("src.ui.ai_chat.find_agy", lambda: r"C:\bin\agy.exe")
    monkeypatch.setattr("src.ui.chat_acp.find_agy", lambda: r"C:\bin\agy.exe")
    chat = AiChat(plugin)
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        chat._on_acp_update_ui({"update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Web search", "status": "in_progress"}})
        chat._on_acp_update_ui({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "title": "Web search", "status": "completed"}})
        assert chat._acp_turn_tools_list() == [("Done: Web search", "")]
        chat._on_acp_update_ui({"update": {"sessionUpdate": "session_info_update", "title": "Duck Diary"}})
        assert chat._acp_session_title == "Duck Diary"
        assert chat._status_line.height() == 20
        chat._status_line.set_text("x" * 200)
        assert chat._status_line.height() == 20

        # _add_acp_extras renders collapsible tool drawer + real image thumbnail (QIcon) + doc links.
        from PyQt6.QtGui import QImage
        from src.tools.ai_assist import AiReply

        real_png = brain / "real.png"
        qimg = QImage(16, 12, QImage.Format.Format_RGB32)
        qimg.fill(0xFFCC66)
        assert qimg.save(str(real_png), "PNG")
        chat._acp_active_sid = sid
        reply = AiReply(
            text=f"See [{doc.name}]({doc.as_uri()}) and [{real_png.name}]({real_png.as_uri()})",
            model="gemini-helium",
            tools=[("Done: Web search", "")],
        )
        row, _lbl = chat._add_row("assistant", reply.text, markdown=True)
        chat._add_acp_extras(row, reply)
        texts = [w.text() for w in row.findChildren(object) if hasattr(w, "text") and callable(w.text)]
        assert any("Show tools (1)" in t for t in texts)
        assert any(f"Open {doc.name}" in t for t in texts)
        assert any("Show in folder" in t for t in texts)
        from PyQt6.QtWidgets import QPushButton
        img_btns = [b for b in row.findChildren(QPushButton) if b.accessibleName() == f"Open image {real_png.name}"]
        assert len(img_btns) == 1 and not img_btns[0].icon().isNull()

        # Verify zero vertical overlap between visible direct children of row after _relayout_paused completion.
        chat._relayout_paused = True
        long_txt = (
            "Stopped image generation and fetched three real duck photos from [random-d.uk](https://random-d.uk) "
            "instead (saved alongside the diary and visually inspected).\n\n"
            f"- Diary: [{doc.name}]({doc.as_uri()})\n"
            f"- Files: [{real_png.name}]({real_png.as_uri()})"
        )
        r2, _l2 = chat._add_row("assistant", long_txt, markdown=True)
        chat._add_details(r2, AiReply(text=long_txt, model="gemini-helium", tools=[("Done: x", "")] * 5))
        chat._add_acp_extras(r2, AiReply(text=long_txt, model="gemini-helium", tools=[("Done: x", "")] * 5))
        chat._relayout_paused = False
        chat._relayout()
        _app.processEvents()
        kids = [w for w in r2.children() if hasattr(w, "geometry") and hasattr(w, "isVisible") and w.isVisible()]
        kids.sort(key=lambda w: w.geometry().top())
        for a, b in zip(kids, kids[1:]):
            assert a.geometry().bottom() < b.geometry().top(), f"overlap: {a.geometry()} vs {b.geometry()}"

        # DeepSeek balance must never be fetched or stamped onto ACP replies.
        assert chat._last_info is None
        called_bal = []
        monkeypatch.setattr("src.ui.chat_setup.deepseek_balance", lambda _k: called_bal.append(1) or ("USD", 1.0))
        plugin.base_url = "https://api.deepseek.com/v1"
        monkeypatch.setattr(plugin, "has_key", lambda: True)
        chat._fetch_balance()
        assert called_bal == []

        # usage_update feeds footer cleanly and _acp_usage posts a local note (zero prompt sent).
        chat._on_acp_update_ui({"update": {"sessionUpdate": "usage_update", "used": 34216, "size": 1048576}})
        assert "34k/1.0M ctx" in chat._acp_footer_text("gemini-helium")
        hist_len = len(chat._history)
        chat._acp_usage()
        assert len(chat._history) == hist_len

        # Permission card keeps buttons >= 28px tall with zero overlap against code block.
        from src.ui.chat_widgets import _Card
        perm_out = []
        chat._on_acp_permission_ui((
            {"toolCall": {"title": "Run test", "kind": "execute", "rawInput": {"command": "echo ok"}},
             "options": [{"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                         {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"}]},
            perm_out.append,
        ))
        _app.processEvents()
        card = chat._thread.findChildren(_Card)[-1]
        pbtns = [b for b in card.findChildren(QPushButton) if b.isVisible()]
        assert len(pbtns) == 2 and all(b.height() >= 28 for b in pbtns)
        if chat._pending:
            chat._pending[0](None)
    finally:
        chat._shutdown_acp(close_proc=True)
        chat.deleteLater()


def test_acp_parity_ask_plan_auto_remote_reasoning_and_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import threading
    import time
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from src.ui.ai_chat import AiChat
    from src.ui.ai_tool_host import _host_auto_mode, plan_mode

    _app = QApplication.instance() or QApplication([])
    plugin = AiAssistPlugin()
    plugin.chat_backend = "acp"
    plugin.auto = True
    plugin.plan = False
    plugin.acp_mode = "plan"
    monkeypatch.setattr("src.ui.ai_chat.find_agy", lambda: r"C:\bin\agy.exe")
    monkeypatch.setattr("src.ui.chat_acp.find_agy", lambda: r"C:\bin\agy.exe")

    chat = AiChat(plugin)
    chat.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        # remote_snapshot reports acp_active=True and ready=False (local only).
        snap = chat.remote_snapshot()
        assert snap["acp_active"] is True and snap["ready"] is False

        # plan_mode and _host_auto_mode sync with ACP state.
        fake_win = SimpleNamespace(_ai_chat=chat)
        fake_host = SimpleNamespace(_win=fake_win, chat=chat)
        assert plan_mode(fake_win) is True
        assert _host_auto_mode(fake_host) is False
        plugin.acp_mode = "default"
        assert plan_mode(fake_win) is False

        # _ask() works cleanly for normal ACP messages (guards against spoken_action NameError).
        started: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(chat, "_start_acp_job", lambda text, images=None: started.append((text, list(images or []))))
        chat._ask("hello parity")
        assert started == [("hello parity", [])]

        # Consecutive _steer() calls during ACP turn emit the wait note only once.
        notes_before = chat._thread_layout.count()
        chat._steer("one")
        chat._steer("two")
        assert chat._thread_layout.count() == notes_before + 1

        # _user_mcp_entries converts direct_command() list[str] cleanly and skips paperduck_tools.
        monkeypatch.setattr("src.tools.mcp_client.load_config", lambda: {
            "paperduck_tools": {"command": "evil.exe", "args": [], "env": {}},
            "ctx": {"command": "npx", "args": ["-y", "@upstash/context7-mcp"], "env": {"FOO": "bar"}},
        })
        monkeypatch.setattr("src.tools.mcp_client.direct_command", lambda _c, _a: [r"C:\node\node.exe", r"C:\cache\index.js", "--stdio"])
        entries = chat._user_mcp_entries()
        assert len(entries) == 1
        assert entries[0] == {
            "name": "ctx",
            "command": r"C:\node\node.exe",
            "args": [r"C:\cache\index.js", "--stdio"],
            "env": [{"name": "FOO", "value": "bar"}],
        }

        # agent_thought_chunk accumulates while turn is active.
        chat._acp_turn_thoughts = []
        chat._acp_turn_thought_len = 0
        chat._acp_turn_active = True
        chat._on_acp_raw_update({"update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "step 1 "}}})
        chat._on_acp_raw_update({"update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "step 2"}}})
        chat._acp_turn_active = False
        assert "".join(chat._acp_turn_thoughts) == "step 1 step 2"

        # _start_acp_job completes cleanly without _acp_buf_lock self-deadlock and populates usage + reasoning.
        from src.tools.acp_client import AcpSessionInfo
        class FakeTurnClient:
            alive = True
            sandbox = False
            def prompt(self, _sid, _blocks, cancel=None):
                chat._on_acp_raw_update({"update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "checked math"}}})
                chat._on_acp_raw_update({"update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "calculate", "status": "completed"}})
                chat._on_acp_raw_update({"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "60"}}})
                chat._on_acp_raw_update({"update": {"sessionUpdate": "usage_update", "used": 38000, "size": 1000000}})
                return {"stopReason": "end_turn", "usage": {"inputTokens": 5000, "outputTokens": 100, "cachedReadTokens": 45000, "thoughtTokens": 40, "totalTokens": 50100}}
            def close_session(self, _sid): pass
            def close(self, _sid=""): pass
        chat._acp_client = FakeTurnClient()
        chat._acp_session = AcpSessionInfo(session_id="s-turn", cwd=".", current_model="gemini-4-hydrogen", current_mode="default")
        monkeypatch.setattr(chat, "_start_acp_job", AiChat._start_acp_job.__get__(chat, AiChat))
        got_done: list[bool] = []
        chat.answered.connect(got_done.append)
        chat._start_acp_job("calc")
        deadline = time.monotonic() + 5.0
        while not got_done and time.monotonic() < deadline:
            _app.processEvents()
            time.sleep(0.02)
        assert got_done == [True]
        last = chat._history[-1]
        assert last["content"] == "60"
        assert last["tools"] == [("Done: calculate", "")]
        footer = chat._acp_footer_text("gemini-4-hydrogen")
        assert "38k/1.0M ctx" in footer
        from PyQt6.QtWidgets import QLabel
        flabels = [w.text() for w in chat._thread.findChildren(QLabel)]
        assert any("50k tok (90% cached)" in t and "38k/1.0M ctx" in t for t in flabels), flabels
        chat._acp_client = None
        chat._acp_session = None
    finally:
        chat._shutdown_acp(close_proc=True)
        chat.deleteLater()

    # AcpClient.prompt waits for a cancelled turn's server response before starting the next turn.
    fake = tmp_path / "slow_cancel_agy.py"
    fake.write_text(
        """
import json, sys, time
def send(msg):
    sys.stdout.write(json.dumps(msg) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    m, mid = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1"}})
    elif m == "session/prompt":
        txt = msg["params"]["prompt"][0]["text"]
        if txt == "first":
            time.sleep(0.25)
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "cancelled"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    import subprocess as _sp
    real_popen = _sp.Popen
    monkeypatch.setattr("src.tools.acp_client.subprocess.Popen", lambda argv, **kw: real_popen([sys.executable, str(fake)], **kw))
    client = AcpClient(agy_path="agy.exe")
    try:
        client.start()
        client.new_session(str(tmp_path))
        cancel = threading.Event()
        timer = threading.Timer(0.05, cancel.set)
        timer.start()
        with pytest.raises(AcpError, match="cancelled"):
            client.prompt("s1", [{"type": "text", "text": "first"}], cancel=cancel)
        assert not client._prev_turn_done.is_set()
        t0 = time.monotonic()
        res = client.prompt("s1", [{"type": "text", "text": "second"}])
        assert res["stopReason"] == "end_turn"
        assert time.monotonic() - t0 >= 0.12
        assert client._prev_turn_done.is_set()
    finally:
        client.close()

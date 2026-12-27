"""Tests for v3.1 backlog: Hide-to-Tray, topmost/fullscreen hardening, FTS5 memory, approval hotkeys, CDP bridge."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import socket
import struct
import threading
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

from src.engine.models import PetStats
from src.engine.pet_state import PetStateMachine
from src.graphics.animation_controller import AnimationController
from src.main import PaperduckApp
from src.storage.storage_manager import StorageManager
from src.tools import ai_assist, ai_tools, browser_cdp, computer
from src.tools.memory_store import MemoryStore, distill_session, memory_db_path
from src.ui import pet_helpers, quick_tools
from src.ui.ai_chat import AiChat
from src.ui.ai_tool_host import AiToolHost
from src.ui.pet_window import PetWindow
from src.ui.quick_bar import QuickCommandBar


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Phase 2: Hide Pet to Tray, fullscreen_in_front, always_on_top
# ---------------------------------------------------------------------------


def test_hide_pet_to_tray_lifecycle_and_persistence(qapp: QApplication, tmp_path: Path) -> None:
    storage = StorageManager(tmp_path / "state.json")
    controller = PaperduckApp(app=qapp, storage=storage, enable_tray=False)
    try:
        win = controller.window
        assert not win.hidden_to_tray

        menu = win.build_context_menu()
        assert menu.hide_pet_action is not None
        assert menu.hide_pet_action.text() == "Hide Pet to Tray"
        menu.deleteLater()

        win.set_hidden_to_tray(True)
        assert win.hidden_to_tray
        assert not win.isVisible()
        assert not win._anim_timer.isActive()
        assert not win._ambient_timer.isActive()
        assert win._hint_timer.isActive()  # errands + ambient keep ticking

        # Snip result must not unhide a tray-hidden pet
        win._on_snip_result("image", None)
        assert not win.isVisible()

        # AI chat opens cleanly without unhiding the pet
        win.open_ai_chat()
        assert win._ai_chat is not None and win._ai_chat.isVisible()
        assert not win.isVisible()

        menu2 = win.build_context_menu()
        assert menu2.hide_pet_action is not None
        assert menu2.hide_pet_action.text() == "Show Pet"
        menu2.deleteLater()

        controller.save_state()
        reloaded = storage.load()
        assert reloaded.hidden_to_tray is True

        # Tray activation restores pet
        controller._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
        assert not win.hidden_to_tray
        assert win.isVisible()
    finally:
        controller.shutdown()

    # Without tray available, PaperduckApp refuses to start invisible
    app2 = PaperduckApp(app=qapp, storage=storage, enable_tray=False)
    try:
        assert not app2.window.hidden_to_tray
    finally:
        app2.shutdown()


def test_fullscreen_in_front_quns_and_borderless_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    rects = {
        10: ("D1", (4, 4, 1916, 1076), (1920, 1080)),  # 4px borderless shadow margin
        11: ("D1", (4, 4, 1916, 1076), (1920, 1080)),  # maximized app with caption
        12: ("D2", (0, 0, 1920, 1080), (1920, 1080)),  # other monitor
        99: ("D1", (1500, 800, 1676, 1022), (1920, 1080)),
    }
    front = [10]
    quns = [0]
    monkeypatch.setattr(computer, "foreground_window", lambda: front[0])
    monkeypatch.setattr(computer, "window_on_monitor", rects.get)
    monkeypatch.setattr(computer, "window_class", lambda _h: "Game")
    monkeypatch.setattr(computer, "is_maximized_with_caption", lambda h: h == 11)
    monkeypatch.setattr(pet_helpers, "query_user_notification_state", lambda: quns[0])

    assert pet_helpers.fullscreen_in_front({99}, 99) is True
    front[0] = 11
    assert pet_helpers.fullscreen_in_front({99}, 99) is False

    # D3D fullscreen / presentation mode triggers on same monitor
    quns[0] = pet_helpers.QUNS_RUNNING_D3D_FULL_SCREEN
    assert pet_helpers.fullscreen_in_front({99}, 99) is True
    front[0] = 12  # different monitor does not hide pet on D1
    assert pet_helpers.fullscreen_in_front({99}, 99) is False


def test_ai_chat_and_quick_bar_respect_always_on_top(qapp: QApplication) -> None:
    plugin = ai_assist.AiAssistPlugin()
    chat = AiChat(plugin, always_on_top=False)
    bar = QuickCommandBar(always_on_top=False)
    try:
        assert not (chat.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert not (bar.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

        chat.set_always_on_top(True)
        bar.set_always_on_top(True)
        assert bool(chat.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert bool(bar.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

        chat._sheets.on_event(1, "start", "low:inspect")
        sheet = chat._sheets.sheets[0]
        assert bool(sheet.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        chat.set_always_on_top(False)
        assert not (sheet.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
    finally:
        chat.close()
        bar.close()


# ---------------------------------------------------------------------------
# Phase 3.1: SQLite FTS5 Memory & Post-Session Distillation
# ---------------------------------------------------------------------------


def test_sqlite_fts5_memory_migration_search_and_distillation(tmp_path: Path) -> None:
    md = tmp_path / "memory.md"
    md.write_text("# Paperduck memory\n\n- [project:pet] [environment] Tests run with .venv\\Scripts\\pytest.exe\n", encoding="utf-8")

    store = MemoryStore(md)
    assert memory_db_path(md).exists()
    facts = store.all_facts()
    assert len(facts) == 1
    assert facts[0].fact_type == "environment"
    assert facts[0].scope == "project:pet"

    f2 = store.add_fact("Prefer concise telegraphic diffs", fact_type="preference")
    assert f2.id > 0
    assert "Prefer concise telegraphic diffs" in md.read_text("utf-8")

    # Secret rejection
    with pytest.raises(ValueError, match="secret"):
        store.add_fact("My key is sk-proj-abcdefghijklmnopqrstuvwxyz123456")

    # FTS5 search with punctuation safety & filters
    hits = store.search("pytest --verbose!", fact_type="environment", scope="pet")
    assert len(hits) == 1 and "pytest" in hits[0].content

    prompt = store.prompt_block(scope_hint="c:\\code\\pet")
    assert "Tests run with" in prompt and "Prefer concise" in prompt

    # Forget by #id
    gone = store.forget_fact(f"#{f2.id}")
    assert gone.id == f2.id
    assert "Prefer concise telegraphic diffs" not in md.read_text("utf-8")

    # Post-session distillation
    history = [
        {"role": "user", "said": "From now on always use PowerShell 7 for scripts."},
        {"role": "assistant", "content": "Understood."},
        {"role": "user", "said": "Can you check why this failed?"},
        {"role": "user", "said": "My token is ghp_abcdefghijklmnopqrstuvwxyz123456"},
    ]
    distilled = distill_session(md, history, project="c:\\code\\pet")
    assert len(distilled) == 1
    assert distilled[0].source == "distilled"
    assert "PowerShell 7" in distilled[0].content
    # Re-distilling same history skips duplicates
    assert distill_session(md, history, project="c:\\code\\pet") == []


# ---------------------------------------------------------------------------
# Phase 3.2: Global Keyboard Approval Shortcuts
# ---------------------------------------------------------------------------


def test_global_approval_shortcuts_resolve_and_skip_login(qapp: QApplication) -> None:
    assert "approve" in quick_tools.HOTKEY_ACTIONS and "deny" in quick_tools.HOTKEY_ACTIONS
    assert (7, ("Y", "approve")) in quick_tools.HOTKEY_MODES.items()
    assert (8, ("N", "deny")) in quick_tools.HOTKEY_MODES.items()

    sm = PetStateMachine(PetStats())
    win = PetWindow(state_machine=sm, animation_controller=AnimationController(size=32), auto_wander=False)
    try:
        win.trigger_snip("approve")
        assert win._toast_text == "NO PROMPT"

        win._make_ai_chat(sm.registry.get_plugin("ai"))
        chat = win._ai_chat
        assert chat is not None

        # Pending login card is skipped; non-login approval is resolved
        chat.ask_login("example.com", lambda _v: None)
        decisions: list[bool] = []
        chat.confirm("run_command", "Run echo hi\n\necho hi", "commands", decisions.append, once=True)

        win.trigger_snip("approve")
        assert decisions == [True]
        assert win._toast_text == "ALLOWED"
        assert len(chat._login_answers) == 1  # login card untouched

        decisions2: list[bool] = []
        chat.confirm("run_command", "Run echo bye\n\necho bye", "commands", decisions2.append, once=True)
        win.trigger_snip("deny")
        assert decisions2 == [False]
        assert win._toast_text == "DENIED"
    finally:
        win.shutdown()
        win.close()


# ---------------------------------------------------------------------------
# Phase 3.3: Native Browser CDP Bridge
# ---------------------------------------------------------------------------


def _ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")


def _recv_ws_frame(conn: socket.socket) -> tuple[int, bytes]:
    hdr = conn.recv(2)
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", conn.recv(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", conn.recv(8))[0]
    mask = conn.recv(4) if masked else b""
    data = bytearray()
    while len(data) < length:
        chunk = conn.recv(length - len(data))
        if not chunk:
            break
        data.extend(chunk)
    if masked:
        data = bytearray(b ^ mask[i & 3] for i, b in enumerate(data))
    return opcode, bytes(data)


def _send_ws_frame(conn: socket.socket, opcode: int, payload: bytes) -> None:
    hdr = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        hdr.append(n)
    elif n < 65536:
        hdr.append(126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(127)
        hdr.extend(struct.pack("!Q", n))
    conn.sendall(bytes(hdr) + payload)


def test_cdp_loopback_bridge_and_security(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Non-loopback WebSocket URLs are strictly rejected
    with pytest.raises(ValueError, match="non-loopback"):
        browser_cdp._check_loopback_ws("ws://192.168.1.50:9222/devtools/page/1")

    # 2. Spin up local loopback mock WebSocket + HTTP /json/list servers
    ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ws_sock.bind(("127.0.0.1", 0))
    ws_sock.listen(4)
    ws_port = ws_sock.getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}/devtools/page/TAB1"
    private_ws_url = f"ws://127.0.0.1:{ws_port}/devtools/page/PRIV1"

    methods_seen: list[str] = []
    stop_flag = threading.Event()

    def ws_server() -> None:
        while not stop_flag.is_set():
            ws_sock.settimeout(0.2)
            try:
                conn, _ = ws_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                raw = b""
                while b"\r\n\r\n" not in raw:
                    c = conn.recv(4096)
                    if not c:
                        break
                    raw += c
                lines = raw.decode("latin-1").split("\r\n")
                key = next(v.split(":", 1)[1].strip() for v in lines if v.lower().startswith("sec-websocket-key:"))
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {_ws_accept(key)}\r\n\r\n"
                ).encode("ascii")
                conn.sendall(resp)
                while not stop_flag.is_set():
                    try:
                        op, payload = _recv_ws_frame(conn)
                    except (OSError, IndexError):
                        break
                    if op == 0x8:
                        break
                    if op != 0x1:
                        continue
                    req = json.loads(payload.decode("utf-8"))
                    mid, meth = req["id"], req["method"]
                    methods_seen.append(meth)
                    # Send an unsolicited CDP event first to test event skipping
                    _send_ws_frame(conn, 0x1, json.dumps({"method": "Network.requestWillBeSent", "params": {}}).encode())
                    if meth == "Runtime.evaluate":
                        expr = req["params"]["expression"]
                        if "elements" in expr:
                            val = {"title": "Docs", "url": "https://example.com", "text": "Hello CDP", "elements": [{"tag": "button", "sel": "#go", "label": "Go"}]}
                        elif "scrollIntoView" in expr:
                            val = {"x": 50, "y": 60, "tag": "button", "label": "Go"}
                        elif "actual.startsWith(expected" in expr:
                            val = True
                        elif "type === 'password'" in expr:
                            val = {"err": "password"} if "#pw" in expr else {"ok": True, "tag": "input", "start": 0, "suffix": 0}
                        else:
                            val = {"title": "Next", "url": "https://example.org"} if "location.href" in expr else 42
                        reply = {"id": mid, "result": {"result": {"value": val}}}
                    else:
                        reply = {"id": mid, "result": {}}
                    _send_ws_frame(conn, 0x1, json.dumps(reply).encode("utf-8"))

    ws_thread = threading.Thread(target=ws_server, daemon=True)
    ws_thread.start()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps([
                {"id": "TAB1", "type": "page", "title": "Example Docs", "url": "https://example.com", "webSocketDebuggerUrl": ws_url},
                {"id": "PRIV1", "type": "page", "title": "Sign In - Bank", "url": "https://bank.example", "webSocketDebuggerUrl": private_ws_url},
            ]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: object) -> None:
            return

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    http_port = httpd.server_address[1]
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    try:
        listing = browser_cdp.format_tabs(port=http_port)
        assert "Example Docs" in listing
        assert "a private window" in listing and "bank.example" not in listing

        # Private tab is blocked
        assert "refusing" in browser_cdp.read_tab("PRIV1", port=http_port)

        # Read, click, type (password blocked + non-password allowed), eval, navigate
        page = browser_cdp.read_tab("TAB1", port=http_port)
        assert "Hello CDP" in page and "#go" in page
        assert "clicked <button> Go" in browser_cdp.click_in_tab(selector="#go", tab_id="TAB1", port=http_port)
        assert "use type_login" in browser_cdp.type_in_tab("#pw", "secret", tab_id="TAB1", port=http_port)
        assert "typed 5 chars" in browser_cdp.type_in_tab("#user", "alice", submit=True, tab_id="TAB1", port=http_port)
        assert browser_cdp.eval_in_tab("40 + 2", tab_id="TAB1", port=http_port) == "42"
        assert "navigated [TAB1]" in browser_cdp.navigate_tab("https://example.org", tab_id="TAB1", port=http_port)
        assert "Input.dispatchMouseEvent" in methods_seen
        assert "Input.insertText" in methods_seen
        assert "Page.navigate" in methods_seen

        # ToolHost integration: approval + outside arming
        sm = PetStateMachine(PetStats())
        win = PetWindow(state_machine=sm, animation_controller=AnimationController(size=32), auto_wander=False)
        host = AiToolHost(win)
        asked: list[str] = []
        monkeypatch.setattr(host, "_allowed", lambda key, *_a, **_kw: asked.append(key) or True)
        monkeypatch.setattr(browser_cdp, "DEFAULT_CDP_PORTS", (http_port,))
        try:
            assert "Hello CDP" in host.run("browser_read", {"tab_id": "TAB1"})
            assert host.outside is True
            assert "clicked" in host.run("browser_click", {"selector": "#go", "tab_id": "TAB1"})
            assert "browser_cdp" in asked
            assert "browser_cdp" in ai_tools.TOOL_GROUPS
        finally:
            win.shutdown()
            win.close()
    finally:
        stop_flag.set()
        httpd.shutdown()
        httpd.server_close()
        ws_sock.close()

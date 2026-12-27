"""Session-scoped loopback Streamable HTTP MCP server exposing Paperduck's unique desktop tools.

Used exclusively by `agy acp` via its official `mcpServers` session parameter so Antigravity can
call Paperduck's Windows eyes, hands, and companion utilities without:
- modifying `~/.gemini/config/mcp_config.json` or `settings.json`,
- spawning an extra Python subprocess, or
- duplicating Antigravity's built-in file, shell, search, browser, memory, or subagent tools.

Security invariants:
- Binds strictly to `127.0.0.1:0` (ephemeral port, never LAN-exposed).
- Requires a fresh CSPRNG per-session `Authorization: Bearer <token>` (constant-time check).
- Enforces `Host` allowlist (rejects DNS rebinding with HTTP 421) and rejects browser `Origin` (403).
- Caps request bodies (`MAX_BODY_BYTES`) and only exposes the curated `PAPERDUCK_MCP_TOOLS` allowlist.
- Refuses tool execution whenever `enabled` returns False (e.g., user left ACP mode).
"""

from __future__ import annotations

import hmac
import http.server
import json
import logging
import secrets
import threading
from collections.abc import Callable
from typing import Any

from src import __version__
from src.tools.ai_tools import TOOL_SPECS

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_PATH = "/mcp"
MAX_BODY_BYTES = 2 * 1024 * 1024

# Curated Paperduck-only desktop & companion tools. Intentionally excludes shell, code execution,
# file editing/reading, subagents, background processes, MCP management, errands (no unattended ACP
# runs), `search_tools`, and `laptop_chat` so Antigravity remains the coding agent and Paperduck
# stays its Windows companion (with eyes, hands, CDP browser bridge, skills, memory, and archives).
PAPERDUCK_MCP_TOOLS = frozenset({
    # Screen inspection
    "read_screen",
    "screen_map",
    "list_windows",
    "view_image",
    # Computer control (still gated by AiToolHost guards, _antigravity_guard, and confirm())
    "mouse_click",
    "mouse_hover",
    "mouse_drag",
    "type_text",
    "type_login",
    "paste_text",
    "press_key",
    "computer_batch",
    "scroll",
    "focus_window",
    "ui_action",
    "wait_for_ui",
    # Attached browser CDP bridge
    "browser_tabs",
    "browser_read",
    "browser_navigate",
    "browser_click",
    "browser_type",
    "browser_eval",
    # Canvas & visual layout
    "peek_region",
    "sample_colors",
    "layout_check",
    "mouse_path",
    # Documents, archives & privacy
    "preview_document",
    "make_sheet",
    "clean_metadata",
    "save_file",
    "list_archive",
    "extract_archive",
    # Paperduck skills, memory & past sessions
    "find_skill",
    "load_skill",
    "add_skill",
    "update_skill",
    "crystallize_skill",
    "search_memory",
    "remember",
    "forget",
    "search_sessions",
    # Companion utilities
    "read_clipboard",
    "copy_text",
    "pet_status",
    "pet_action",
    "run_macro",
    "open_link",
    "deadlines",
    "calculate",
})

READ_ONLY_MCP_TOOLS = frozenset({
    "read_screen",
    "screen_map",
    "list_windows",
    "view_image",
    "wait_for_ui",
    "browser_tabs",
    "browser_read",
    "peek_region",
    "sample_colors",
    "layout_check",
    "preview_document",
    "list_archive",
    "find_skill",
    "load_skill",
    "search_memory",
    "search_sessions",
    "read_clipboard",
    "pet_status",
    "calculate",
})

DESTRUCTIVE_MCP_TOOLS = frozenset({
    "mouse_click",
    "mouse_drag",
    "type_text",
    "type_login",
    "paste_text",
    "press_key",
    "computer_batch",
    "ui_action",
    "browser_navigate",
    "browser_click",
    "browser_type",
    "browser_eval",
    "clean_metadata",
    "extract_archive",
    "forget",
    "update_skill",
    "run_macro",
    "open_link",
})

OPEN_WORLD_MCP_TOOLS = frozenset({
    "browser_navigate",
    "browser_click",
    "browser_type",
    "browser_eval",
    "open_link",
})


def mcp_tool_definitions(allowed: frozenset[str] = PAPERDUCK_MCP_TOOLS) -> list[dict[str, Any]]:
    """Convert selected OpenAI-format `TOOL_SPECS` entries into MCP tool definitions."""
    defs: list[dict[str, Any]] = []
    for spec in TOOL_SPECS:
        fn = spec.get("function")
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "")
        if name not in allowed:
            continue
        schema = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}}
        readonly = name in READ_ONLY_MCP_TOOLS
        defs.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "inputSchema": schema,
            "annotations": {
                "readOnlyHint": readonly,
                "destructiveHint": (False if readonly else name in DESTRUCTIVE_MCP_TOOLS),
                "openWorldHint": name in OPEN_WORLD_MCP_TOOLS,
            },
        })
    return defs


def _split_data_url(data_url: str) -> tuple[str, str] | None:
    if not data_url.startswith("data:image/") or ";base64," not in data_url:
        return None
    header, b64 = data_url.split(",", 1)
    mime = header[5:].split(";", 1)[0].strip() or "image/png"
    if not b64:
        return None
    return mime, b64


class PaperduckMcpServer:
    """In-process loopback HTTP MCP server for `agy acp` sessions."""

    def __init__(
        self,
        invoke: Callable[[str, dict[str, Any]], tuple[str, str] | tuple[str, str, bool]],
        *,
        enabled: Callable[[], bool] | None = None,
        allowed_tools: frozenset[str] = PAPERDUCK_MCP_TOOLS,
    ) -> None:
        self._invoke = invoke  # (name, args) -> (text, image_data_url[, is_error])
        self._enabled = enabled or (lambda: True)
        self._allowed = allowed_tools
        self._defs = mcp_tool_definitions(allowed_tools)
        self._token = secrets.token_urlsafe(32)
        self._expected_auth = f"Bearer {self._token}"
        self._life_lock = threading.Lock()
        self._call_lock = threading.Lock()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port = 0

    @property
    def running(self) -> bool:
        return self._server is not None and self._port > 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        if not self._port:
            return ""
        return f"http://127.0.0.1:{self._port}{MCP_PATH}"

    def acp_entry(self, name: str = "paperduck_tools") -> dict[str, Any]:
        """Official ACP `mcpServers` HTTP entry (array-of-objects header format)."""
        if not self.running:
            raise RuntimeError("PaperduckMcpServer is not started")
        return {
            "type": "http",
            "name": name,
            "url": self.url,
            "headers": [{"name": "Authorization", "value": self._expected_auth}],
        }

    def start(self) -> str:
        with self._life_lock:
            if self.running:
                return self.url
            self._token = secrets.token_urlsafe(32)
            self._expected_auth = f"Bearer {self._token}"
            owner = self

            class Handler(http.server.BaseHTTPRequestHandler):
                timeout = 15.0

                def do_POST(self) -> None:  # noqa: N802
                    owner._handle_post(self)

                def do_GET(self) -> None:  # noqa: N802
                    # No unsolicited SSE push stream; clients use JSON-RPC POST responses.
                    if not owner._authorized(self):
                        return
                    self.send_response(405)
                    self.send_header("Allow", "POST")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    logger.debug("paperduck-mcp: " + format, *args)

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            self._server = server
            self._port = int(server.server_address[1])
            self._thread = threading.Thread(target=server.serve_forever, daemon=True, name="paperduck-mcp")
            self._thread.start()
            return self.url

    def stop(self) -> None:
        with self._life_lock:
            server, self._server = self._server, None
            thread, self._thread = self._thread, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=1.5)
        self._port = 0

    def _authorized(self, handler: http.server.BaseHTTPRequestHandler) -> bool:
        expected_host = f"127.0.0.1:{self._port}"
        host = (handler.headers.get("Host") or "").strip()
        if host != expected_host:
            self._reject(handler, 421)
            return False
        if handler.headers.get("Origin"):
            self._reject(handler, 403)
            return False
        path = handler.path.split("?", 1)[0]
        if path != MCP_PATH:
            self._reject(handler, 404)
            return False
        auth = handler.headers.get("Authorization") or ""
        if not hmac.compare_digest(auth.encode("utf-8"), self._expected_auth.encode("utf-8")):
            self._reject(handler, 401)
            return False
        return True

    @staticmethod
    def _drain_small_body(handler: http.server.BaseHTTPRequestHandler) -> None:
        try:
            length = int(handler.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if 0 < length <= 65536:
            try:
                handler.rfile.read(length)
            except OSError:
                pass

    @classmethod
    def _reject(cls, handler: http.server.BaseHTTPRequestHandler, status: int) -> None:
        # Drain a small unread POST body so Windows does not send TCP RST (`WinError 10053`)
        # before the client reads the 401/403/421 response.
        cls._drain_small_body(handler)
        try:
            handler.send_response(status)
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
        except OSError:
            pass

    def _write_json(self, handler: http.server.BaseHTTPRequestHandler, payload: dict[str, Any],
                    status: int = 200, *, close: bool = False) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            if close:
                handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(raw)
        except OSError:
            pass

    def _handle_post(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        if not self._authorized(handler):
            return
        if "chunked" in (handler.headers.get("Transfer-Encoding") or "").lower():
            self._reject(handler, 501)
            return
        if not self._enabled():
            self._drain_small_body(handler)
            self._write_json(handler, {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Paperduck MCP disabled."}}, 403, close=True)
            return
        try:
            length = int(handler.headers.get("Content-Length") or "0")
        except ValueError:
            self._reject(handler, 400)
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._reject(handler, 413)
            return
        try:
            raw_body = handler.rfile.read(length) if length > 0 else b""
            req = json.loads(raw_body.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            self._write_json(handler, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}, 400)
            return
        if not isinstance(req, dict):
            self._write_json(handler, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}, 400)
            return
        if "id" not in req:
            try:
                handler.send_response(202)
                handler.send_header("Content-Length", "0")
                handler.send_header("Connection", "close")
                handler.end_headers()
            except OSError:
                pass
            return
        req_id = req["id"]
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if method == "initialize":
            self._write_json(handler, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "paperduck", "version": __version__},
                },
            })
            return
        if method == "ping":
            self._write_json(handler, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            return
        if method == "tools/list":
            self._write_json(handler, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._defs}})
            return
        if method == "tools/call":
            self._handle_tool_call(handler, req_id, params)
            return
        # `server/discover` and any other optional method cleanly fall back on -32601.
        self._write_json(handler, {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })

    def _handle_tool_call(
        self,
        handler: http.server.BaseHTTPRequestHandler,
        req_id: Any,
        params: dict[str, Any],
    ) -> None:
        name = str(params.get("name") or "")
        args = params.get("arguments")
        if args is None:
            args = {}
        if name not in self._allowed:
            self._write_json(handler, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"error: tool {name!r} is not exposed by Paperduck MCP"}],
                    "isError": True,
                },
            })
            return
        if not isinstance(args, dict):
            self._write_json(handler, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "error: tool arguments must be a JSON object"}],
                    "isError": True,
                },
            })
            return
        with self._call_lock:
            if not self.running or not self._enabled():
                self._write_json(handler, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "error: Paperduck ACP mode is inactive"}], "isError": True},
                })
                return
            try:
                outcome = self._invoke(name, args)
                if len(outcome) == 3:
                    text, image_url, explicit_err = outcome
                else:
                    text, image_url = outcome
                    explicit_err = None
            except Exception as exc:
                logger.exception("Paperduck MCP tool %s failed", name)
                text, image_url, explicit_err = f"error: {exc}", "", True
        content: list[dict[str, Any]] = [{"type": "text", "text": str(text)}]
        split = _split_data_url(image_url) if image_url else None
        if split is not None:
            mime, b64 = split
            content.append({"type": "image", "data": b64, "mimeType": mime})
        is_err = bool(explicit_err) if explicit_err is not None else str(text).startswith(("error:", "stopped after"))
        self._write_json(handler, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": content, "isError": is_err},
        })

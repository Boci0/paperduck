"""Stdlib-only loopback Chrome DevTools Protocol (CDP) bridge for attaching to an existing browser."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from src.tools.ai_sessions import _clean as _clean_secrets
from src.tools.desktop_probes import is_private_title

DEFAULT_CDP_PORTS: tuple[int, ...] = (9222, 9223, 9229, 9333)
MAX_WS_PAYLOAD = 4 * 1024 * 1024
MAX_TAB_TEXT = 16000
MAX_EVAL_CHARS = 12000
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BLOCKED_URL_PREFIXES = (
    "chrome://settings/passwords",
    "edge://wallet",
    "edge://settings/passwords",
    "chrome-extension://",
)


@dataclass(frozen=True)
class CdpTab:
    """One debuggable browser page target exposed on a loopback CDP port."""

    id: str
    title: str
    url: str
    ws_url: str
    port: int


def cdp_setup_hint() -> str:
    return (
        "No browser with remote debugging found on 127.0.0.1 (ports 9222, 9223, 9229, 9333). "
        "Start Edge or Chrome with --remote-debugging-port=9222 to attach."
    )


def _check_loopback_ws(ws_url: str) -> tuple[str, int, str]:
    parsed = urllib.parse.urlsplit(ws_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "ws" or host not in _LOOPBACK_HOSTS:
        raise ValueError(f"refusing non-loopback CDP WebSocket URL: {ws_url}")
    if parsed.port is None:
        raise ValueError("CDP WebSocket URL missing port")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return host, int(parsed.port), path


def _check_tab_allowed(title: str, url: str) -> str:
    if is_private_title(title):
        return "error: refusing to inspect or control a private/login browser tab"
    low_url = (url or "").strip().lower()
    if any(low_url.startswith(prefix) for prefix in _BLOCKED_URL_PREFIXES):
        return "error: refusing to inspect or control a browser settings/password/extension tab"
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _http_json(port: int, path: str, timeout_s: float = 1.5) -> Any:
    url = f"http://127.0.0.1:{int(port)}{path}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _LOCAL_OPENER.open(req, timeout=timeout_s) as resp:
        return json.loads(resp.read(MAX_WS_PAYLOAD).decode("utf-8", "replace"))


def discover_cdp_ports(port: int | None = None, timeout_s: float = 0.4) -> list[int]:
    ports = [int(port)] if port is not None else list(DEFAULT_CDP_PORTS)
    found: list[int] = []
    for p in ports:
        if not (1 <= p <= 65535):
            continue
        try:
            with socket.create_connection(("127.0.0.1", p), timeout=timeout_s):
                found.append(p)
        except OSError:
            continue
    return found


def list_tabs(port: int | None = None, timeout_s: float = 1.5) -> tuple[int, list[CdpTab]]:
    ports = discover_cdp_ports(port=port, timeout_s=min(0.5, timeout_s))
    if not ports:
        raise ValueError(cdp_setup_hint())
    for p in ports:
        try:
            raw = _http_json(p, "/json/list", timeout_s=timeout_s)
        except (OSError, ValueError, urllib.error.URLError):
            continue
        if not isinstance(raw, list):
            continue
        tabs: list[CdpTab] = []
        for item in raw:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            ws_url = str(item.get("webSocketDebuggerUrl") or "").strip()
            if not ws_url:
                continue
            try:
                _check_loopback_ws(ws_url)
            except ValueError:
                continue
            tabs.append(
                CdpTab(
                    id=str(item.get("id") or ""),
                    title=str(item.get("title") or ""),
                    url=str(item.get("url") or ""),
                    ws_url=ws_url,
                    port=p,
                )
            )
        return p, tabs
    raise ValueError(cdp_setup_hint())


def resolve_tab(tab_id: str = "", port: int | None = None) -> CdpTab:
    _p, tabs = list_tabs(port=port)
    if not tabs:
        raise ValueError("no open browser page tabs found")
    wanted = (tab_id or "").strip()
    if wanted:
        exact = next((t for t in tabs if t.id == wanted), None)
        if exact is not None:
            return exact
        pref = [t for t in tabs if t.id.startswith(wanted)]
        if len(pref) == 1:
            return pref[0]
        if len(pref) > 1:
            raise ValueError(f"ambiguous tab_id {wanted!r}")
        raise ValueError(f"no browser tab matching id {wanted!r}")
    for t in tabs:
        if not t.url.lower().startswith(("devtools://", "chrome://devtools", "edge://devtools")):
            return t
    return tabs[0]


class _CdpSocket:
    """Minimal RFC 6455 WebSocket client for loopback CDP JSON-RPC."""

    def __init__(self, ws_url: str, timeout_s: float = 8.0) -> None:
        self._host, self._port, self._path = _check_loopback_ws(ws_url)
        self._timeout = timeout_s
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._next_id = 1

    def __enter__(self) -> _CdpSocket:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def connect(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        sock.settimeout(self._timeout)
        self._sock = sock
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {self._host}:{self._port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)
        while b"\r\n\r\n" not in self._buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket closed during handshake")
            self._buf.extend(chunk)
            if len(self._buf) > 65536:
                raise ValueError("CDP handshake header too large")
        sep = self._buf.index(b"\r\n\r\n")
        head = bytes(self._buf[:sep]).decode("latin-1")
        del self._buf[:sep + 4]
        lines = head.split("\r\n")
        if not lines or "101" not in lines[0].split(" ", 2)[:2]:
            raise ConnectionError(f"CDP WebSocket handshake rejected: {lines[0] if lines else ''}")
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        if hdrs.get("sec-websocket-accept") != expected:
            raise ConnectionError("invalid Sec-WebSocket-Accept from CDP server")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("CDP WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        assembled = bytearray()
        final_opcode = 0
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > MAX_WS_PAYLOAD or len(assembled) + length > MAX_WS_PAYLOAD:
                raise ValueError("CDP WebSocket frame exceeds size limit")
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise EOFError("CDP WebSocket closed by browser")
            if opcode != 0:
                final_opcode = opcode
            assembled.extend(payload)
            if fin:
                return final_opcode, bytes(assembled)

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        msg_id = self._next_id
        self._next_id += 1
        body = json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode("utf-8")
        self._send_frame(0x1, body)
        while True:
            opcode, data = self._recv_frame()
            if opcode != 0x1:
                continue
            parsed = json.loads(data.decode("utf-8", "replace"))
            if parsed.get("id") != msg_id:
                continue
            if "error" in parsed:
                err = parsed["error"]
                raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err))
            res = parsed.get("result")
            return res if isinstance(res, dict) else {}


def format_tabs(port: int | None = None) -> str:
    used_port, tabs = list_tabs(port=port)
    if not tabs:
        return f"CDP on 127.0.0.1:{used_port}: no open page tabs"
    lines = [f"CDP tabs on 127.0.0.1:{used_port}:"]
    for t in tabs:
        title = "a private window" if is_private_title(t.title) else (t.title or "(untitled)")[:100]
        url = "[redacted]" if is_private_title(t.title) else t.url[:140]
        lines.append(f"- [{t.id}] {title}  ({url})")
    return "\n".join(lines)


_READ_TAB_JS = """(() => {
  const title = document.title || '';
  const url = location.href || '';
  const els = [];
  const q = document.querySelectorAll('a,button,input,textarea,select,[role=button],[role=link]');
  for (const el of q) {
    if (els.length >= 80) break;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    let label = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
    if (tag === 'input' && type === 'password') label = '[password field redacted]';
    let sel = tag;
    if (el.id) sel = '#' + CSS.escape(el.id);
    else if (el.getAttribute('name')) sel = `${tag}[name="${el.getAttribute('name')}"]`;
    else if (el.getAttribute('aria-label')) sel = `${tag}[aria-label="${el.getAttribute('aria-label').slice(0, 40)}"]`;
    els.push({tag, type, sel, label});
  }
  const clone = document.body ? document.body.cloneNode(true) : null;
  if (clone) {
    for (const pw of clone.querySelectorAll('input[type="password"]')) pw.value = '[redacted]';
  }
  const text = clone ? (clone.innerText || '').trim() : '';
  return {title, url, text, elements: els};
})()"""


def read_tab(tab_id: str = "", port: int | None = None) -> str:
    tab = resolve_tab(tab_id=tab_id, port=port)
    if err := _check_tab_allowed(tab.title, tab.url):
        return err
    with _CdpSocket(tab.ws_url) as ws:
        res = ws.call("Runtime.evaluate", {"expression": _READ_TAB_JS, "returnByValue": True})
    val = ((res.get("result") or {}).get("value")) if isinstance(res, dict) else None
    if not isinstance(val, dict):
        return f"Title: {tab.title}\nURL: {tab.url}\n(empty page)"
    title = str(val.get("title") or tab.title)
    url = str(val.get("url") or tab.url)
    if err := _check_tab_allowed(title, url):
        return err
    text = _clean_secrets(str(val.get("text") or ""))[:MAX_TAB_TEXT]
    elements = val.get("elements") or []
    elem_lines = [
        f"- {e.get('sel', '')} [{e.get('tag', '')}] {str(e.get('label') or '')}".strip()
        for e in elements if isinstance(e, dict)
    ]
    out = [f"Tab [{tab.id}] {title}", f"URL: {url}", "", "Page text:", text or "(no visible text)"]
    if elem_lines:
        out.extend(["", "Interactive elements:", *elem_lines])
    return "\n".join(out)


def navigate_tab(url: str, tab_id: str = "", port: int | None = None) -> str:
    clean_url = (url or "").strip()
    if not clean_url.startswith(("https://", "http://")):
        return "error: only http:// or https:// URLs are allowed"
    tab = resolve_tab(tab_id=tab_id, port=port)
    if err := _check_tab_allowed(tab.title, tab.url):
        return err
    with _CdpSocket(tab.ws_url) as ws:
        ws.call("Page.enable")
        ws.call("Page.navigate", {"url": clean_url})
        time.sleep(0.5)
        res = ws.call("Runtime.evaluate", {"expression": "({title: document.title, url: location.href})", "returnByValue": True})
    val = ((res.get("result") or {}).get("value")) or {}
    return f"navigated [{tab.id}] to {val.get('url', clean_url)} ({val.get('title', '')})"


def click_in_tab(selector: str = "", text: str = "", tab_id: str = "", port: int | None = None) -> str:
    if not (selector or "").strip() and not (text or "").strip():
        return "error: give selector or text to click"
    tab = resolve_tab(tab_id=tab_id, port=port)
    if err := _check_tab_allowed(tab.title, tab.url):
        return err
    js = (
        f"(() => {{ const sel = {json.dumps(selector.strip())}; const txt = {json.dumps(text.strip().lower())}; "
        "let el = sel ? document.querySelector(sel) : null; "
        "if (!el && txt) { for (const c of document.querySelectorAll('a,button,[role=button],[role=link],input[type=submit],input[type=button],label')) { "
        "const t = (c.innerText || c.value || c.getAttribute('aria-label') || '').trim().toLowerCase(); "
        "if (t === txt || t.includes(txt)) { el = c; break; } } } "
        "if (!el) return null; el.scrollIntoView({block:'center', inline:'center'}); "
        "const r = el.getBoundingClientRect(); "
        "return {x: r.left + r.width / 2, y: r.top + r.height / 2, tag: el.tagName.toLowerCase(), label: (el.innerText || el.value || '').trim().slice(0, 60)}; })()"
    )
    with _CdpSocket(tab.ws_url) as ws:
        res = ws.call("Runtime.evaluate", {"expression": js, "returnByValue": True})
        val = ((res.get("result") or {}).get("value")) if isinstance(res, dict) else None
        if not isinstance(val, dict):
            return "error: matching element not found"
        x, y = float(val["x"]), float(val["y"])
        ws.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        ws.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        ws.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
    return f"clicked <{val.get('tag', 'el')}> {val.get('label', '')}".strip()


def type_in_tab(
    selector: str,
    text: str,
    *,
    clear: bool = False,
    submit: bool = False,
    tab_id: str = "",
    port: int | None = None,
) -> str:
    if not (selector or "").strip():
        return "error: give a CSS selector"
    tab = resolve_tab(tab_id=tab_id, port=port)
    if err := _check_tab_allowed(tab.title, tab.url):
        return err
    prep_js = (
        f"(() => {{ const el = document.querySelector({json.dumps(selector.strip())}); "
        "if (!el) return {err: 'element not found'}; "
        "const tag = el.tagName.toLowerCase(); const type = (el.getAttribute('type') || '').toLowerCase(); "
        "if (tag === 'input' && type === 'password') return {err: 'password'}; "
        f"el.focus(); if ({json.dumps(bool(clear))} && 'value' in el) el.value = ''; "
        "return {ok: true, tag}; })()"
    )
    with _CdpSocket(tab.ws_url) as ws:
        res = ws.call("Runtime.evaluate", {"expression": prep_js, "returnByValue": True})
        val = ((res.get("result") or {}).get("value")) if isinstance(res, dict) else None
        if not isinstance(val, dict):
            return "error: element not found"
        if val.get("err") == "password":
            return "error: refusing to type into a password field via browser_type; use type_login instead"
        if "err" in val:
            return f"error: {val['err']}"
        ws.call("Input.insertText", {"text": text})
        if submit:
            ws.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
            ws.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
    return f"typed {len(text)} chars into {selector}"


def eval_in_tab(expression: str, tab_id: str = "", port: int | None = None) -> str:
    if not isinstance(expression, str) or not expression.strip():
        return "error: give a JavaScript expression"
    tab = resolve_tab(tab_id=tab_id, port=port)
    if err := _check_tab_allowed(tab.title, tab.url):
        return err
    with _CdpSocket(tab.ws_url) as ws:
        res = ws.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
    if "exceptionDetails" in res:
        exc = res["exceptionDetails"]
        msg = exc.get("text") if isinstance(exc, dict) else str(exc)
        return f"error: {msg}"
    val = (res.get("result") or {}).get("value")
    if isinstance(val, str):
        out = val
    elif val is None:
        out = str((res.get("result") or {}).get("description") or "undefined")
    else:
        out = json.dumps(val, ensure_ascii=False, indent=2)
    return _clean_secrets(out)[:MAX_EVAL_CHARS]

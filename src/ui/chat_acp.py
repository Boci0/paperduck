"""Thin Antigravity ACP UI mode mixed into AiChat.

Keeps Antigravity strictly inside its official `agy acp --stdio` runtime:
- Never reads or stores OAuth tokens.
- Never bypasses `session/request_permission` (even when API-mode `auto` or `yolo` is enabled).
- Blocks remote PhoneBridge drives and unattended background errands.
- Exposes Paperduck's unique desktop tools via a session-scoped loopback MCP server when enabled.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QCoreApplication, QSize, QTimer, QUrl, Qt
from PyQt6.QtGui import QActionGroup, QDesktopServices, QFont, QIcon, QPixmap
from PyQt6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QMenu, QPushButton, QVBoxLayout, QWidget

from src.tools.acp_client import (
    AcpClient,
    AcpConfigOption,
    AcpError,
    AcpSessionInfo,
    acp_brain_file,
    extract_brain_artifacts,
    extract_chunk_text,
    extract_session_title,
    find_agy,
    format_permission_detail,
    format_tool_summary,
    friendly_acp_error,
    permission_cancelled,
    permission_selected,
    tool_call_id,
)
from src.tools.ai_assist import AiJob, AiReply
from src.tools.paperduck_mcp import PaperduckMcpServer
from src.ui.chat_widgets import ChatText, _ALLOW_CSS, _BUTTON_CSS, _Card, _ClickLabel, _DENY_CSS
from src.ui.context_menu import style_menu
from src.ui.theme import ACCENT_HEX, GLASS_RAISED_RGBA, OUTLINE_RGBA, TEXT_DIM_HEX, TEXT_HEX, rgba_css, ui_font

logger = logging.getLogger(__name__)

_ACP_PREF_ATTRS = {
    "model": "acp_model",
    "thought_level": "acp_thought_level",
    "mode": "acp_mode",
}
_SESSION_LIST_TTL_S = 30.0
_MAX_THUMB_BYTES = 10 * 1024 * 1024
_MAX_ARTIFACTS_SHOWN = 4
_MAX_THOUGHT_CHARS = 20_000


def _image_block(data_url: str) -> dict[str, Any] | None:
    if not data_url.startswith("data:image/") or ";base64," not in data_url:
        return None
    header, b64 = data_url.split(",", 1)
    mime = header[5:].split(";", 1)[0].strip() or "image/png"
    if not b64:
        return None
    return {"type": "image", "data": b64, "mimeType": mime}


def _serialize_options(options: list[AcpConfigOption]) -> list[dict[str, Any]]:
    return [
        {
            "id": opt.id,
            "name": opt.name,
            "category": opt.category,
            "currentValue": opt.current_value,
            "options": [{"value": x.value, "name": x.name, "description": x.description} for x in opt.options],
        }
        for opt in options
    ]


class ChatAcpMixin:
    """Methods of AiChat managing the optional `agy acp` session and loopback MCP bridge."""

    def _acp_active(self) -> bool:
        return not self._remote_only and getattr(self._plugin, "chat_backend", "api") == "acp"

    def _acp_in_plan_mode(self) -> bool:
        mode = (self._acp_session.current_mode if (self._acp_session is not None and self._acp_session.current_mode)
                else str(getattr(self._plugin, "acp_mode", "") or ""))
        return mode == "plan"

    def _acp_cwd(self) -> str:
        host = self._tool_host
        proj = None
        if host is not None and hasattr(host, "_project"):
            try:
                proj = host._project()
            except Exception:
                proj = None
        if proj is not None:
            return str(proj)
        return os.getcwd()

    def _init_acp_state(self) -> None:
        self._acp_client: AcpClient | None = None
        self._acp_session: AcpSessionInfo | None = None
        self._acp_cached_options: list[AcpConfigOption] = []
        self._acp_mcp_server: PaperduckMcpServer | None = None
        self._acp_turn_text: list[str] = []
        self._acp_turn_thoughts: list[str] = []
        self._acp_turn_thought_len: int = 0
        self._acp_turn_tools_by_id: dict[str, str] = {}
        self._acp_turn_tools_order: list[str] = []
        self._acp_buf_lock = threading.Lock()
        self._acp_turn_active: bool = False
        self._acp_steer_warned: bool = False
        self._acp_gen: int = 0
        self._acp_pending_mode: str = ""
        self._acp_turn_used: bool = False
        self._acp_resume_id: str = ""
        self._acp_active_sid: str = ""
        self._acp_session_title: str = ""
        self._acp_warming: bool = False
        self._acp_sessions: list[dict[str, Any]] = []
        self._acp_sessions_at: float = 0.0
        self._acp_sessions_loading: bool = False
        self._acp_prev_non_plan_mode: str = "default"
        self._acp_usage_used: int = 0
        self._acp_usage_size: int = 0
        self._acp_lock = threading.Lock()
        self._acp_update_sig.connect(self._on_acp_update_ui)
        self._acp_perm_sig.connect(self._on_acp_permission_ui)
        self._acp_exit_sig.connect(self._on_acp_exit_ui)
        self._acp_ready_sig.connect(self._on_acp_ready_ui)
        app = QCoreApplication.instance()
        if app is not None:
            ref = weakref.ref(self)

            def _cleanup() -> None:
                obj = ref()
                if obj is not None:
                    obj._shutdown_acp(close_proc=True)

            app.aboutToQuit.connect(_cleanup)

    def _acp_current_sid(self) -> str:
        if self._acp_session is not None and self._acp_session.session_id:
            return self._acp_session.session_id
        return self._acp_active_sid or self._acp_resume_id

    def _acp_local_link_handler(self, session_id: str | None = None):
        sid = session_id if session_id is not None else self._acp_current_sid()
        if not sid:
            return None

        def open_local(url: QUrl) -> None:
            target = acp_brain_file(url.toString(), sid)
            if target is not None:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

        return open_local

    def _acp_turn_tools_list(self) -> list[tuple[str, str]]:
        with self._acp_buf_lock:
            return [(self._acp_turn_tools_by_id[k], "") for k in self._acp_turn_tools_order if k in self._acp_turn_tools_by_id]

    def _record_acp_tool_update(self, update: dict[str, Any]) -> str:
        line = format_tool_summary(update)
        tid = tool_call_id(update) or line
        if tid:
            with self._acp_buf_lock:
                if tid not in self._acp_turn_tools_by_id:
                    self._acp_turn_tools_order.append(tid)
                self._acp_turn_tools_by_id[tid] = line
        return line

    def _add_acp_extras(self, row: QWidget, reply: AiReply) -> None:
        """Render collapsible ACP tool log plus verified local image previews and doc links."""
        layout = row.layout()
        if layout is None:
            return
        if reply.tools:
            count = len(reply.tools)
            toggle = _ClickLabel(f"Show tools ({count})")
            toggle.setFont(ui_font(7.5))
            toggle.setStyleSheet(f"color: {TEXT_DIM_HEX}; padding: 0 2px; text-decoration: underline;")
            toggle.setCursor(Qt.CursorShape.PointingHandCursor)
            body = ChatText("\n".join(note for note, _out in reply.tools), color=TEXT_DIM_HEX, pt=8.5)
            body.setStyleSheet(
                f"QTextBrowser {{ color: {TEXT_DIM_HEX}; background: transparent; padding: 2px 6px 2px 10px;"
                " border: none; }}"
            )
            body.hide()
            shown_text, hidden_text = f"Hide tools ({count})", toggle.text()

            def flip() -> None:
                body.setHidden(not body.isHidden())
                toggle.setText(hidden_text if body.isHidden() else shown_text)
                QTimer.singleShot(0, self._relayout)

            toggle.clicked.connect(flip)
            layout.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)
            toggle.show()
            layout.addWidget(body)

        sid = self._acp_current_sid()
        if not sid:
            return
        images, docs = extract_brain_artifacts(reply.text, sid, max_items=_MAX_ARTIFACTS_SHOWN)
        if images:
            grid = QGridLayout()
            grid.setContentsMargins(0, 2, 0, 0)
            grid.setSpacing(6)
            col = 0
            row_idx = 0
            for path in images:
                try:
                    if path.stat().st_size > _MAX_THUMB_BYTES:
                        continue
                    px = QPixmap(str(path))
                except OSError:
                    continue
                if px.isNull():
                    continue
                scaled = px.scaled(QSize(88, 66), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                   Qt.TransformationMode.SmoothTransformation)
                ox = max(0, (scaled.width() - 88) // 2)
                oy = max(0, (scaled.height() - 66) // 2)
                thumb = scaled.copy(ox, oy, min(88, scaled.width()), min(66, scaled.height()))
                btn = QPushButton()
                btn.setFlat(True)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setIcon(QIcon(thumb))
                btn.setIconSize(thumb.size())
                btn.setFixedSize(92, 70)
                btn.setToolTip(f"Open {path.name}")
                btn.setAccessibleName(f"Open image {path.name}")
                btn.setStyleSheet(
                    f"QPushButton {{ background: {rgba_css(GLASS_RAISED_RGBA)}; border: 1px solid {rgba_css(OUTLINE_RGBA)};"
                    " border-radius: 6px; padding: 1px; }"
                    f"QPushButton:hover {{ border-color: {ACCENT_HEX}; }}"
                )
                btn.clicked.connect(lambda _c=False, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
                grid.addWidget(btn, row_idx, col)
                col += 1
                if col >= 3:
                    col = 0
                    row_idx += 1
            grid.setColumnStretch(3, 1)
            wrap = QWidget()
            wrap.setLayout(grid)
            layout.addWidget(wrap)
            wrap.show()

        for path in docs:
            bar = QHBoxLayout()
            bar.setSpacing(10)
            open_link = _ClickLabel(f"Open {path.name}")
            open_link.setFont(ui_font(8))
            open_link.setStyleSheet(f"color: {ACCENT_HEX}; padding: 0 2px; text-decoration: underline;")
            open_link.setCursor(Qt.CursorShape.PointingHandCursor)
            open_link.setToolTip(str(path))
            open_link.clicked.connect(lambda _c=False, p=path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
            show_link = _ClickLabel("Show in folder")
            show_link.setFont(ui_font(8))
            show_link.setStyleSheet(f"color: {TEXT_DIM_HEX}; padding: 0 2px; text-decoration: underline;")
            show_link.setCursor(Qt.CursorShape.PointingHandCursor)
            show_link.clicked.connect(lambda _c=False, p=path: subprocess.Popen(f'explorer /select,"{p}"'))
            bar.addWidget(open_link)
            bar.addWidget(show_link)
            bar.addStretch(1)
            wrap = QWidget()
            wrap.setLayout(bar)
            bar.setContentsMargins(0, 1, 0, 0)
            layout.addWidget(wrap)
            wrap.show()

    def _acp_title_parts(self) -> tuple[str, str]:
        """Return (display_label, tooltip) for the chat header while ACP mode is active."""
        p = self._plugin
        session = self._acp_session
        opts = session.config_options if (session is not None and session.config_options) else self._acp_cached_options

        def opt_label(cid: str, raw: str) -> str:
            for item in opts:
                if item.id == cid:
                    for choice in item.options:
                        if choice.value == raw:
                            return choice.name
            return raw

        model_raw = (session.current_model if (session is not None and session.current_model)
                     else getattr(p, "acp_model", ""))
        if model_raw:
            model_txt = opt_label("model", model_raw)
        elif self._acp_warming:
            model_txt = "Loading Antigravity..."
        else:
            model_txt = "Antigravity ACP"

        extras: list[str] = []
        tl_opt = session.option("thought_level") if session is not None else None
        tl_raw = tl_opt.current_value if tl_opt is not None else getattr(p, "acp_thought_level", "")
        if tl_raw:
            extras.append(opt_label("thought_level", tl_raw).lower())

        mode_raw = (session.current_mode if (session is not None and session.current_mode)
                    else getattr(p, "acp_mode", ""))
        if mode_raw and mode_raw not in ("default", "plan"):
            extras.append(opt_label("mode", mode_raw).lower())
        if getattr(p, "acp_sandbox", False):
            extras.append("sandbox")
        if getattr(p, "acp_user_mcp", False):
            extras.append("mcp.json")
        if not getattr(p, "acp_mcp", True):
            extras.append("no pet tools")

        full_model_txt = model_txt
        if model_raw and not self.is_wide() and model_txt.startswith("Gemini "):
            model_txt = model_txt[7:]
        label = model_txt + ((" · " + ", ".join(extras)) if extras else "")
        tip = (
            "Antigravity (ACP, unmodified local runtime)"
            + (f" - {full_model_txt} ({model_raw})" if model_raw and full_model_txt != model_raw else "")
            + (f" | Chat: {self._acp_session_title}" if self._acp_session_title else "")
            + ". Permissions always ask; click to switch model, thinking level, mode, or engine."
        )
        return label, tip

    def _acp_model_label(self, model_id: str) -> str:
        session = self._acp_session
        if session is not None:
            return session.option_label("model", model_id)
        for item in self._acp_cached_options:
            if item.id == "model":
                for choice in item.options:
                    if choice.value == model_id:
                        return choice.name
        return model_id

    def _acp_current_effort(self) -> str:
        session = self._acp_session
        if session is not None:
            opt = session.option("thought_level")
            if opt is not None and opt.current_value:
                return session.option_label("thought_level", opt.current_value).lower()
        return str(getattr(self._plugin, "acp_thought_level", "") or "off").lower()

    @staticmethod
    def _fmt_ctx(n: int) -> str:
        if n >= 1_000_000:
            return f"{n / 1_000_000:.1f}M"
        if n >= 1_000:
            return f"{n / 1_000:.1f}k" if n < 10_000 else f"{round(n / 1_000)}k"
        return str(n)

    def _acp_footer_text(self, model_id: str, reply: AiReply | None = None) -> str:
        label = self._acp_model_label(model_id)
        effort = self._acp_current_effort()
        parts = [label + (f" · {effort}" if effort and effort != "off" else "")]
        if reply is not None and reply.total_tokens > 0:
            tok = f"{self._fmt_ctx(reply.total_tokens)} tok"
            if reply.cache_rate is not None and reply.cached_tokens > 0:
                tok += f" ({round(reply.cache_rate)}% cached)"
            parts.append(tok)
        if self._acp_usage_size > 0 and self._acp_usage_used > 0:
            parts.append(f"{self._fmt_ctx(self._acp_usage_used)}/{self._fmt_ctx(self._acp_usage_size)} ctx")
        return " · ".join(parts)

    def _invoke_paperduck_tool(self, name: str, args: dict[str, Any]) -> tuple[str, str, bool]:
        host = self._tool_host
        if host is None:
            return "error: Paperduck tool host is unavailable", "", True
        # Treat ACP-originated tool calls as potentially influenced by external web/repo content
        # so Paperduck's own approval guards remain strict.
        host.outside = True
        text = host.run(name, args)
        image_url = host.take_image() if hasattr(host, "take_image") else ""
        is_err = bool(getattr(host, "last_tool_error", text.startswith(("error:", "stopped after"))))
        return text, image_url, is_err

    @staticmethod
    def _user_mcp_entries() -> list[dict[str, Any]]:
        """Convert Paperduck's `%LOCALAPPDATA%\\Paperduck\\mcp.json` entries into ACP stdio format."""
        import shutil
        from src.tools.mcp_client import direct_command, load_config

        entries: list[dict[str, Any]] = []
        for srv_name, cfg in sorted(load_config().items()):
            if srv_name == "paperduck_tools":
                continue
            cmd = str(cfg.get("command") or "").strip()
            if not cmd:
                continue
            args = [str(a) for a in (cfg.get("args") or [])]
            try:
                resolved = direct_command(cmd, args)
                if isinstance(resolved, list) and resolved:
                    cmd, args = str(resolved[0]), [str(x) for x in resolved[1:]]
            except Exception:
                pass
            if not os.path.isabs(cmd):
                found = shutil.which(cmd)
                if found:
                    cmd = found
            env_map = cfg.get("env") or {}
            env_list = [{"name": str(k), "value": str(v)} for k, v in env_map.items()]
            entries.append({"name": srv_name, "command": cmd, "args": args, "env": env_list})
        return entries

    def _ensure_acp_mcp(self) -> list[dict[str, Any]]:
        servers: list[dict[str, Any]] = []
        if getattr(self._plugin, "acp_mcp", True) and self._tool_host is not None:
            if self._acp_mcp_server is None or not self._acp_mcp_server.running:
                self._acp_mcp_server = PaperduckMcpServer(
                    self._invoke_paperduck_tool,
                    enabled=self._acp_active,
                )
                self._acp_mcp_server.start()
            servers.append(self._acp_mcp_server.acp_entry("paperduck_tools"))
        else:
            self._stop_acp_mcp()
        if getattr(self._plugin, "acp_user_mcp", False):
            servers.extend(self._user_mcp_entries())
        return servers

    def _stop_acp_mcp(self) -> None:
        srv, self._acp_mcp_server = self._acp_mcp_server, None
        if srv is not None:
            srv.stop()

    def _shutdown_acp(self, *, close_proc: bool = True, reset_resume: bool = False, reuse_if_empty: bool = False) -> None:
        if reset_resume:
            self._acp_resume_id = ""
        # Reuse a brand-new unused ACP session on New Chat instead of close+new round-trip.
        if (reuse_if_empty and not close_proc and self._acp_session is not None
                and not self._acp_turn_used and not self._acp_resume_id):
            return
        self._acp_gen += 1
        self._acp_turn_active = False
        self._acp_steer_warned = False
        self._acp_turn_used = False
        self._acp_active_sid = ""
        self._acp_session_title = ""
        self._acp_usage_used = 0
        self._acp_usage_size = 0
        session, self._acp_session = self._acp_session, None
        sid = session.session_id if session is not None else ""
        client = self._acp_client
        if close_proc:
            self._acp_client = None
            self._stop_acp_mcp()
        if client is not None:
            if close_proc:
                threading.Thread(target=client.close, args=(sid,), daemon=True, name="agy-acp-close").start()
            elif sid:
                threading.Thread(target=client.close_session, args=(sid,), daemon=True, name="agy-acp-sclose").start()

    def _set_backend(self, backend: str) -> None:
        if backend not in ("api", "acp") or self._remote_only:
            return
        if getattr(self._plugin, "chat_backend", "api") == backend:
            return
        if self._job is not None:
            self.stop()
        self._allowed.clear()
        self._sid = None
        self._plugin.chat_backend = backend
        if backend == "api":
            self._shutdown_acp(close_proc=True, reset_resume=True)
            self._add_row("note", "Switched to Paperduck API engine.")
        else:
            if not find_agy():
                self._add_row("error", "Antigravity CLI (`agy`) not found. Install it and sign in with `agy` first.")
                self._plugin.chat_backend = "api"
            else:
                self._add_row("note", "Switched to Antigravity (ACP). Local desktop only; permissions always ask.")
                self._warm_acp_session()
        self._sync_plan_chip()
        self._refresh_title()
        self._relayout()
        self.remote_changed.emit()

    def _apply_saved_acp_prefs(self, client: AcpClient, session: AcpSessionInfo) -> None:
        """Re-apply the user's persisted ACP model, effort, and mode to a newly created session."""
        p = self._plugin
        want_model = str(getattr(p, "acp_model", "") or "")
        if want_model and session.has_option_value("model", want_model) and session.current_model != want_model:
            try:
                opts = client.set_config_option(session.session_id, "model", want_model)
                if opts:
                    session.update_config_options(_serialize_options(opts))
                else:
                    session.set_local_option("model", want_model)
            except AcpError as exc:
                logger.debug("could not restore acp_model=%s: %s", want_model, exc)

        want_effort = str(getattr(p, "acp_thought_level", "") or "")
        tl_opt = session.option("thought_level")
        if (want_effort and tl_opt is not None and session.has_option_value("thought_level", want_effort)
                and tl_opt.current_value != want_effort):
            try:
                opts = client.set_config_option(session.session_id, "thought_level", want_effort)
                if opts:
                    session.update_config_options(_serialize_options(opts))
                else:
                    session.set_local_option("thought_level", want_effort)
            except AcpError as exc:
                logger.debug("could not restore acp_thought_level=%s: %s", want_effort, exc)

        want_mode = str(getattr(p, "acp_mode", "") or "")
        if want_mode and session.has_option_value("mode", want_mode) and session.current_mode != want_mode:
            try:
                client.set_mode(session.session_id, want_mode)
                session.set_local_option("mode", want_mode)
            except AcpError as exc:
                logger.debug("could not restore acp_mode=%s: %s", want_mode, exc)

    def _warm_acp_session(self) -> None:
        """Start `agy acp` + `session/new` in background (zero prompts, zero quota)."""
        if not self._acp_active() or self._acp_session is not None or self._acp_warming or not find_agy():
            return
        self._acp_warming = True
        self._refresh_title()

        def worker() -> None:
            try:
                client, session = self._ensure_acp_ready()
                now = time.monotonic()
                if not self._acp_sessions or now - self._acp_sessions_at >= _SESSION_LIST_TTL_S:
                    try:
                        self._acp_sessions = client.list_sessions()[:12]
                        self._acp_sessions_at = now
                    except AcpError:
                        pass
                self._emit_acp_signal("_acp_ready_sig", session)
            except AcpError as exc:
                self._emit_acp_signal("_acp_ready_sig", None)
                self._emit_acp_signal("_acp_exit_sig", friendly_acp_error(exc))
            except Exception as exc:
                logger.exception("ACP pre-warm failed")
                self._emit_acp_signal("_acp_ready_sig", None)
                self._emit_acp_signal("_acp_exit_sig", str(exc))

        threading.Thread(target=worker, daemon=True, name="agy-acp-warm").start()

    def _refresh_acp_sessions_async(self, *, force: bool = False) -> None:
        client = self._acp_client
        if client is None or not client.alive or self._acp_sessions_loading:
            return
        now = time.monotonic()
        if not force and self._acp_sessions and now - self._acp_sessions_at < _SESSION_LIST_TTL_S:
            return
        self._acp_sessions_loading = True

        def worker() -> None:
            try:
                self._acp_sessions = client.list_sessions()[:12]
                self._acp_sessions_at = time.monotonic()
            except AcpError:
                pass
            finally:
                self._acp_sessions_loading = False
                self._emit_acp_signal("_acp_ready_sig", self._acp_session)

        threading.Thread(target=worker, daemon=True, name="agy-acp-list").start()

    def _on_acp_ready_ui(self, session: object) -> None:
        self._acp_warming = False
        if not self._acp_active():
            return
        if isinstance(session, AcpSessionInfo):
            self._acp_active_sid = session.session_id
            if session.config_options:
                self._acp_cached_options = list(session.config_options)
            if session.current_mode and session.current_mode != "plan":
                self._acp_prev_non_plan_mode = session.current_mode
        self._sync_plan_chip()
        self._refresh_title()
        self.remote_changed.emit()

    def _on_acp_raw_update(self, params: dict[str, Any]) -> None:
        # Accumulate active-turn text/tools directly on the reader thread under lock so
        # `client.prompt()` completion never races queued Qt events or drops trailing chunks.
        update = params.get("update") if isinstance(params, dict) else None
        if isinstance(update, dict) and self._acp_turn_active:
            kind = str(update.get("sessionUpdate") or "")
            if kind == "agent_message_chunk":
                chunk = extract_chunk_text(update)
                if chunk:
                    with self._acp_buf_lock:
                        self._acp_turn_text.append(chunk)
                        self._stream_text = "".join(self._acp_turn_text)
            elif kind == "agent_thought_chunk":
                chunk = extract_chunk_text(update)
                if chunk:
                    with self._acp_buf_lock:
                        if self._acp_turn_thought_len < _MAX_THOUGHT_CHARS:
                            keep = chunk[:_MAX_THOUGHT_CHARS - self._acp_turn_thought_len]
                            self._acp_turn_thoughts.append(keep)
                            self._acp_turn_thought_len += len(keep)
            elif kind in ("tool_call", "tool_call_update"):
                self._progress = self._record_acp_tool_update(update)
        self._emit_acp_signal("_acp_update_sig", params)

    def _ensure_acp_ready(self) -> tuple[AcpClient, AcpSessionInfo]:
        """Worker-thread helper: start `agy acp` and create/resume one session on demand."""
        with self._acp_lock:
            gen = self._acp_gen
            want_sandbox = bool(getattr(self._plugin, "acp_sandbox", False))
            client = self._acp_client
            if client is None or not client.alive or client.sandbox != want_sandbox:
                if client is not None:
                    client.close()
                client = AcpClient(
                    sandbox=want_sandbox,
                    on_update=self._on_acp_raw_update,
                    on_permission=self._request_acp_permission,
                    on_exit=lambda reason: self._emit_acp_signal("_acp_exit_sig", reason),
                )
                client.start()
                if gen != self._acp_gen or not self._acp_active():
                    client.close()
                    raise AcpError("cancelled")
                self._acp_client = client
                self._acp_session = None
            session = self._acp_session
            if session is None:
                mcp_servers = self._ensure_acp_mcp()
                cwd = self._acp_cwd()
                resume_id, self._acp_resume_id = self._acp_resume_id, ""
                if resume_id:
                    session = client.load_session(resume_id, cwd, mcp_servers=mcp_servers)
                    self._apply_saved_acp_prefs(client, session)
                    self._acp_turn_used = True
                else:
                    session = client.new_session(cwd, mcp_servers=mcp_servers)
                    self._apply_saved_acp_prefs(client, session)
                    self._acp_turn_used = False
                if gen != self._acp_gen or not self._acp_active():
                    client.close_session(session.session_id)
                    raise AcpError("cancelled")
                if session.config_options:
                    self._acp_cached_options = list(session.config_options)
                self._acp_active_sid = session.session_id
                self._acp_session = session
            return client, session

    def _emit_acp_signal(self, attr: str, payload: Any) -> None:
        try:
            getattr(self, attr).emit(payload)
        except RuntimeError:
            pass

    def _request_acp_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Worker thread: wait for the user's Allow/Deny choice in AiChat."""
        done = threading.Event()
        holder: list[dict[str, Any]] = []

        def resolve(outcome: dict[str, Any]) -> None:
            if not holder:
                holder.append(outcome)
                done.set()

        try:
            self._acp_perm_sig.emit((params, resolve))
        except RuntimeError:
            return permission_cancelled()
        cancel = self._cancel
        deadline = time.monotonic() + 300.0
        while not done.is_set():
            if cancel.is_set() or time.monotonic() >= deadline:
                return permission_cancelled()
            done.wait(0.1)
        return holder[0] if holder else permission_cancelled()

    def _on_acp_permission_ui(self, payload: object) -> None:
        """Qt thread: always show an explicit permission card (never bypassed by API auto/yolo)."""
        if not isinstance(payload, tuple) or len(payload) != 2:
            return
        params, resolve = payload
        if not isinstance(params, dict) or not callable(resolve):
            return
        title, summary, detail = format_permission_detail(params)
        raw_options = params.get("options") if isinstance(params.get("options"), list) else []
        options: list[tuple[str, str, str]] = []
        for opt in raw_options:
            if isinstance(opt, dict) and opt.get("optionId") is not None:
                oid = str(opt["optionId"])
                label = str(opt.get("name") or oid)
                kind = str(opt.get("kind") or "")
                options.append((oid, label, kind))
        if not options:
            options = [("allow_once", "Allow once", "allow_once"), ("reject_once", "Deny", "reject_once")]

        card = _Card("Antigravity permission", ACCENT_HEX)
        intro_lbl = ChatText(summary, pt=9)
        card.body.addWidget(intro_lbl)
        code = None
        if detail:
            code = ChatText("", pt=8.5)
            code.setFont(QFont("Consolas", 9))
            code.document().setDocumentMargin(6)
            code.setStyleSheet(f"QTextBrowser {{ background: {rgba_css(GLASS_RAISED_RGBA)}; color: {TEXT_HEX}; }}")
            code.set_text(detail)
            code.updateGeometry()
            card.body.addWidget(code)

        buttons = QGridLayout()
        buttons.setSpacing(6)
        btns: list[QPushButton] = []
        decided = False

        def is_reject_opt(kind: str, label: str) -> bool:
            return "reject" in kind.lower() or label.lower().startswith(("deny", "reject"))

        def mark_denied() -> None:
            with self._acp_buf_lock:
                for tid in list(self._acp_turn_tools_order):
                    cur = self._acp_turn_tools_by_id.get(tid, "")
                    if cur.startswith("Running: ") and title[:24] in cur:
                        self._acp_turn_tools_by_id[tid] = "Denied: " + cur[9:]

        def answer(choice: str | None) -> None:
            nonlocal decided
            if decided:
                return
            decided = True
            if answer in self._pending:
                self._pending.remove(answer)
            for btn in btns:
                btn.hide()
            if choice is None:
                mark_denied()
                card.set_header(f"Denied  -  {title}", TEXT_DIM_HEX)
                resolve(permission_cancelled())
            else:
                picked = next((lbl for oid, lbl, _k in options if oid == choice), choice)
                is_reject = any(oid == choice and is_reject_opt(kind, lbl) for oid, lbl, kind in options)
                if is_reject:
                    mark_denied()
                card.set_header((f"Denied  -  {title}" if is_reject else f"{picked}  -  {title}"),
                                TEXT_DIM_HEX if is_reject else ACCENT_HEX)
                resolve(permission_selected(choice))
            QTimer.singleShot(0, self._relayout)

        for idx, (oid, label, kind) in enumerate(options[:4]):
            btn = QPushButton(label)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setAccessibleName(f"{label} - {title}")
            btn.setMinimumHeight(28)
            is_reject = is_reject_opt(kind, label)
            is_once = "once" in kind.lower()
            btn.setStyleSheet(_DENY_CSS if is_reject else _ALLOW_CSS if is_once else _BUTTON_CSS)
            btn.clicked.connect(lambda _c=False, o=oid: answer(o))
            buttons.addWidget(btn, idx // 2, idx % 2)
            btn.show()
            btns.append(btn)
        buttons.setColumnStretch(2, 1)
        card.body.addLayout(buttons)
        intro_lbl.show()
        if code is not None:
            code.show()
        card.body.activate()
        card.show()
        self._pending.append(answer)

        def expire() -> None:
            if not decided:
                answer(None)
                card.set_header(f"Timed out  -  {title}", TEXT_DIM_HEX)

        expiry = QTimer(card)
        expiry.setSingleShot(True)
        expiry.timeout.connect(expire)
        expiry.start(300_000)
        self._append(card)
        if not self._remote_only:
            self.show()
        self._relayout()

    def _on_acp_update_ui(self, params: object) -> None:
        if not self._acp_active() or not isinstance(params, dict):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = str(update.get("sessionUpdate") or "")
        if kind == "agent_message_chunk":
            if not self._acp_turn_active:
                chunk = extract_chunk_text(update)
                if chunk:
                    with self._acp_buf_lock:
                        self._acp_turn_text.append(chunk)
                        self._stream_text = "".join(self._acp_turn_text)
        elif kind == "agent_thought_chunk":
            if not self._stream_text:
                self._progress = "Thinking"
        elif kind in ("tool_call", "tool_call_update"):
            if not self._acp_turn_active:
                self._progress = self._record_acp_tool_update(update)
        elif kind == "usage_update":
            used = update.get("used")
            size = update.get("size")
            if isinstance(used, (int, float)) and not isinstance(used, bool) and used >= 0:
                self._acp_usage_used = int(used)
            if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
                self._acp_usage_size = int(size)
        elif kind == "session_info_update":
            new_title = extract_session_title(update)
            if new_title and new_title != self._acp_session_title:
                self._acp_session_title = new_title
                if self._history:
                    self._save_session()
                self._refresh_title()
        elif kind == "plan" and isinstance(update.get("entries"), list):
            tasks: list[tuple[str, str]] = []
            for entry in update["entries"]:
                if isinstance(entry, dict) and entry.get("content"):
                    status = str(entry.get("status") or "pending").lower()
                    mapped = "done" if status == "completed" else ("in_progress" if status in ("in_progress", "active") else "pending")
                    tasks.append((str(entry["content"]), mapped))
            if tasks:
                self.set_tasks(tasks)
        elif kind == "config_option_update" and self._acp_session is not None:
            self._acp_session.update_config_options(update.get("configOptions"))
            self._acp_cached_options = list(self._acp_session.config_options)
            self._sync_plan_chip()
            self._refresh_title()
        elif kind == "current_mode_update" and self._acp_session is not None:
            if update.get("currentModeId"):
                mode = str(update["currentModeId"])
                self._acp_session.current_mode = mode
                if mode != "plan":
                    self._acp_prev_non_plan_mode = mode
                self._sync_plan_chip()
                self._refresh_title()

    def _on_acp_exit_ui(self, reason: object) -> None:
        self._acp_warming = False
        self._acp_sessions_loading = False
        self._acp_session = None
        if self._acp_client is not None and not self._acp_client.alive:
            self._acp_client = None
            self._acp_sessions = []
            self._acp_sessions_at = 0.0
        if self._acp_active():
            self._progress = ""
            if reason and str(reason) != "closed":
                self._add_row("note", f"Antigravity ACP stopped: {str(reason)[:160]}")
            self._refresh_title()

    def _start_acp_job(self, text: str, images: list[str] | None = None) -> None:
        blocks: list[dict[str, Any]] = []
        if text:
            blocks.append({"type": "text", "text": text})
        for url in images or []:
            block = _image_block(url)
            if block is not None:
                blocks.append(block)
        if not blocks:
            return
        self._acp_turn_text = []
        self._acp_turn_thoughts = []
        self._acp_turn_thought_len = 0
        self._acp_turn_tools_by_id = {}
        self._acp_turn_tools_order = []
        self._acp_steer_warned = False
        self._acp_turn_used = True
        cur_mode = (self._acp_session.current_mode if self._acp_session is not None
                    else str(getattr(self._plugin, "acp_mode", "") or "default"))
        self._answered_in_plan = cur_mode == "plan"
        job = self._job = AiJob(self)
        job.finished.connect(self._on_done)
        cancel = self._cancel = threading.Event()
        host = self._tool_host
        if host is not None:
            if hasattr(host, "reset_answer"):
                host.reset_answer(cancel)
            else:
                host.cancel, host.ran = cancel, []
            host.outside = True
        self._clear_stream()
        model_id = (self._acp_session.current_model if (self._acp_session and self._acp_session.current_model)
                    else str(getattr(self._plugin, "acp_model", "") or "Antigravity ACP"))
        self._asked = (model_id, self._acp_current_effort())

        def run() -> AiReply:
            try:
                client, session = self._ensure_acp_ready()
                if cancel.is_set():
                    raise AcpError("cancelled")
                pending_mode, self._acp_pending_mode = self._acp_pending_mode, ""
                if pending_mode and session.current_mode != pending_mode:
                    client.set_mode(session.session_id, pending_mode)
                    session.set_local_option("mode", pending_mode)
                served_id = session.current_model or "Antigravity ACP"
                self._asked = (served_id, self._acp_current_effort())
                with self._acp_buf_lock:
                    self._acp_turn_text = []
                    self._acp_turn_thoughts = []
                    self._acp_turn_thought_len = 0
                    self._acp_turn_tools_by_id = {}
                    self._acp_turn_tools_order = []
                self._acp_turn_active = True
                try:
                    res = client.prompt(session.session_id, blocks, cancel=cancel)
                finally:
                    self._acp_turn_active = False
            except AcpError as exc:
                self._acp_turn_active = False
                if str(exc) == "cancelled":
                    raise ValueError("stopped") from None
                raise ValueError(friendly_acp_error(exc)) from None
            with self._acp_buf_lock:
                reply_text = "".join(self._acp_turn_text).strip()
                thought_text = "".join(self._acp_turn_thoughts).strip()
                tools = [(self._acp_turn_tools_by_id[k], "") for k in self._acp_turn_tools_order if k in self._acp_turn_tools_by_id]
            if not reply_text:
                stop_reason = str(res.get("stopReason") or "")
                reply_text = "(cancelled)" if stop_reason == "cancelled" else "(no response)"
            usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}

            def _u(k: str) -> int:
                v = usage.get(k)
                return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0

            cached_tok = _u("cachedReadTokens")
            prompt_tok = _u("inputTokens") + cached_tok + _u("cachedWriteTokens")
            comp_tok = _u("outputTokens")
            reason_tok = _u("thoughtTokens")
            total_tok = _u("totalTokens") or (prompt_tok + comp_tok)
            return AiReply(
                text=reply_text,
                model=served_id,
                reasoning=thought_text,
                prompt_tokens=prompt_tok,
                completion_tokens=comp_tok,
                reasoning_tokens=reason_tok,
                total_tokens=total_tok,
                cached_tokens=cached_tok,
                cache_input_tokens=prompt_tok,
                last_prompt_tokens=self._acp_usage_used,
                tools=tools,
            )

        job.start(run)
        self._set_busy(True)

    def _acp_set_option(self, config_id: str, value: str) -> None:
        pref_attr = _ACP_PREF_ATTRS.get(config_id)
        if pref_attr is not None:
            setattr(self._plugin, pref_attr, value)
        if config_id == "mode" and value != "plan":
            self._acp_prev_non_plan_mode = value

        client, session = self._acp_client, self._acp_session
        prev_val = ""
        if session is not None:
            opt = session.option(config_id)
            prev_val = opt.current_value if opt is not None else (
                session.current_mode if config_id == "mode" else session.current_model if config_id == "model" else ""
            )
            session.set_local_option(config_id, value)
        for item in self._acp_cached_options:
            if item.id == config_id:
                item.current_value = value
        self._sync_plan_chip()
        self._refresh_title()
        self.remote_changed.emit()

        if client is None or session is None or not client.alive:
            self._warm_acp_session()
            return

        def worker() -> None:
            try:
                if config_id == "mode":
                    client.set_mode(session.session_id, value)
                    session.current_mode = value
                else:
                    opts = client.set_config_option(session.session_id, config_id, value)
                    if opts:
                        session.update_config_options(_serialize_options(opts))
            except AcpError as exc:
                if not client.alive:
                    self._emit_acp_signal("_acp_exit_sig", friendly_acp_error(exc))
                elif session is self._acp_session and prev_val:
                    session.set_local_option(config_id, prev_val)
                    if pref_attr is not None:
                        setattr(self._plugin, pref_attr, prev_val)
                    for item in self._acp_cached_options:
                        if item.id == config_id:
                            item.current_value = prev_val
            finally:
                self._emit_acp_signal("_acp_ready_sig", session)

        threading.Thread(target=worker, daemon=True, name="agy-acp-opt").start()

    def _acp_toggle_mcp(self) -> None:
        self._plugin.acp_mcp = not bool(getattr(self._plugin, "acp_mcp", True))
        if self._acp_session is not None:
            self._shutdown_acp(close_proc=False)
        if not self._plugin.acp_mcp:
            self._stop_acp_mcp()
        self._add_row("note", "Paperduck desktop tools (MCP) enabled."
                      if self._plugin.acp_mcp else "Paperduck desktop tools (MCP) disabled.")
        self._warm_acp_session()
        self._refresh_title()

    def _acp_toggle_user_mcp(self) -> None:
        self._plugin.acp_user_mcp = not bool(getattr(self._plugin, "acp_user_mcp", False))
        if self._acp_session is not None:
            self._shutdown_acp(close_proc=False)
        self._add_row("note", "Paperduck mcp.json servers enabled for ACP (restarting session)."
                      if self._plugin.acp_user_mcp else "Paperduck mcp.json servers disabled for ACP (restarting session).")
        self._warm_acp_session()
        self._refresh_title()

    def _acp_toggle_sandbox(self) -> None:
        self._plugin.acp_sandbox = not bool(getattr(self._plugin, "acp_sandbox", False))
        self._shutdown_acp(close_proc=True)
        self._add_row("note", "ACP terminal sandbox enabled (restarting session)."
                      if self._plugin.acp_sandbox else "ACP terminal sandbox disabled (restarting session).")
        self._warm_acp_session()
        self._refresh_title()

    def _acp_usage(self) -> None:
        # `agy acp` 1.5.14 does not execute `/usage` inside `session/prompt`; show streamed context usage locally.
        if self._acp_usage_size > 0:
            pct = round(100 * self._acp_usage_used / self._acp_usage_size)
            note = (f"Antigravity context: {self._fmt_ctx(self._acp_usage_used)} / "
                    f"{self._fmt_ctx(self._acp_usage_size)} tokens ({pct}%). "
                    "Run `/usage` in an `agy` terminal for account quota.")
        else:
            note = "No context usage reported yet. Run `/usage` in an `agy` terminal for account quota."
        self._add_row("note", note)
        self._relayout()

    def _acp_resume_menu(self, parent: QMenu) -> None:
        # Read only cached CLI sessions here so opening the menu never blocks the Qt GUI thread.
        client = self._acp_client
        if client is not None and client.alive:
            self._refresh_acp_sessions_async()
        sessions = self._acp_sessions
        if not sessions:
            if client is not None and client.alive:
                act = parent.addAction("Loading CLI sessions..." if self._acp_sessions_loading else "No saved Antigravity CLI sessions")
            else:
                act = parent.addAction("Loading Antigravity session..." if self._acp_warming else "Open menu again once session loads")
            act.setEnabled(False)
            return
        for item in sessions:
            sid = str(item.get("sessionId") or "")
            title = str(item.get("title") or sid[:8]).replace("&", "&&")
            act = parent.addAction(title[:54])
            act.triggered.connect(lambda _c=False, s=sid, t=title: self._acp_pick_session(s, t))

    def _acp_pick_session(self, session_id: str, title: str) -> None:
        self.new_chat(warm=False)
        self._shutdown_acp(close_proc=False, reset_resume=True)
        self._acp_resume_id = session_id
        self._acp_session_title = title
        self._add_row("note", f"Loading Antigravity session: {title}...")
        self._warm_acp_session()
        self._refresh_title()

    def _build_acp_model_menu(self, menu: QMenu) -> QMenu:
        p = self._plugin
        session = self._acp_session
        options = session.config_options if (session is not None and session.config_options) else self._acp_cached_options
        by_id = {opt.id: opt for opt in options}

        if session is None and not self._acp_warming:
            self._warm_acp_session()

        # 1. Models directly at top level (one click, matching Paperduck API mode).
        model_opt = by_id.get("model")
        if model_opt is not None and model_opt.options:
            cur_model = model_opt.current_value or str(getattr(p, "acp_model", "") or "")
            model_group = QActionGroup(menu)
            model_group.setExclusive(True)
            for choice in model_opt.options:
                act = menu.addAction(choice.name.replace("&", "&&"))
                act.setCheckable(True)
                act.setChecked(choice.value == cur_model)
                act.triggered.connect(lambda _c=False, val=choice.value: self._acp_set_option("model", val))
                model_group.addAction(act)
        else:
            label = "Loading Antigravity models..." if self._acp_warming else "Opening Antigravity session..."
            info = menu.addAction(label)
            info.setEnabled(False)

        menu.addSeparator()

        # 2. Thinking Level and Mode submenus with human-readable active values.
        for cid in ("thought_level", "mode"):
            opt = by_id.get(cid)
            if opt is None or not opt.options:
                continue
            cur_val = opt.current_value
            cur_name = next((c.name for c in opt.options if c.value == cur_val), cur_val)
            sub = style_menu(QMenu(f"{opt.name}: {cur_name}".replace("&", "&&"), menu))
            menu.addMenu(sub)
            grp = QActionGroup(sub)
            grp.setExclusive(True)
            for choice in opt.options:
                act = sub.addAction(choice.name.replace("&", "&&"))
                act.setCheckable(True)
                act.setChecked(choice.value == cur_val)
                if choice.description:
                    act.setToolTip(choice.description)
                act.triggered.connect(lambda _c=False, opt_id=opt.id, val=choice.value: self._acp_set_option(opt_id, val))
                grp.addAction(act)

        for opt in options:
            if opt.id in ("model", "thought_level", "mode") or not opt.options:
                continue
            cur_name = next((c.name for c in opt.options if c.value == opt.current_value), opt.current_value)
            sub = style_menu(QMenu(f"{opt.name}: {cur_name}".replace("&", "&&"), menu))
            menu.addMenu(sub)
            grp = QActionGroup(sub)
            grp.setExclusive(True)
            for choice in opt.options:
                act = sub.addAction(choice.name.replace("&", "&&"))
                act.setCheckable(True)
                act.setChecked(choice.value == opt.current_value)
                act.triggered.connect(lambda _c=False, opt_id=opt.id, val=choice.value: self._acp_set_option(opt_id, val))
                grp.addAction(act)

        menu.addSeparator()

        # 3. ACP controls & session tools.
        mcp_act = menu.addAction("Paperduck desktop tools (MCP)")
        mcp_act.setCheckable(True)
        mcp_act.setChecked(bool(getattr(p, "acp_mcp", True)))
        mcp_act.triggered.connect(lambda _c=False: self._acp_toggle_mcp())

        user_mcp_act = menu.addAction("Paperduck mcp.json servers")
        user_mcp_act.setCheckable(True)
        user_mcp_act.setChecked(bool(getattr(p, "acp_user_mcp", False)))
        user_mcp_act.setToolTip("Bridge servers configured in Paperduck's mcp.json into ACP sessions.")
        user_mcp_act.triggered.connect(lambda _c=False: self._acp_toggle_user_mcp())

        sb_act = menu.addAction("Terminal sandbox (--sandbox)")
        sb_act.setCheckable(True)
        sb_act.setChecked(bool(getattr(p, "acp_sandbox", False)))
        sb_act.triggered.connect(lambda _c=False: self._acp_toggle_sandbox())

        usage_act = menu.addAction("Show context usage")
        usage_act.triggered.connect(lambda _c=False: self._acp_usage())

        res_menu = style_menu(QMenu("Resume CLI session", menu))
        menu.addMenu(res_menu)
        self._acp_resume_menu(res_menu)

        menu.addSeparator()

        # 4. Engine switch & API setup at bottom (out of the way of daily model switching).
        engine_menu = style_menu(QMenu("Engine: Antigravity (ACP)", menu))
        menu.addMenu(engine_menu)
        eg = QActionGroup(engine_menu)
        eg.setExclusive(True)
        for key, label in (("api", "Paperduck API (BYOK)"), ("acp", "Antigravity (ACP, local only)")):
            act = engine_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == "acp")
            act.triggered.connect(lambda _c=False, k=key: self._set_backend(k))
            eg.addAction(act)

        menu.addAction("Setup (Paperduck API)...").triggered.connect(lambda _c=False: self.show_setup())
        return menu

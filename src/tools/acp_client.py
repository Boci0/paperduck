"""Minimal ToS-safe client for unmodified `agy acp --stdio` (Agent Client Protocol v1).

Anti-ban and boundary invariants (enforced here, never bypassed by callers):
- Launches only the official unmodified `agy` executable with `acp --stdio` (plus optional
  `--sandbox` and `--add-dir <dir>`). Forbidden flags (`--agent`, `--dangerously-skip-permissions`,
  `--cloud_code_endpoint`, `--override_user_agent_name`, `--use_stubby_auth`) are rejected.
- Never reads, copies, parses, or transmits Antigravity/Google OAuth tokens or CLI credential files.
- Never modifies `~/.gemini/antigravity-cli/settings.json` or `~/.gemini/config/mcp_config.json`.
- Never injects custom system prompts via `_meta.antigravity.systemPrompt.append`; Antigravity owns
  its native identity, prompt, history, tools, and permission policy.
- Never performs automatic retries on errors/quota limits or runs unattended background turns.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from src import __version__

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
AUTH_REQUIRED_CODE = -32000
SESSION_NOT_FOUND_CODE = -32002
METHOD_NOT_FOUND_CODE = -32601
MAX_STDERR_BYTES = 16_384
DEFAULT_INIT_TIMEOUT_S = 30.0
DEFAULT_CALL_TIMEOUT_S = 30.0

# Hard-blocked CLI flags:
# - `--agent`: triggers a 4x quota multiplier / custom CLI agent routing.
# - `--dangerously-skip-permissions`: disables Antigravity's own safety prompts.
# - `--cloud_code_endpoint`, `--override_user_agent_name`, `--use_stubby_auth`: spoofing/proxy flags.
FORBIDDEN_FLAGS = frozenset({
    "--agent",
    "--dangerously-skip-permissions",
    "--cloud_code_endpoint",
    "--override_user_agent_name",
    "--use_stubby_auth",
    "--worker",
    "--is_google_internal",
    "--is_google3_workspace",
})


class AcpError(RuntimeError):
    """Structured error from `agy acp` JSON-RPC or subprocess lifecycle."""

    def __init__(self, message: str, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data

    @property
    def auth_required(self) -> bool:
        return self.code == AUTH_REQUIRED_CODE or "authentication required" in str(self).lower()

    @property
    def session_not_found(self) -> bool:
        return self.code == SESSION_NOT_FOUND_CODE


@dataclass
class AcpOption:
    value: str
    name: str
    description: str = ""


@dataclass
class AcpConfigOption:
    id: str
    name: str
    category: str
    current_value: str
    options: list[AcpOption] = field(default_factory=list)


@dataclass
class AcpSessionInfo:
    session_id: str
    cwd: str
    config_options: list[AcpConfigOption] = field(default_factory=list)
    current_mode: str = "default"
    current_model: str = ""

    def option(self, config_id: str) -> AcpConfigOption | None:
        for item in self.config_options:
            if item.id == config_id:
                return item
        return None

    def option_label(self, config_id: str, value: str | None = None) -> str:
        """Human display label for a config option value, falling back to the raw value."""
        opt = self.option(config_id)
        if opt is None:
            return value or ""
        target = opt.current_value if value is None else value
        for choice in opt.options:
            if choice.value == target:
                return choice.name
        return target

    def has_option_value(self, config_id: str, value: str) -> bool:
        opt = self.option(config_id)
        if opt is None or not value:
            return False
        return any(choice.value == value for choice in opt.options)

    def set_local_option(self, config_id: str, value: str) -> None:
        """Optimistically update local option state (reverted or overwritten by server response)."""
        opt = self.option(config_id)
        if opt is not None:
            opt.current_value = value
        if config_id == "model":
            self.current_model = value
        elif config_id == "mode":
            self.current_mode = value

    def update_config_options(self, raw_options: Any) -> None:
        parsed = parse_config_options(raw_options)
        if parsed:
            self.config_options = parsed
            mode_opt = self.option("mode")
            if mode_opt is not None and mode_opt.current_value:
                self.current_mode = mode_opt.current_value
            model_opt = self.option("model")
            if model_opt is not None and model_opt.current_value:
                self.current_model = model_opt.current_value


def find_agy() -> str | None:
    """Locate the official unmodified `agy` executable without CWD hijacking or `.cmd` shims."""
    cwd_resolved = None
    try:
        cwd_resolved = Path.cwd().resolve()
    except OSError:
        pass
    raw_path = os.environ.get("PATH", "")
    safe_dirs: list[str] = []
    for entry in raw_path.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned or cleaned == ".":
            continue
        try:
            resolved = Path(cleaned).resolve()
        except OSError:
            continue
        if cwd_resolved is not None and resolved == cwd_resolved:
            continue
        safe_dirs.append(cleaned)
    hit = shutil.which("agy", path=os.pathsep.join(safe_dirs)) if safe_dirs else None
    if hit:
        suffix = Path(hit).suffix.lower()
        if os.name != "nt" or suffix in (".exe", ".com"):
            return hit
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "agy" / "bin" / "agy.exe")
    candidates.append(Path.home() / ".local" / "bin" / "agy.exe")
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def build_acp_argv(
    agy_path: str,
    *,
    sandbox: bool = False,
    add_dirs: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """Construct the strictly bounded argv for `agy acp --stdio`."""
    if not agy_path or not isinstance(agy_path, str):
        raise ValueError("agy path is required")
    argv = [agy_path, "acp", "--stdio"]
    if sandbox:
        argv.append("--sandbox")
    for raw_dir in add_dirs:
        if not raw_dir:
            continue
        cleaned = str(raw_dir).strip()
        if not cleaned or cleaned.startswith("-"):
            raise ValueError(f"invalid add-dir value: {cleaned!r}")
        argv.extend(["--add-dir", cleaned])
    for token in argv:
        flag = token.split("=", 1)[0]
        if flag in FORBIDDEN_FLAGS:
            raise ValueError(f"forbidden agy flag blocked: {flag}")
    return argv


def parse_config_options(raw: Any) -> list[AcpConfigOption]:
    if not isinstance(raw, list):
        return []
    out: list[AcpConfigOption] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "")
        if not cid:
            continue
        opts: list[AcpOption] = []
        raw_opts = item.get("options")
        if isinstance(raw_opts, list):
            for entry in raw_opts:
                if isinstance(entry, dict) and entry.get("value") is not None:
                    opts.append(AcpOption(
                        value=str(entry.get("value")),
                        name=str(entry.get("name") or entry.get("value")),
                        description=str(entry.get("description") or ""),
                    ))
                elif isinstance(entry, dict) and isinstance(entry.get("options"), list):
                    for sub in entry["options"]:
                        if isinstance(sub, dict) and sub.get("value") is not None:
                            opts.append(AcpOption(
                                value=str(sub.get("value")),
                                name=str(sub.get("name") or sub.get("value")),
                                description=str(sub.get("description") or ""),
                            ))
        out.append(AcpConfigOption(
            id=cid,
            name=str(item.get("name") or cid),
            category=str(item.get("category") or cid),
            current_value=str(item.get("currentValue") or ""),
            options=opts,
        ))
    return out


def parse_session_info(session_id: str, cwd: str, result: dict[str, Any]) -> AcpSessionInfo:
    info = AcpSessionInfo(session_id=session_id, cwd=cwd)
    info.update_config_options(result.get("configOptions"))
    modes = result.get("modes")
    if isinstance(modes, dict) and modes.get("currentModeId"):
        info.current_mode = str(modes["currentModeId"])
    models = result.get("models")
    if isinstance(models, dict) and models.get("currentModelId") and not info.current_model:
        info.current_model = str(models["currentModelId"])
    return info


def extract_chunk_text(update: dict[str, Any]) -> str:
    """Pull text out of an ACP `agent_message_chunk` or `agent_thought_chunk` update."""
    content = update.get("content")
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
    elif isinstance(content, list):
        return "".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    text = update.get("text")
    return text if isinstance(text, str) else ""


_BRAIN_LINK_RE = re.compile(r"file:///[^\s)\]>\"']+|(?:[A-Za-z]:[/\\]|\.gemini[/\\])[^\s)\]>\"']+\.(?:md|txt|pdf|docx|csv|json|png|jpe?g|webp|gif)", re.I)
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_SAFE_BRAIN_EXTS = _IMAGE_EXTS | frozenset({".md", ".txt", ".pdf", ".docx", ".xlsx", ".pptx", ".csv", ".json"})


def acp_brain_dir(session_id: str) -> Path | None:
    """Return the canonical Antigravity CLI brain directory for `session_id`, if valid."""
    if not session_id or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", session_id):
        return None
    return (Path.home() / ".gemini" / "antigravity-cli" / "brain" / session_id).resolve()


def acp_brain_file(raw: str, session_id: str) -> Path | None:
    """Resolve `raw` (`file:///` URL or path) strictly to an existing safe file inside `brain/<session_id>/`."""
    root = acp_brain_dir(session_id)
    if root is None or not raw:
        return None
    text = raw.strip()
    if text.lower().startswith("file:"):
        parsed = urlsplit(text)
        if parsed.netloc not in ("", "localhost"):
            return None
        path_str = unquote(parsed.path)
        if len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
    else:
        path_str = unquote(text)
    if path_str.startswith((".gemini/", ".gemini\\")):
        candidate_raw = Path.home() / path_str
    else:
        candidate_raw = Path(path_str)
    try:
        candidate = candidate_raw.resolve()
    except (OSError, ValueError):
        return None
    try:
        if not candidate.is_relative_to(root):
            return None
    except ValueError:
        return None
    if not candidate.is_file() or candidate.suffix.lower() not in _SAFE_BRAIN_EXTS:
        return None
    return candidate


def extract_brain_artifacts(text: str, session_id: str, *, max_items: int = 8) -> tuple[list[Path], list[Path]]:
    """Return (image_paths, doc_paths) referenced in `text` that live safely inside `brain/<session_id>/`."""
    images: list[Path] = []
    docs: list[Path] = []
    seen: set[Path] = set()
    for match in _BRAIN_LINK_RE.findall(text or ""):
        clean = match.rstrip(".,;:")
        resolved = acp_brain_file(clean, session_id)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)
        if resolved.suffix.lower() in _IMAGE_EXTS:
            if len(images) < max_items:
                images.append(resolved)
        elif len(docs) < max_items:
            docs.append(resolved)
        if len(images) >= max_items and len(docs) >= max_items:
            break
    return images, docs


def extract_session_title(update: dict[str, Any]) -> str:
    title = update.get("title")
    if isinstance(title, str) and title.strip():
        return " ".join(title.split())[:60]
    return ""


def tool_call_id(update: dict[str, Any]) -> str:
    for key in ("toolCallId", "id"):
        val = update.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def format_tool_summary(update: dict[str, Any]) -> str:
    """Concise single-line label for an ACP `tool_call` or `tool_call_update` event."""
    raw_title = str(update.get("title") or update.get("name") or update.get("kind") or "tool")
    title = " ".join(raw_title.split())
    if re.search(r"python(?:\.exe)?\b", title, re.I) and (" -c " in title or "C:\\" in title or "fetch_" in title or len(title) > 56):
        title = "Python script"
    elif title.endswith(" on Web"):
        query = title[:-7].strip()
        if query.startswith('"') and query.endswith('"') and len(query) >= 2:
            query = query[1:-1]
        query = query.replace('\\"', '"')
        title = f"Web search: {query}"
    elif title.startswith("File ") and ("/" in title or "\\" in title):
        tail = title[5:].replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        title = f"File {tail}" if tail else "File"
    if len(title) > 68:
        title = title[:65] + "..."
    status = str(update.get("status") or "").strip().lower()
    if status == "completed":
        return f"Done: {title}"
    if status in ("failed", "error"):
        return f"Failed: {title}"
    if status in ("pending", "in_progress", "running"):
        return f"Running: {title}"
    return title


def format_permission_detail(params: dict[str, Any]) -> tuple[str, str, str]:
    """Return (title, summary, detail_text) for an ACP `session/request_permission` request."""
    tool = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    title = str(tool.get("title") or tool.get("name") or tool.get("kind") or "Antigravity action").strip()
    kind = str(tool.get("kind") or "").strip()
    summary = f"Antigravity asks permission to run: {title}" + (f" ({kind})" if kind and kind not in title else "")
    parts: list[str] = []
    locations = tool.get("locations")
    if isinstance(locations, list):
        paths = [str(loc.get("path")) for loc in locations if isinstance(loc, dict) and loc.get("path")]
        if paths:
            parts.append("Files: " + ", ".join(paths[:8]))
    raw_in = tool.get("rawInput")
    if raw_in:
        if isinstance(raw_in, str):
            parts.append(raw_in[:2000])
        elif isinstance(raw_in, dict):
            try:
                parts.append(json.dumps(raw_in, indent=2, ensure_ascii=False)[:2000])
            except (TypeError, ValueError):
                parts.append(str(raw_in)[:2000])
    content = tool.get("content")
    if isinstance(content, list):
        for item in content[:3]:
            if not isinstance(item, dict):
                continue
            ctype = item.get("type")
            if ctype == "diff" and item.get("path"):
                old_t = str(item.get("oldText") or "")[:400]
                new_t = str(item.get("newText") or "")[:800]
                parts.append(f"Diff {item['path']}:\n- {old_t}\n+ {new_t}" if old_t else f"Write {item['path']}:\n+ {new_t}")
            elif ctype == "content" and isinstance(item.get("content"), dict):
                text = item["content"].get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip()[:1000])
    return title, summary, "\n\n".join(parts)[:2500]


def permission_selected(option_id: str) -> dict[str, Any]:
    return {"outcome": {"outcome": "selected", "optionId": option_id}}


def permission_cancelled() -> dict[str, Any]:
    return {"outcome": {"outcome": "cancelled"}}


def friendly_acp_error(error: BaseException | str) -> str:
    if isinstance(error, AcpError) and error.auth_required:
        return (
            "Antigravity sign-in required. Run `agy` or `agy acp --login` once in a terminal, "
            "then retry here. Paperduck never reads or stores Antigravity tokens."
        )
    text = str(error).strip()
    if "authentication required" in text.lower():
        return (
            "Antigravity sign-in required. Run `agy` or `agy acp --login` once in a terminal, "
            "then retry here."
        )
    return text or "Antigravity ACP error."


class AcpClient:
    """Bidirectional JSON-RPC 2.0 client over stdio to unmodified `agy acp --stdio`."""

    def __init__(
        self,
        *,
        agy_path: str | None = None,
        sandbox: bool = False,
        add_dirs: tuple[str, ...] = (),
        on_update: Callable[[dict[str, Any]], None] | None = None,
        on_permission: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        on_exit: Callable[[str], None] | None = None,
    ) -> None:
        self._agy_path = agy_path
        self._sandbox = bool(sandbox)
        self._add_dirs = tuple(add_dirs)
        self._on_update = on_update
        self._on_permission = on_permission
        self._on_exit = on_exit

        self._proc: subprocess.Popen[bytes] | None = None
        self._stdout_thread: threading.Thread | None = None
        self._life_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[Any]]] = {}
        self._draining_turns: dict[int, threading.Event] = {}
        self._prev_turn_done = threading.Event()
        self._prev_turn_done.set()
        self._next_id = 0
        self._stderr = bytearray()
        self._stderr_lock = threading.Lock()
        self._closed = False
        self._init_result: dict[str, Any] = {}
        self._turn_lock = threading.Lock()

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._closed

    @property
    def sandbox(self) -> bool:
        return self._sandbox

    @property
    def init_result(self) -> dict[str, Any]:
        return dict(self._init_result)

    @property
    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return bytes(self._stderr).decode("utf-8", "replace").strip()[-800:]

    def start(self, *, timeout: float = DEFAULT_INIT_TIMEOUT_S) -> dict[str, Any]:
        with self._life_lock:
            if self.alive and self._init_result:
                return dict(self._init_result)
            if self._proc is not None:
                self._close_locked()
            agy_path = self._agy_path or find_agy()
            if not agy_path:
                raise AcpError("Antigravity CLI (`agy`) not found on PATH or %LOCALAPPDATA%\\agy\\bin\\agy.exe.")
            argv = build_acp_argv(agy_path, sandbox=self._sandbox, add_dirs=self._add_dirs)
            self._closed = False
            self._init_result = {}
            with self._stderr_lock:
                self._stderr.clear()
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._proc = proc
            t_out = threading.Thread(target=self._read_stdout, args=(proc,), daemon=True, name="agy-acp-stdout")
            self._stdout_thread = t_out
            t_out.start()
            threading.Thread(target=self._read_stderr, args=(proc,), daemon=True, name="agy-acp-stderr").start()
            try:
                result = self.request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "paperduck", "version": __version__},
                    },
                    timeout=timeout,
                )
                if not isinstance(result, dict):
                    raise AcpError("Unexpected initialize response from agy acp.")
                self._init_result = result
                return dict(result)
            except BaseException:
                self._close_locked()
                raise

    def _read_stdout(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        if stream is None:
            return
        reason = "closed"
        try:
            for raw in stream:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    logger.debug("ignoring non-JSON ACP stdout line: %s", line[:200])
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except (OSError, ValueError) as exc:
            reason = str(exc)
        finally:
            if self._proc is proc:
                tail = self.stderr_tail
                self._fail_pending(AcpError(f"Antigravity ACP exited ({reason})." + (f" {tail}" if tail else "")))
                if not self._closed and self._on_exit is not None:
                    try:
                        self._on_exit(tail or reason)
                    except Exception:
                        logger.exception("ACP on_exit callback failed")

    def _read_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stderr
        if stream is None:
            return
        while True:
            try:
                chunk = stream.read(1024)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with self._stderr_lock:
                self._stderr.extend(chunk)
                if len(self._stderr) > MAX_STDERR_BYTES:
                    del self._stderr[:len(self._stderr) - MAX_STDERR_BYTES]

    def _fail_pending(self, err: AcpError) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
            draining = list(self._draining_turns.values())
            self._draining_turns.clear()
            self._prev_turn_done.set()
        for evt, slot in items:
            slot.append((None, err))
            evt.set()
        for evt in draining:
            evt.set()

    def _dispatch(self, msg: dict[str, Any]) -> None:
        if "method" not in msg and "id" in msg:
            req_id = msg.get("id")
            if isinstance(req_id, int) and not isinstance(req_id, bool):
                with self._pending_lock:
                    entry = self._pending.pop(req_id, None)
                    drain_evt = self._draining_turns.pop(req_id, None)
                    if drain_evt is not None and not self._draining_turns:
                        self._prev_turn_done.set()
                if drain_evt is not None:
                    drain_evt.set()
                if entry is not None:
                    evt, slot = entry
                    if "error" in msg and isinstance(msg["error"], dict):
                        err = msg["error"]
                        slot.append((None, AcpError(
                            str(err.get("message") or "ACP error"),
                            code=err.get("code") if isinstance(err.get("code"), int) else None,
                            data=err.get("data"),
                        )))
                    else:
                        slot.append((msg.get("result"), None))
                    evt.set()
            return

        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if "id" not in msg:
            if method == "session/update" and self._on_update is not None:
                try:
                    self._on_update(params)
                except Exception:
                    logger.exception("ACP on_update failed")
            return

        req_id = msg["id"]
        if method == "session/request_permission":
            threading.Thread(
                target=self._handle_permission,
                args=(req_id, params),
                daemon=True,
                name="agy-acp-perm",
            ).start()
            return
        try:
            self._send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": METHOD_NOT_FOUND_CODE, "message": f"Method not supported: {method}"},
            })
        except (AcpError, OSError):
            pass

    def _handle_permission(self, req_id: Any, params: dict[str, Any]) -> None:
        outcome = permission_cancelled()
        if self._on_permission is not None and not self._closed:
            try:
                got = self._on_permission(params)
                if isinstance(got, dict) and "outcome" in got:
                    outcome = got
            except Exception:
                logger.exception("ACP on_permission failed")
                outcome = permission_cancelled()
        if self._closed:
            return
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "result": outcome})
        except (AcpError, OSError):
            pass

    def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.closed:
            raise AcpError("Antigravity ACP process is not running.")
        payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise AcpError(f"Failed to write to agy acp: {exc}") from None

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = DEFAULT_CALL_TIMEOUT_S,
        cancel: threading.Event | None = None,
        drain_on_cancel: bool = False,
    ) -> Any:
        with self._pending_lock:
            self._next_id += 1
            req_id = self._next_id
            evt = threading.Event()
            slot: list[Any] = []
            self._pending[req_id] = (evt, slot)
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except Exception:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        if timeout is None and cancel is None:
            evt.wait()
        else:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not evt.is_set():
                if cancel is not None and cancel.is_set():
                    break
                wait_s = 0.1
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        with self._pending_lock:
                            self._pending.pop(req_id, None)
                        raise AcpError(f"ACP request timed out: {method}")
                    wait_s = min(wait_s, left)
                evt.wait(wait_s)
        if not slot:
            with self._pending_lock:
                self._pending.pop(req_id, None)
                if drain_on_cancel and not evt.is_set():
                    self._draining_turns[req_id] = evt
                    self._prev_turn_done.clear()
            raise AcpError("cancelled")
        result, err = slot[0]
        if err is not None:
            raise err
        return result

    def new_session(self, cwd: str, mcp_servers: list[dict[str, Any]] | tuple[dict[str, Any], ...] = ()) -> AcpSessionInfo:
        res = self.request("session/new", {"cwd": cwd, "mcpServers": list(mcp_servers)})
        if not isinstance(res, dict) or not res.get("sessionId"):
            raise AcpError("agy acp returned no sessionId.")
        return parse_session_info(str(res["sessionId"]), cwd, res)

    def load_session(
        self,
        session_id: str,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    ) -> AcpSessionInfo:
        res = self.request("session/load", {
            "sessionId": session_id,
            "cwd": cwd,
            "mcpServers": list(mcp_servers),
        })
        if not isinstance(res, dict):
            res = {}
        return parse_session_info(session_id, cwd, res)

    def list_sessions(self) -> list[dict[str, Any]]:
        res = self.request("session/list", {})
        if isinstance(res, dict) and isinstance(res.get("sessions"), list):
            return [s for s in res["sessions"] if isinstance(s, dict) and s.get("sessionId")]
        return []

    def close_session(self, session_id: str) -> None:
        if not session_id or not self.alive:
            return
        try:
            self.request("session/close", {"sessionId": session_id}, timeout=5.0)
        except Exception:
            pass

    def set_config_option(self, session_id: str, config_id: str, value: str) -> list[AcpConfigOption]:
        res = self.request("session/set_config_option", {
            "sessionId": session_id,
            "configId": config_id,
            "value": value,
        })
        if isinstance(res, dict):
            return parse_config_options(res.get("configOptions"))
        return []

    def set_mode(self, session_id: str, mode_id: str) -> None:
        self.request("session/set_mode", {"sessionId": session_id, "modeId": mode_id})

    def prompt(
        self,
        session_id: str,
        blocks: list[dict[str, Any]],
        *,
        cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run one user turn in `session_id`; waits briefly if a just-cancelled turn is unwinding."""
        if not self._turn_lock.acquire(timeout=2.0):
            raise AcpError("An Antigravity turn is already running in this session.")
        try:
            # Wait briefly for a previously cancelled `session/prompt` response so chunks never interleave.
            deadline = time.monotonic() + 5.0
            while not self._prev_turn_done.is_set():
                if cancel is not None and cancel.is_set():
                    raise AcpError("cancelled")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AcpError("Previous Antigravity turn is still cancelling; wait a moment and retry.")
                self._prev_turn_done.wait(min(0.1, left))
            res = self.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": blocks},
                timeout=None,
                cancel=cancel,
                drain_on_cancel=True,
            )
            return res if isinstance(res, dict) else {}
        finally:
            self._turn_lock.release()

    def cancel(self, session_id: str) -> None:
        if not session_id or not self.alive:
            return
        try:
            self.notify("session/cancel", {"sessionId": session_id})
        except (AcpError, OSError):
            pass

    def close(self, session_id: str = "") -> None:
        if (session_id and self.alive and not self._closed
                and threading.current_thread() is not self._stdout_thread):
            self.close_session(session_id)
        with self._life_lock:
            self._close_locked()

    def _close_locked(self) -> None:
        self._closed = True
        proc, self._proc = self._proc, None
        self._stdout_thread = None
        self._init_result = {}
        self._fail_pending(AcpError("Antigravity ACP closed."))
        if proc is None:
            return
        with self._write_lock:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe is not None and not pipe.closed:
                    pipe.close()
            except OSError:
                pass

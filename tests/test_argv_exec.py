"""run_process (one program, its own argument list, no shell) and the archive tools' host wiring.

The bug these exist for: about six rounds lost to cmd.exe and PowerShell quoting ("head is not recognized",
PowerShell expanding $(...) inside a quoted device command), and a hand-written parser trusted over unrar.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from src.tools import ai_tools
from src.tools.ai_tools import BackgroundProcs, TOOL_SPECS, resolve_program, run_command, run_process

# a path that breaks a shell line apart in every way at once
TRICKY = 'a & b "quoted" $x | y 中文'


def _argv_echo(argument: str) -> list[str]:
    """Arguments that make Python print the argument's UTF-8 bytes, so no console code page gets in the way."""
    return ["-c", "import sys;print(sys.argv[1].encode('utf-8').hex())", argument]


def test_resolve_program_by_path_name_and_miss(tmp_path: Path) -> None:
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"MZ")
    assert resolve_program(tmp_path, str(exe)) == exe
    assert resolve_program(tmp_path, "tool.exe") == exe  # a local program the user keeps in the folder
    assert resolve_program(tmp_path, "no-such-program-xyz") is None
    assert resolve_program(tmp_path, "sub/other.exe") is None  # a path that does not exist is not invented


def test_a_name_on_path_is_found() -> None:
    assert resolve_program(Path.cwd(), "cmd.exe") is not None


def test_arguments_reach_the_program_exactly_as_given() -> None:
    out = run_process(Path.cwd(), sys.executable, _argv_echo(TRICKY))
    assert out.startswith("exit code 0")
    assert TRICKY.encode("utf-8").hex() in out  # nothing split it, expanded it or re-quoted it


def test_the_same_argument_through_the_shell_does_not_survive() -> None:
    """Why run_process exists: the shell mangles what an argument list cannot."""
    line = f'"{sys.executable}" -c "import sys;print(sys.argv[1].encode(\'utf-8\').hex())" "{TRICKY}"'
    out = run_command(Path.cwd(), line)
    assert TRICKY.encode("utf-8").hex() not in out


def test_a_missing_program_is_named_with_the_way_out() -> None:
    out = run_process(Path.cwd(), "no-such-program-xyz", [])
    assert "no program named" in out
    assert "run_command" in out


def test_args_must_be_a_list() -> None:
    out = run_process(Path.cwd(), sys.executable, "-c print(1)")
    assert "args must be a list of strings" in out


def test_a_slow_program_is_stopped_at_the_timeout() -> None:
    out = run_process(Path.cwd(), sys.executable, ["-c", "import time;time.sleep(10)"], timeout=2)
    assert out.startswith("stopped after 2 s")


def test_run_command_still_runs_shell_builtins_and_chains() -> None:
    out = run_command(Path.cwd(), "echo one & echo two")
    assert "one" in out and "two" in out


def test_background_processes_accept_an_argv_run(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("background job objects are Windows only")
    procs = BackgroundProcs()
    started = procs.start(tmp_path, argv=[sys.executable, "-c", "print('ready-argv')"])
    assert started.startswith("started bg")
    name = started.split()[1].rstrip(";")
    text = ""
    for _ in range(40):
        text = procs.read(name)
        if "ready-argv" in text:
            break
        time.sleep(0.1)
    assert "ready-argv" in text


class _StubHost:
    """Just enough of AiToolHost for the archive branches: no Qt, no chat, no approvals UI."""

    def __init__(self, project: Path, allow: bool = True) -> None:
        self._project_dir = project
        self._allow = allow
        self.cancel = threading.Event()
        self.procs = BackgroundProcs()
        self.outside = False
        self.asked: list[tuple[str, str, str]] = []

    def _project(self) -> Path:
        return self._project_dir

    def _allowed(self, key: str, text: str, what: str, risk: str = "", **kw: object) -> bool:
        self.asked.append((key, text, what))
        return self._allow

    def _on_gui(self, fn: object) -> None:
        return None


def _zip(tmp_path: Path) -> Path:
    path = tmp_path / "pack.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", "hello")
    return path


def test_listing_an_archive_asks_for_no_approval(tmp_path: Path) -> None:
    from src.ui.ai_tool_host import AiToolHost

    host = _StubHost(tmp_path)
    out = AiToolHost._list_archive(host, {"path": str(_zip(tmp_path))})
    assert "1 entry" in out
    assert host.asked == []  # a read is its own evidence


def test_extraction_asks_once_and_reports_what_landed(tmp_path: Path) -> None:
    from src.ui.ai_tool_host import AiToolHost

    host = _StubHost(tmp_path)
    out = AiToolHost._extract_archive(host, {"path": str(_zip(tmp_path)), "dest": str(tmp_path / "out")})
    assert "1 file" in out
    assert (tmp_path / "out" / "a.txt").read_text() == "hello"
    assert [key for key, _t, _w in host.asked] == ["extract_archive"]


def test_a_declined_extraction_writes_nothing(tmp_path: Path) -> None:
    from src.ui.ai_tool_host import AiToolHost

    host = _StubHost(tmp_path, allow=False)
    out = AiToolHost._extract_archive(host, {"path": str(_zip(tmp_path)), "dest": str(tmp_path / "out")})
    assert "declined" in out
    assert not (tmp_path / "out").exists()


def test_the_password_never_appears_in_the_approval_text(tmp_path: Path) -> None:
    from src.ui.ai_tool_host import AiToolHost

    host = _StubHost(tmp_path)
    AiToolHost._extract_archive(host, {"path": str(_zip(tmp_path)), "dest": str(tmp_path / "out"),
                                       "password": "bms07-secret"})
    assert all("bms07-secret" not in text for _k, text, _w in host.asked)


def test_the_new_tools_are_offered_and_gated() -> None:
    names = {s["function"]["name"] for s in TOOL_SPECS}
    assert {"run_process", "list_archive", "extract_archive"} <= names
    assert {"run_process", "extract_archive"} <= ai_tools.APPROVED_TOOLS
    assert "list_archive" not in ai_tools.APPROVED_TOOLS

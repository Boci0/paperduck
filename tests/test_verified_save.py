"""The Qt picker supplies a destination. Only the active worker may commit it."""
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from src.ui import ai_tool_host as host


def fixture_host(path):
    def invoke(choose, timeout):
        result = []
        choose(result.append)
        return result[0]

    return SimpleNamespace(cancel=threading.Event(), saved=[], _pick_save_path=lambda name: path, _on_gui=invoke)


@pytest.mark.parametrize("content", ["", "one\r\ntwo\n", "caf\u00e9 \U0001f986"])
def test_atomic_save_exact_bytes(tmp_path, content):
    path = tmp_path / "chosen.txt"
    path.write_bytes(b"old")
    fake = fixture_host(path)
    result = host.AiToolHost._save_file(fake, "suggested.txt", content)
    assert result == f"saved to {path}" and fake.saved == [path]
    assert path.read_bytes() == content.encode("utf-8")
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("reason", ["stop", "new answer", "timeout"])
def test_late_dialog_cannot_overwrite(tmp_path, monkeypatch, reason):
    path = tmp_path / "chosen.txt"
    path.write_bytes(b"original")
    fake = fixture_host(path)
    now = [0.0]
    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def picker(name):
        if reason == "stop":
            fake.cancel.set()
        elif reason == "new answer":
            fake.cancel = threading.Event()
        else:
            now[0] = host.SAVE_TIMEOUT_S + 1
        return path

    fake._pick_save_path = picker
    result = host.AiToolHost._save_file(fake, "chosen.txt", "replacement")
    assert result.startswith("error") and not fake.saved
    assert path.read_bytes() == b"original"


def test_worker_timeout_discards_late_callback(tmp_path):
    path = tmp_path / "file.txt"
    fake = fixture_host(path)
    pending = []
    fake._on_gui = lambda fn, timeout: pending.append(fn)
    assert "in time" in host.AiToolHost._save_file(fake, "file.txt", "late")
    pending[0](lambda choice: None)
    assert not path.exists() and not fake.saved


@pytest.mark.parametrize("mode", ["short", "long", "unreadable"])
def test_failed_readback_never_publishes_saved_row(tmp_path, monkeypatch, mode):
    from io import BytesIO

    path = tmp_path / "chosen.txt"
    fake = fixture_host(path)
    original = Path.open

    def readback(self, flags="r", *a, **kw):
        if self == path and flags == "rb":
            if mode == "unreadable":
                raise PermissionError()
            return BytesIO(b"te" if mode == "short" else b"text plus")
        return original(self, flags, *a, **kw)

    monkeypatch.setattr(Path, "open", readback)
    result = host.AiToolHost._save_file(fake, "chosen.txt", "text")
    assert "committed but verification failed" in result and not fake.saved


def test_cancel_during_staging_keeps_existing_file(tmp_path, monkeypatch):
    path = tmp_path / "chosen.txt"
    path.write_bytes(b"old")
    fake = fixture_host(path)

    class PausedSave(host.QSaveFile):
        def write(self, data):
            count = super().write(data)
            fake.cancel.set()
            return count

    monkeypatch.setattr(host, "QSaveFile", PausedSave)
    assert "stopped" in host.AiToolHost._save_file(fake, "chosen.txt", "new")
    assert path.read_bytes() == b"old" and not fake.saved and list(tmp_path.iterdir()) == [path]

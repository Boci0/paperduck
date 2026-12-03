"""Archives: name the real format, use the reference decoder, and never call a file corrupt.

The bug these tests exist for: two 7-Zip builds said "Can not open the file as archive" and the answer to the
user was "these are not valid RAR archives, possibly corrupt uploads". UnRAR opened them on the first try.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest

from src.tools import archives
from src.tools.archives import Decoder, archive_kind, decoder_report, extract_archive, find_decoders, human_size, list_archive, plan_extract

RAR5 = b"Rar!\x1a\x07\x01\x00"
RAR4 = b"Rar!\x1a\x07\x00"


@pytest.fixture()
def fake_exes(tmp_path: Path) -> list[Path]:
    """A folder holding decoders, so no test depends on what the machine has installed."""
    for name in ("unrar.exe", "7z.exe"):
        (tmp_path / name).write_bytes(b"MZ fake")
    return [tmp_path]


def _rar(tmp_path: Path, name: str = "pack.rar") -> Path:
    path = tmp_path / name
    path.write_bytes(RAR5 + b"\x00" * 64)
    return path


def _decoder(tmp_path: Path, kind: str = "unrar", name: str = "") -> Decoder:
    return Decoder(name or ("UnRAR" if kind == "unrar" else "7-Zip"), kind, tmp_path / f"{kind}.exe")


def test_magic_sniffing_names_the_real_format() -> None:
    assert archive_kind(RAR5) == "rar5"
    assert archive_kind(RAR4) == "rar4"
    assert archive_kind(b"PK\x03\x04rest") == "zip"
    assert archive_kind(b"7z\xbc\xaf\x27\x1crest") == "7z"
    assert archive_kind(b"<html><body>expired</body>") == ""


def test_tar_is_recognised_by_its_ustar_marker() -> None:
    assert archive_kind(b"\x00" * 257 + b"ustar") == "tar"


def test_find_decoders_reads_the_folder_it_is_given(fake_exes: list[Path]) -> None:
    found = find_decoders(fake_exes)
    assert [d.kind for d in found] == ["unrar", "7z"]


def test_rar_tries_unrar_before_zip_programs(tmp_path: Path) -> None:
    unrar, seven = _decoder(tmp_path, "unrar"), _decoder(tmp_path, "7z")
    assert archives._ordered([seven, unrar], "rar5") == [unrar, seven]
    assert archives._ordered([unrar, seven], "7z") == [seven, unrar]


def test_zip_is_listed_and_extracted_without_any_decoder(tmp_path: Path) -> None:
    path = tmp_path / "pack.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", "hello")
        zf.writestr("nested/b.txt", "world")
    listed = list_archive(path)
    assert "2 entries" in listed and "a.txt" in listed
    out = extract_archive(path, tmp_path / "out")
    assert "2 files" in out
    assert (tmp_path / "out" / "nested" / "b.txt").read_text() == "world"


def test_unknown_bytes_are_not_called_an_archive(tmp_path: Path) -> None:
    path = tmp_path / "fake.rar"
    path.write_bytes(b"<html>your download expired</html>")
    out = list_archive(path)
    assert "not an archive at all" in out
    assert "corrupt" not in out.lower()


def test_no_decoder_installed_says_so_and_never_says_corrupt(tmp_path: Path) -> None:
    out = list_archive(_rar(tmp_path), decoders=[])
    assert "no installed decoder could read" in out
    assert "not evidence that the file is broken" in out
    assert "corrupt" not in out.lower()
    assert "WinRAR" in out  # names the fix instead of blaming the file


def test_a_decoder_that_fails_is_not_a_verdict_on_the_file(tmp_path: Path) -> None:
    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        return 2, "Cannot open the file as archive"

    out = list_archive(_rar(tmp_path), decoders=[_decoder(tmp_path)], runner=runner)
    assert "no installed decoder could read" in out
    assert "Cannot open the file as archive" not in out  # the tool's words are not the answer
    assert "corrupt" not in out.lower()


def test_first_decoder_that_works_wins_and_the_listing_keeps_spaces(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        seen.append(argv)
        return 0, "2026-12-03 15:46 Technical listing\nPath = pack.rar\n----------\nPath = x & y.txt\n"

    out = list_archive(_rar(tmp_path), decoders=[_decoder(tmp_path, "7z")], runner=runner)
    assert "1 entry" in out and "x & y.txt" in out
    assert seen[0][1] == "l" and "-slt" in seen[0]


def test_unrar_extract_command_and_the_evidence_it_reports(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    dest = tmp_path / "out"

    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        calls.append(argv)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "a.txt").write_text("payload")
        return 0, "All OK"

    out = extract_archive(_rar(tmp_path), dest, "bms07", decoders=[_decoder(tmp_path)], runner=runner)
    assert calls[0][1] == "x"
    assert "-o+" in calls[0] and "-pbms07" in calls[0]
    assert calls[0][-1].endswith(os.sep)  # the destination is a folder, so the trailing separator matters
    assert "1 file" in out and "payload" not in out


def test_a_wrong_password_is_named_as_a_password_problem(tmp_path: Path) -> None:
    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        return 2, "ERROR: Wrong password for C:\\Downloads\\pack.rar"

    out = extract_archive(_rar(tmp_path), tmp_path / "out", "nope", decoders=[_decoder(tmp_path)], runner=runner)
    assert "password was rejected" in out
    assert "corrupt" not in out.lower()


def test_plan_extract_picks_the_decoder_the_format_needs(tmp_path: Path) -> None:
    unrar, seven = _decoder(tmp_path, "unrar"), _decoder(tmp_path, "7z")
    plan = plan_extract(_rar(tmp_path), tmp_path / "out", "", decoders=[seven, unrar])
    assert isinstance(plan, tuple) and plan[0].kind == "unrar"
    sevenzip = tmp_path / "pack.7z"
    sevenzip.write_bytes(b"7z\xbc\xaf\x27\x1crest")
    plan = plan_extract(sevenzip, tmp_path / "out", "", decoders=[unrar, seven])
    assert isinstance(plan, tuple) and plan[0].kind == "7z"


def test_extract_refuses_when_the_drive_has_less_free_space_than_the_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archives, "free_space", lambda dest: 10)
    out = extract_archive(_rar(tmp_path), tmp_path / "out", decoders=[_decoder(tmp_path)])
    assert "Free space first" in out


def test_decoder_report_is_honest_when_nothing_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archives, "find_decoders", lambda dirs=None: [])
    assert "no archive decoder is installed" in decoder_report()


def test_human_size() -> None:
    assert human_size(0) == "0 B"
    assert human_size(1536) == "1.50 KB"


def test_a_wrong_password_while_listing_is_named_as_a_password_problem(tmp_path: Path) -> None:
    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        return 2, "ERROR: Wrong password for C:\\Downloads\\pack.rar"

    out = list_archive(_rar(tmp_path), "nope", decoders=[_decoder(tmp_path)], runner=runner)
    assert "password was rejected" in out
    assert "no installed decoder could read" not in out  # it opened, the password was wrong
    assert "corrupt" not in out.lower()


def test_rar_without_a_rar_reader_says_which_reader_to_install(tmp_path: Path) -> None:
    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        return 2, "Cannot open the file as archive"

    out = list_archive(_rar(tmp_path), decoders=[_decoder(tmp_path, "7z")], runner=runner)
    assert "no RAR-capable reader is installed" in out and "not evidence that the file is broken" in out
    assert "WinRAR" in out


def test_with_unrar_installed_the_advice_is_not_install_unrar(tmp_path: Path) -> None:
    def runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        return 2, "ERROR: Unknown archive version"

    out = list_archive(_rar(tmp_path), decoders=[_decoder(tmp_path, "unrar")], runner=runner)
    assert "the readers above were tried" in out
    assert "Install WinRAR" not in out  # telling a machine with UnRAR to install one is noise

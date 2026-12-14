"""List and extract archives through the reference tool for the format.

The rule this module exists for: a verdict about a binary format comes from the tool that owns the
format. Reading the magic bytes says what the file is, an installed decoder says whether it can be
read, and when none can, the answer is "no installed decoder can read this", never "the file is
corrupt". A decoder older than the format is the common case, not a damaged download.

Stdlib only, so it works in tests and in the frozen build with no extra dependency.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

LIST_TIMEOUT_S: float = 120.0
EXTRACT_TIMEOUT_S: float = 900.0
MAX_OUTPUT_CHARS: int = 4000

# first bytes -> what the file really is, whatever its name says
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"Rar!\x1a\x07\x01\x00", "rar5"),
    (b"Rar!\x1a\x07\x00", "rar4"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"\x1f\x8b", "gz"),
    (b"BZh", "bz2"),
    (b"\xfd7zXZ\x00", "xz"),
)
_KIND_LABEL: dict[str, str] = {
    "rar5": "a RAR5 archive", "rar4": "a RAR4 archive", "zip": "a ZIP archive",
    "7z": "a 7-Zip archive", "gz": "gzip data", "bz2": "bzip2 data", "xz": "xz data",
}

UNRAR_NAMES: tuple[str, ...] = ("unrar.exe", "UnRAR.exe", "unrar")
SEVENZ_NAMES: tuple[str, ...] = ("7z.exe", "7za.exe", "7zz.exe", "NanaZipC.exe")
_SEARCH_TEMPLATES: tuple[tuple[str, ...], ...] = (
    (r"{ProgramFiles}\WinRAR", r"{ProgramFiles(x86)}\WinRAR"),
    (r"{ProgramFiles}\7-Zip", r"{ProgramFiles(x86)}\7-Zip"),
    (r"{ProgramFiles}\NanaZip", r"{ProgramFiles}\NanaZip\NanaZip"),
)

NO_DECODER_NOTE: str = (
    "This is not evidence that the file is broken: the usual cause is a decoder older than the "
    "format (7-Zip builds cannot read the newest RAR), not a damaged download or custom protection. "
    "Install WinRAR or a current UnRAR, then list it again. If it came with .part1 or .part01 "
    "brothers, point me at that first volume."
)
TRIED_NOTE: str = (
    "This is not evidence that the file is broken: the readers above were tried and none knows this variant, "
    "which usually means the archive is newer than they are, or it needs the right password. If it came with "
    ".part1 or .part01 brothers, point me at that first volume."
)
NO_RAR_READER_NOTE: str = (
    "This is not evidence that the file is broken: no RAR-capable reader is installed (WinRAR or UnRAR), and "
    "7-Zip's own RAR support stops at older formats. Install WinRAR or a current UnRAR and try again. If it "
    "came with .part1 or .part01 brothers, point me at that first volume."
)
_PASSWORD_WORDS = re.compile(r"wrong password|incorrect password|checksum error|data error|password", re.I)

Runner = Callable[[list[str], Path, float], tuple[int, str]]


@dataclass(frozen=True)
class Decoder:
    """One installed program that can read an archive, in the order it should be tried."""

    name: str
    kind: str  # "unrar" or "7z"
    exe: Path

    @property
    def label(self) -> str:
        version = version_of(self)
        return f"{self.name} {version}".strip()


_VERSIONS: dict[str, str] = {}


def archive_kind(head: bytes) -> str:
    """What the first bytes say the file is: "rar5", "rar4", "zip", "7z" and so on, or "" for unknown."""
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    return ""


def read_magic(path: Path, size: int = 512) -> str:
    """`archive_kind` of a file on disk; "" when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            return archive_kind(fh.read(size))
    except OSError:
        return ""


def _program_files_roots() -> list[Path]:
    roots = [os.environ.get("ProgramFiles", r"C:\Program Files"),
             os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
    return [Path(r) for r in dict.fromkeys(roots) if r]


def _known_dirs() -> list[Path]:
    """The usual Windows install folders for RAR and 7-Zip readers."""
    dirs: list[Path] = []
    for template in _SEARCH_TEMPLATES:
        for root in _program_files_roots():
            for folder in template:
                filled = folder.replace("{ProgramFiles}", str(root)).replace(
                    "{ProgramFiles(x86)}", os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
                dirs.append(Path(filled))
    return dirs


def _search_dirs() -> list[Path]:
    """Folders to look for decoders in: this process's PATH, then the usual Windows install folders."""
    dirs: list[Path] = []
    for part in os.environ.get("PATH", "").split(os.pathsep):
        if part.strip():
            dirs.append(Path(part.strip()))
    dirs.extend(_known_dirs())
    seen: set[str] = set()
    out: list[Path] = []
    for folder in dirs:
        key = str(folder).lower()
        if key not in seen:
            seen.add(key)
            out.append(folder)
    return out


def _find(names: tuple[str, ...], dirs: list[Path] | None = None) -> list[Path]:
    """The first matching program name in each folder, in folder order."""
    found: list[Path] = []
    for folder in _search_dirs() if dirs is None else dirs:
        for name in names:
            candidate = folder / name
            try:
                if candidate.is_file():
                    found.append(candidate)
                    break
            except OSError:
                continue
    return found


def _forced(env_name: str) -> list[Path]:
    raw = os.environ.get(env_name, "")
    return [Path(raw)] if raw and Path(raw).is_file() else []


def find_decoders(dirs: list[Path] | None = None) -> list[Decoder]:
    """Installed decoders, best first: UnRAR and WinRAR before 7-Zip, since 7-Zip's RAR support lags.

    `dirs` overrides the search folders (tests); PAPERDUCK_UNRAR and PAPERDUCK_7Z each force one exe."""
    out: list[Decoder] = []
    seen: set[str] = set()
    for path in [*_forced("PAPERDUCK_UNRAR"), *_find(UNRAR_NAMES, dirs)]:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            out.append(Decoder("UnRAR", "unrar", path))
    for path in [*_forced("PAPERDUCK_7Z"), *_find(SEVENZ_NAMES, dirs)]:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            out.append(Decoder("7-Zip", "7z", path))
    return out


def run_program(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    """Exit code and output of one program run with no shell, so paths and quotes arrive as given."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with tempfile.TemporaryFile() as sink:
        try:
            proc = subprocess.Popen([str(a) for a in argv], cwd=str(cwd), stdin=subprocess.DEVNULL,
                                    stdout=sink, stderr=subprocess.STDOUT, creationflags=flags)
        except OSError as exc:
            return -1, f"could not start ({exc.strerror or 'failed'})"
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            return -1, f"stopped after {timeout:g} s (still working, not a failure)"
        sink.seek(0)
        return code, _text(sink.read())


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15, check=False)
        else:
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _text(raw: bytes) -> str:
    for encoding in ("utf-8", "cp437"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _short(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit // 2] + "\n... cut ...\n" + text[-limit // 2:]


def version_of(decoder: Decoder) -> str:
    """The "7.30" / "24.09" style version a decoder prints for itself, cached; "" when unknown."""
    key = f"{decoder.kind}:{decoder.exe}"
    if key not in _VERSIONS:
        try:
            _code, out = run_program([str(decoder.exe)], Path.cwd(), 10.0)
        except OSError:
            out = ""
        match = re.search(r"(\d+(?:\.\d+)+)", out)
        _VERSIONS[key] = match.group(1) if match else ""
    return _VERSIONS[key]


def decoder_report() -> str:
    """One line per installed decoder, so "what can read this" is answered by what is installed."""
    decoders = find_decoders()
    if not decoders:
        return "no archive decoder is installed (looked for UnRAR, WinRAR and 7-Zip on PATH and in Program Files)"
    return "; ".join(f"{d.label} at {d.exe}" for d in decoders)


def _tried(decoders: list[Decoder]) -> str:
    return ", ".join(d.label for d in decoders)


def _ordered(decoders: list[Decoder], kind: str) -> list[Decoder]:
    """Decoders worth trying, in order: UnRAR first for RAR, 7-Zip first for everything else."""
    unrar = [d for d in decoders if d.kind == "unrar"]
    seven = [d for d in decoders if d.kind == "7z"]
    return (unrar + seven) if kind in ("rar4", "rar5") else (seven + unrar)


def _verdict_note(kind: str, tried: list[Decoder]) -> str:
    """The closing paragraph when nothing could read the file: what to do next, never a corruption verdict."""
    if not tried:
        return NO_DECODER_NOTE
    if kind in ("rar4", "rar5") and not any(d.kind == "unrar" for d in tried):
        return NO_RAR_READER_NOTE
    return TRIED_NOTE


def rejected_password(out: str, password: str) -> bool:
    """Whether a decoder's output says the password was wrong (as opposed to the format being unreadable)."""
    return bool(password) and bool(_PASSWORD_WORDS.search(out or ""))


def unreadable(path: Path, kind: str, tried: list[Decoder], password: bool) -> str:
    """The honest answer when nothing installed could read the file; never a corruption verdict."""
    lines = [f"error: no installed decoder could read {path.name}",
             f"what it is by its first bytes: {_KIND_LABEL.get(kind, kind or 'unknown')}",
             f"tried: {_tried(tried) or 'nothing, no decoder is installed'}"]
    if password:
        lines.append("a password was passed: unrar and 7-Zip fail the same way on a wrong one, so try the "
                     "password once more before reading anything into this")
    lines.append(_verdict_note(kind, tried))
    return "\n".join(lines)


def wrong_password(path: Path, tried: list[Decoder]) -> str:
    """The answer when the archive opened but every decoder refused the password."""
    return (f"error: {path.name} is readable but the password was rejected by every decoder "
            f"({_tried(tried)}). Ask for the password again rather than doubting the archive.")


def _count_files(dest: Path) -> tuple[int, int]:
    count = size = 0
    for root, _dirs, files in os.walk(dest):
        for name in files:
            count += 1
            try:
                size += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return count, size


def human_size(size: int) -> str:
    """Bytes as "1.25 GB", for the evidence line after an extraction."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


def _files(count: int) -> str:
    return f"{count} file" if count == 1 else f"{count} files"


def free_space(dest: Path) -> int:
    """Free bytes on the drive that holds `dest`, or 0 when it cannot be asked."""
    probe = dest
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return 0


def _zip_names(path: Path) -> list[str] | None:
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()
    except (zipfile.BadZipFile, OSError, NotImplementedError, RuntimeError):
        return None


def _listing(path: Path, kind: str, label: str, names: list[str]) -> str:
    head = "\n".join(f"  {n}" for n in names[:20])
    more = f"\n  ... and {len(names) - 20} more" if len(names) > 20 else ""
    plural = "entry" if len(names) == 1 else "entries"
    return (f"{path.name} is {_KIND_LABEL.get(kind, kind)}, read by {label}: {len(names)} {plural}\n"
            f"{head or '  (empty)'}{more}")


def _sevenz_names(out: str) -> list[str]:
    """Entry names from `7z l -slt`, whose `Path = ` lines keep spaces and empty columns intact.

    The first one names the archive itself, so it is dropped; column parsing of the plain listing is wrong
    because 7-Zip leaves the packed column blank for some entries, which shifts every name left."""
    names = [line[7:].strip() for line in out.splitlines() if line.startswith("Path = ")]
    return names[1:] if len(names) > 1 else []


def list_archive(path: Path, password: str = "", *, runner: Runner | None = None,
                 decoders: list[Decoder] | None = None) -> str:
    """What an archive holds: entry count, the first names, and which decoder read it."""
    if not path.is_file():
        return f"error: no such file: {path}"
    kind = read_magic(path)
    if kind == "zip" and (names := _zip_names(path)) is not None:
        return _listing(path, kind, "Python's zipfile", names)
    if not kind:
        return (f"error: {path.name} does not start with a known archive signature, so it is not an "
                "archive at all (an HTML error page or a download stub looks like this). I cannot say "
                "more about its contents. Nothing was read.")
    available = decoders if decoders is not None else find_decoders()
    tried = _ordered(available, kind)
    if not tried:
        return unreadable(path, kind, [], bool(password))
    run = runner or run_program
    last = ""
    for decoder in tried:
        if decoder.kind == "unrar":
            argv = [str(decoder.exe), "lb", f"-p{password}" if password else "-p-", str(path)]
        else:
            argv = [str(decoder.exe), "l", "-slt", str(path)] + ([f"-p{password}"] if password else [])
        code, out = run(argv, path.parent, LIST_TIMEOUT_S)
        if code == 0:
            names = ([line.strip() for line in out.splitlines() if line.strip()]
                     if decoder.kind == "unrar" else _sevenz_names(out))
            return _listing(path, kind, decoder.label, names)
        last = out
    if rejected_password(last, password):
        return wrong_password(path, tried)
    return unreadable(path, kind, tried, bool(password))


def extract_argv(decoder: Decoder, path: Path, dest: Path, password: str = "") -> list[str]:
    """The command line that extracts `path` into `dest` with `decoder`."""
    if decoder.kind == "unrar":
        return [str(decoder.exe), "x", "-o+", "-y",
                f"-p{password}" if password else "-p-", str(path), str(dest) + os.sep]
    # 7-Zip `-p` (empty password) fails immediately on encrypted entries instead of blocking on stdin
    return [str(decoder.exe), "x", "-y", f"-o{dest}", f"-p{password}", str(path)]


def plan_extract(path: Path, dest: Path, password: str = "", *,
                 decoders: list[Decoder] | None = None) -> tuple[Decoder, list[str]] | str:
    """The decoder and command line that will extract this, or the message to show instead.

    Used for the background path, where the command must be decided before anything runs."""
    if not path.is_file():
        return f"error: no such file: {path}"
    kind = read_magic(path)
    if not kind:
        return (f"error: {path.name} does not start with a known archive signature, so it is not an archive at "
                "all. Nothing was extracted.")
    available = decoders if decoders is not None else find_decoders()
    tried = _ordered(available, kind)
    if not tried:
        return unreadable(path, kind, [], bool(password))
    return tried[0], extract_argv(tried[0], path, dest, password)


def extract_archive(path: Path, dest: Path, password: str = "", *, runner: Runner | None = None,
                    decoders: list[Decoder] | None = None, timeout: float = EXTRACT_TIMEOUT_S) -> str:
    """Extract into `dest`, then count what landed there, so the claim comes with fresh evidence."""
    if not path.is_file():
        return f"error: no such file: {path}"
    kind = read_magic(path)
    try:
        available_here = free_space(dest)
        needed = path.stat().st_size
        if available_here and needed and available_here < needed:
            return (f"error: {dest} has {human_size(available_here)} free but {path.name} alone is "
                    f"{human_size(needed)}, and the extracted files are usually bigger. Free space first.")
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"error: could not make {dest} ({exc.strerror or 'failed'})"
    if kind == "zip" and not password:
        try:
            with zipfile.ZipFile(path) as zf:
                zf.extractall(dest)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError):
            pass  # encrypted or unusual: a decoder may still read it
        else:
            count, size = _count_files(dest)
            return (f"extracted {path.name} with Python's zipfile into {dest}: "
                    f"{_files(count)}, {human_size(size)}")
    if not kind:
        return (f"error: {path.name} does not start with a known archive signature, so it is not an "
                "archive at all. Nothing was extracted.")
    available = decoders if decoders is not None else find_decoders()
    tried = _ordered(available, kind)
    if not tried:
        return unreadable(path, kind, [], bool(password))
    run = runner or run_program
    last = ""
    for decoder in tried:
        argv = extract_argv(decoder, path, dest, password)
        code, out = run(argv, path.parent, timeout)
        if code == 0:
            count, size = _count_files(dest)
            return (f"extracted {path.name} with {decoder.label} into {dest}: "
                    f"{_files(count)}, {human_size(size)}")
        last = out
    if rejected_password(last, password):
        return wrong_password(path, tried)
    return unreadable(path, kind, tried, bool(password)) + (f"\nlast output:\n{_short(last, 800)}" if last else "")

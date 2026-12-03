"""Work out a project's own test command and read its result (the `run_tests` tool).

Detection is deliberately conservative: it names the runner the project already configures and never installs
anything. When nothing is configured the tool says so and points at `run_command` instead of inventing a runner.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_MANIFEST_BYTES = 256 * 1024
_PYTEST_MARKERS = ("pytest.ini", "conftest.py", "tox.ini")
_SUMMARY = re.compile(r"(\d+)\s+(passed|failed|errors?|skipped|ignored)\b", re.I)
_DOTNET = re.compile(r"\b(Failed|Passed|Skipped):\s*(\d+)", re.I)


@dataclass(frozen=True)
class TestPlan:
    """What to run and what to call it: `command` is an argv, joined into one cmd line by the caller."""

    label: str
    command: tuple[str, ...]


def _python_exe(root: Path) -> str:
    for rel in (Path(".venv") / "Scripts" / "python.exe", Path("venv") / "Scripts" / "python.exe"):
        candidate = root / rel
        if candidate.is_file():
            return str(candidate)
    return "python"


def _has_pytest(root: Path) -> bool:
    for name in _PYTEST_MARKERS:
        if (root / name).is_file():
            return True
    for name in ("pyproject.toml", "setup.cfg"):
        path = root / name
        try:
            if path.is_file() and "pytest" in path.read_text("utf-8", "replace")[:MAX_MANIFEST_BYTES]:
                return True
        except OSError:
            pass
    if (root / "tests").is_dir():
        return True
    try:
        return any(p.name.startswith("test_") and p.suffix == ".py" for p in _top(root) if p.is_file())
    except OSError:
        return False


def _configured_quiet(root: Path) -> bool:
    """True when the project's own pytest config already passes -q (a second one would hide the summary line)."""
    for name in (*_PYTEST_MARKERS, "pyproject.toml", "setup.cfg"):
        path = root / name
        try:
            if path.is_file() and re.search(r"addopts\s*=[^\n]*(?<!\w)-q+\b", path.read_text("utf-8", "replace")[:MAX_MANIFEST_BYTES]):
                return True
        except OSError:
            continue
    return False


def _top(root: Path, limit: int = 400) -> list[Path]:
    try:
        return list(root.iterdir())[:limit]
    except OSError:
        return []


def _package_json(root: Path) -> dict[str, Any] | None:
    path = root / "package.json"
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return None
        data = json.loads(path.read_text("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _node_plan(root: Path) -> TestPlan | None:
    data = _package_json(root)
    if data is None:
        return None
    scripts = data.get("scripts")
    test = scripts.get("test") if isinstance(scripts, dict) else None
    if isinstance(test, str) and test.strip() and not test.strip().lower().startswith("echo"):
        return TestPlan("npm test", ("npm", "test"))
    deps = {}
    for key in ("devDependencies", "dependencies"):
        block = data.get(key)
        if isinstance(block, dict):
            deps.update(block)
    if "vitest" in deps:
        return TestPlan("vitest", ("npx", "vitest", "run"))
    if "jest" in deps:
        return TestPlan("jest", ("npx", "jest"))
    return None


def detect(root: Path, target: Any = "") -> TestPlan | None:
    """The project's test command, or None when no known runner is configured under `root`."""
    root = Path(root)
    wanted = target.strip() if isinstance(target, str) else ""
    if _has_pytest(root):
        command = [_python_exe(root), "-m", "pytest"]
        if not _configured_quiet(root):
            command.append("-q")
        if wanted:
            command.append(wanted)
        return TestPlan("pytest", tuple(command))
    node = _node_plan(root)
    if node is not None:
        return node
    if (root / "Cargo.toml").is_file():
        return TestPlan("cargo test", ("cargo", "test", "--quiet"))
    if (root / "go.mod").is_file():
        return TestPlan("go test", ("go", "test", "./..."))
    if any(p.suffix == ".sln" for p in _top(root)) or any(p.suffix == ".csproj" for p in _top(root)):
        return TestPlan("dotnet test", ("dotnet", "test", "--nologo"))
    gradlew = root / "gradlew.bat"
    if gradlew.is_file():
        return TestPlan("gradlew test", (str(gradlew), "test"))
    if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
        return TestPlan("gradle test", ("gradle", "test"))
    if (root / "pom.xml").is_file():
        return TestPlan("maven test", ("mvn", "-q", "test"))
    return None


def summarize(output: str) -> dict[str, Any]:
    """Test counts and failing test names from a runner's output; keys absent when it printed none."""
    text = output or ""
    counts: dict[str, int] = {}
    for number, word in _SUMMARY.findall(text):
        key = "errors" if word.lower().startswith("error") else word.lower()
        counts[key] = max(counts.get(key, 0), int(number))
    for word, number in _DOTNET.findall(text):
        key = word.lower()
        counts[key] = max(counts.get(key, 0), int(number))
    failures = [m.group(1) or m.group(2) for m in re.finditer(
        r"^FAILED\s+(.+?)\s*$|^(.+?)\s+FAILED\s*$", text, re.M)]
    failures = [name.strip() for name in failures if name]
    failures += [m.group(1).strip().rstrip(".") for m in re.finditer(r"^\s*[✕×]\s+(.+?)(?:\s+\(\d+\s*ms\))?$", text, re.M)]
    unique = list(dict.fromkeys(failures))[:8]
    return {"counts": counts, "failures": unique}


def sentence(result: dict[str, Any]) -> str:
    """One line the model and the user can read: '12 passed, 1 failed', plus the failing names."""
    counts = result.get("counts") or {}
    failures = result.get("failures") or []
    if not counts and not failures:
        return ""
    order = (("passed", "passed"), ("failed", "failed"), ("errors", "errors"), ("skipped", "skipped"))
    parts = [f"{counts[key]} {label}" for key, label in order if counts.get(key)]
    line = ("Tests: " + ", ".join(parts)) if parts else "Tests: no pass/fail summary"
    if failures:
        line += "\nFailing: " + ", ".join(failures)
    return line

"""Bench scoring: per-area rates, the gate that fails a regression, and the diff against an earlier report."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import bench  # noqa: E402


def _rows() -> list[dict]:
    return [
        {"task": "a", "area": "coding", "ok": True, "cost": 0.02, "seconds": 30},
        {"task": "b", "area": "coding", "ok": False, "cost": 0.03, "seconds": 50},
        {"task": "c", "area": "office", "ok": True, "cost": 0.10, "seconds": 12},
    ]


def test_score_groups_by_area_and_flags_the_gate() -> None:
    report = bench.score(_rows(), gate=0.8)
    assert report["areas"]["coding"]["rate"] == 0.5 and report["areas"]["coding"]["passed"] == 1
    assert report["areas"]["office"]["rate"] == 1.0
    assert report["below_gate"] == ["coding"]
    assert report["passed"] == 2 and report["total"] == 3
    assert report["cost"] == 0.15 and report["areas"]["coding"]["seconds"] == 50.0


def test_score_without_a_gate_never_fails() -> None:
    report = bench.score(_rows())
    assert report["below_gate"] == [] and report["gate"] is None


def test_diff_reports_flipped_tasks_and_area_deltas() -> None:
    old = {"areas": {"coding": {"rate": 1.0}, "office": {"rate": 0.5}},
           "tasks": [{"task": "a", "ok": True}, {"task": "b", "ok": True}, {"task": "c", "ok": False}]}
    new = {"areas": {"coding": {"rate": 0.5}, "office": {"rate": 1.0}},
           "tasks": [{"task": "a", "ok": True}, {"task": "b", "ok": False}, {"task": "c", "ok": True}]}
    change = bench.diff(old, new)
    assert change["flipped"] == [{"task": "b", "was": True, "now": False},
                                 {"task": "c", "was": False, "now": True}]
    assert change["areas"]["coding"]["delta"] == -0.5 and change["areas"]["office"]["delta"] == 0.5
    rendered = bench.format_diff(change)
    assert "BROKE  b" in rendered and "fixed  c" in rendered


def test_validate_tasks_catches_duplicates_and_empty_fields() -> None:
    def ok(_root):
        return None

    good = SimpleNamespace(name="a", area="coding", prompt="do a thing", setup=ok, check=ok)
    assert bench.validate_tasks([good]) == []

    dup = SimpleNamespace(name="a", area="coding", prompt="again", setup=ok, check=ok)
    bad = SimpleNamespace(name="d", area="", prompt="", setup=ok, check=ok)
    problems = bench.validate_tasks([good, dup, bad])
    assert any("duplicate" in p for p in problems)
    assert any("empty area" in p for p in problems) and any("empty prompt" in p for p in problems)


def test_table_lists_every_area_and_the_total() -> None:
    table = bench.format_table(bench.score(_rows()))
    assert "coding" in table and "office" in table and "ALL" in table


def test_dry_run_and_list_areas_call_no_model(capsys) -> None:
    assert bench.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "tasks valid" in out
    assert bench.main(["--list-areas"]) == 0
    assert "coding" in capsys.readouterr().out

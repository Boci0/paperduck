"""Per-domain scoring for the agent task suite: which areas are actually good, and what a change broke.

    python scripts/bench.py --list-areas
    python scripts/bench.py --dry-run                     no model, checks the task definitions
    python scripts/bench.py --area coding data --workers 2 --max-cost 0.30
    python scripts/bench.py --gate 0.8 --json bench.json
    python scripts/bench.py --compare bench.json          after a prompt or tool change

Runs the same real tasks as `agent_tasks.py` (same sandbox, same reviewer, same checks) and reports a pass rate
per area. `--gate` fails the run when any area falls below a rate, which is the point: a prompt edit that helps
coding and quietly breaks Office should not ship. `--compare` prints the per-area delta and every task that
flipped. No model is called by --list-areas, --dry-run or --compare.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import agent_tasks as at  # noqa: E402  (sets its own sys.path and imports the harness)

BENCH_VERSION = 1


def validate_tasks(tasks: list[at.Task]) -> list[str]:
    """Problems that make a bench meaningless: no duplicates, every task named, belonging somewhere, checkable."""
    problems: list[str] = []
    seen: Counter[str] = Counter(t.name for t in tasks)
    for name, count in seen.items():
        if count > 1:
            problems.append(f"duplicate task name {name!r}")
        if not name.strip():
            problems.append("a task has an empty name")
    for task in tasks:
        if not task.area.strip():
            problems.append(f"{task.name}: empty area")
        if not task.prompt.strip():
            problems.append(f"{task.name}: empty prompt")
        if not callable(task.setup) or not callable(task.check):
            problems.append(f"{task.name}: setup and check must be callable")
    return problems


def task_rows(outcomes: list[at.Outcome]) -> list[dict[str, Any]]:
    return [{"task": o.task, "area": o.area, "ok": not o.why, "why": o.why,
             "seconds": round(o.seconds, 1), "cost": round(o.cost, 4), "tokens": o.tokens} for o in outcomes]


def score(rows: list[dict[str, Any]], gate: float | None = None) -> dict[str, Any]:
    """Per-area pass rate, cost and slowest task, plus which areas fall under a gate."""
    areas: dict[str, dict[str, Any]] = {}
    for row in rows:
        area = areas.setdefault(row["area"], {"area": row["area"], "passed": 0, "total": 0, "cost": 0.0, "seconds": 0.0})
        area["total"] += 1
        area["cost"] = round(area["cost"] + float(row.get("cost") or 0.0), 4)
        area["seconds"] = round(max(area["seconds"], float(row.get("seconds") or 0.0)), 1)
        if row["ok"]:
            area["passed"] += 1
    for area in areas.values():
        area["rate"] = round(area["passed"] / area["total"], 3) if area["total"] else 0.0
    passed, total = sum(1 for r in rows if r["ok"]), len(rows)
    return {
        "version": BENCH_VERSION,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "passed": passed,
        "total": total,
        "rate": round(passed / total, 3) if total else 0.0,
        "cost": round(sum(float(r.get("cost") or 0.0) for r in rows), 4),
        "gate": gate,
        "below_gate": sorted(a["area"] for a in areas.values() if gate is not None and a["rate"] < gate),
        "areas": dict(sorted(areas.items())),
        "tasks": rows,
    }


def diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What changed against an earlier report: per-area rate delta, and every task that flipped either way."""
    before = {r["task"]: r for r in old.get("tasks", [])}
    after = {r["task"]: r for r in new.get("tasks", [])}
    flipped = [{"task": name, "was": bool(before[name]["ok"]), "now": bool(after[name]["ok"])}
               for name in sorted(after) if name in before and bool(before[name]["ok"]) != bool(after[name]["ok"])]
    areas: dict[str, dict[str, float]] = {}
    for name, area in new.get("areas", {}).items():
        was = float((old.get("areas", {}).get(name) or {}).get("rate", 0.0))
        areas[name] = {"was": was, "now": area["rate"], "delta": round(area["rate"] - was, 3)}
    return {"areas": areas, "flipped": flipped}


def format_table(report: dict[str, Any]) -> str:
    lines = [f"{'area':12}{'pass':>9}{'rate':>7}{'cost':>9}{'slowest':>9}"]
    for name, area in report["areas"].items():
        lines.append(f"{name:12}{area['passed']:>4}/{area['total']:<4}{area['rate'] * 100:6.0f}%"
                     f"{area['cost']:9.3f}{area['seconds']:8.0f}s")
    lines.append(f"{'ALL':12}{report['passed']:>4}/{report['total']:<4}{report['rate'] * 100:6.0f}%"
                 f"{report['cost']:9.3f}")
    return "\n".join(lines)


def format_diff(change: dict[str, Any]) -> str:
    lines = [f"{'area':12}{'was':>7}{'now':>7}{'delta':>8}"]
    for name, area in change["areas"].items():
        lines.append(f"{name:12}{area['was'] * 100:6.0f}%{area['now'] * 100:6.0f}%{area['delta'] * 100:+7.0f}%")
    if change["flipped"]:
        lines.append("")
        for row in change["flipped"]:
            lines.append(f"{'fixed' if row['now'] else 'BROKE':6} {row['task']}")
    else:
        lines.append("")
        lines.append("no task flipped")
    return "\n".join(lines)


def _run(args: argparse.Namespace) -> int:
    state = json.loads((Path.home() / ".paperduck" / "state.json").read_text("utf-8")).get("tools", {}).get("ai", {})
    base_url, model, thinking = state.get("base_url"), state.get("model"), state.get("thinking", "off")
    key = at.load_key(base_url or "")
    if not (base_url and model and key):
        print("Set up the AI chat (provider, model, key) in the pet first.")
        return 2
    tasks = [t for t in at.TASKS
             if (not args.only or t.name in args.only) and (not args.area or t.area in args.area)]
    if not tasks:
        print("No task matched.")
        return 2
    sandbox = Path(tempfile.mkdtemp(prefix="paperduck_bench_"))
    os.environ["LOCALAPPDATA"] = str(sandbox)  # memory, rules and skills for this run only
    at.memory_path().parent.mkdir(parents=True, exist_ok=True)
    at.memory_path().write_text(at.MEMORY_HEADER + "".join(f"- {n}\n" for n in at.SEED_MEMORY), encoding="utf-8")
    print(f"{len(tasks)} tasks on {model} (thinking {thinking}), {args.workers} at a time; sandbox {sandbox}\n", flush=True)
    spent, outcomes = [0.0], []
    lock = threading.Lock()

    def one(task: at.Task) -> None:
        with lock:
            if spent[0] >= args.max_cost:
                return
        out = at.run_task(task, base_url, key, model, thinking, sandbox)
        with lock:
            spent[0] += out.cost
            outcomes.append(out)
            print(f"{'PASS' if not out.why else 'FAIL'} {out.task:18} {out.seconds:5.0f}s  ${out.cost:.4f}  "
                  f"{len(out.tools):2} tools  {out.why[:100]}", flush=True)

    with ThreadPoolExecutor(max(1, args.workers)) as pool:
        list(pool.map(one, tasks))
    report = score(task_rows(outcomes), args.gate)
    report["model"], report["thinking"] = model, thinking
    print("\n" + format_table(report))
    if args.gate is not None and report["below_gate"]:
        print(f"\nbelow the {args.gate:.0%} gate: {', '.join(report['below_gate'])}")
    out_path = Path(args.json)
    out_path.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(f"\nreport: {out_path}")
    return 0 if not report["below_gate"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="*", help="task names")
    parser.add_argument("--area", nargs="*", help="only these areas (coding, office, web, ...)")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--max-cost", type=float, default=1.0, help="USD; no new task starts past it")
    parser.add_argument("--gate", type=float, default=None, help="fail when an area falls below this pass rate (0-1)")
    parser.add_argument("--json", default="bench.json", help="where the report is written")
    parser.add_argument("--compare", default=None, help="an earlier report to diff this one against")
    parser.add_argument("--list-areas", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="validate the task definitions; calls no model")
    args = parser.parse_args(argv)

    if args.list_areas:
        counts = Counter(t.area for t in at.TASKS)
        for area, count in sorted(counts.items()):
            print(f"{area:12}{count:3}  {', '.join(t.name for t in at.TASKS if t.area == area)}")
        print(f"{'ALL':12}{len(at.TASKS):3}")
        return 0
    if args.dry_run:
        problems = validate_tasks(at.TASKS)
        print("\n".join(problems) if problems else f"{len(at.TASKS)} tasks valid across {len({t.area for t in at.TASKS})} areas")
        return 1 if problems else 0
    if args.compare:
        new_path = Path(args.compare)
        if not new_path.exists():
            print(f"no report at {new_path}")
            return 2
        print(format_diff(diff(json.loads(new_path.read_text("utf-8")),
                               json.loads(Path(args.json).read_text("utf-8")))))
        return 0
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())

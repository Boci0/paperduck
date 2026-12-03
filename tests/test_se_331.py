"""Tests for the 3.3.1 software engineering round: deadlines, Dev Growth, run_tests and the new skills."""

from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from src.tools import deadlines as dl
from src.tools.growth import (ACHIEVEMENTS, DevGrowthPlugin, FOCUS_DAILY_CAP, level_for, progress, title_for,
                              xp_needed)
from src.tools.test_runner import TestPlan as RunnerPlan
from src.tools.test_runner import detect, sentence, summarize


def _stamp(text: str) -> float:
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


class TestDeadlineStore:
    def test_parse_due_accepts_date_time_clock_and_epoch(self) -> None:
        now = _stamp("2026-12-03 21:41")
        assert dl.parse_due("2026-12-10 14:00", now=now) == _stamp("2026-12-10 14:00")
        assert dl.parse_due("2026-12-10", now=now) == _stamp("2026-12-10 23:59")
        assert dl.parse_due("22:30", now=now) == _stamp("2026-12-03 22:30")
        assert dl.parse_due("09:00", now=now) == _stamp("2026-12-04 09:00")
        assert dl.parse_due(1_800_000_000) == 1_800_000_000
        assert dl.parse_due(1_800_000_000_000) == 1_800_000_000

    @pytest.mark.parametrize("bad", ["", "tomorrow", "2026-13-40", None, True])
    def test_parse_due_rejects_nonsense(self, bad: object) -> None:
        with pytest.raises(ValueError):
            dl.parse_due(bad)

    def test_human_left_and_due(self) -> None:
        assert dl.human_left(-7200) == "late 2h"
        assert dl.human_left(30) == "now"
        assert dl.human_left(45 * 60) == "45m"
        assert dl.human_left(3 * 3600 + 10 * 60) == "3h 10m"
        assert dl.human_left(6 * 86400 + 4 * 3600) == "6d 4h"
        assert dl.human_due(_stamp("2026-12-10 14:00")) == "10 Dec 14:00"

    def test_round_trip_keeps_unicode_and_order(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        later = dl.add("Write report", "2027-01-05 09:00", "Study", path)
        sooner = dl.add("Renew domain", "2026-12-20 12:00", "Ops", path)
        items = dl.load(path)
        assert [d.id for d in items] == [sooner.id, later.id]
        assert items[0].title == "Renew domain"
        item = dl.add("提交论文", "2027-02-01", "", path)
        assert dl.load(path)[-1].title == "提交论文"
        assert item.id

    def test_corrupt_or_missing_file_is_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        assert dl.load(path) == []
        path.write_text("{not json", encoding="utf-8")
        assert dl.load(path) == []
        path.write_text("[]", encoding="utf-8")
        assert dl.load(path) == []
        path.write_text("\ufeff" + json.dumps({"items": [{"title": "x", "due": "bad"}]}), encoding="utf-8")
        assert dl.load(path) == []

    def test_complete_and_remove(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        item = dl.add("Ship it", "2026-12-31", "Work", path)
        assert dl.complete("missing", path) is None
        assert dl.complete(item.id, path) is not None
        assert dl.pending(dl.load(path)) == []
        assert dl.complete(item.id, path, done=False) is not None
        assert len(dl.pending(dl.load(path))) == 1
        assert dl.remove(item.id, path) is not None
        assert dl.load(path) == []

    def test_list_text_names_ids_and_time_left(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = _stamp("2026-12-03 21:41")
        item = dl.add("Lab 3", "2026-12-04 09:00", "CS", path, now=now)
        text = dl.list_text(dl.load(path), now)
        assert item.id in text and "Lab 3" in text and "CS" in text
        assert "tomorrow 09:00" in text
        assert "No deadlines saved" in dl.list_text([], now)


class TestDeadlinesPlugin:
    def test_hud_shows_next_and_overdue(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = time.time()
        dl.add("Late thing", now - 3600, path=path, now=now)
        dl.add("Soon thing", now + 3600, path=path, now=now)
        plugin = dl.DeadlinesPlugin(path)
        hud = plugin.get_hud_data()
        assert hud.badge_left == "DEADLINES" and hud.badge_right == "LATE"
        assert "Late thing" in hud.detail
        assert hud.bars[0].display_text == "late"
        assert hud.bars[1].display_text.strip() == "2"

    def test_reminders_fire_once_per_threshold(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = time.time()
        dl.add("Tomorrow report", now + 20 * 3600, path=path, now=now)
        plugin = dl.DeadlinesPlugin(path)
        plugin._last_check = 0.0
        assert plugin.tick() is True
        first = plugin.pop_notification()
        assert first is not None and first[0].startswith(("DUE TODAY", "DUE TOMORROW"))
        plugin._last_check = 0.0
        assert plugin.tick() is False
        assert plugin.pop_notification() is None

    def test_due_soon_is_more_urgent_than_a_day_ahead(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = time.time()
        dl.add("Soon", now + 3600, path=path, now=now)
        plugin = dl.DeadlinesPlugin(path)
        plugin._last_check = 0.0
        plugin.tick()
        note = plugin.pop_notification()
        assert note is not None and note[0].startswith("DUE SOON")

    def test_overdue_reminder(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = time.time()
        dl.add("Missed", now - 600, path=path, now=now)
        plugin = dl.DeadlinesPlugin(path)
        plugin._last_check = 0.0
        plugin.tick()
        note = plugin.pop_notification()
        assert note is not None and note[0].startswith("OVERDUE") and note[1] == "#EF7D57"

    def test_reload_sees_a_change_from_the_chat_tool(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        plugin = dl.DeadlinesPlugin(path)
        assert plugin.reload() is False
        dl.add("New thing", "2027-01-01", path=path)
        assert plugin.reload() is True
        assert plugin.items and plugin.items[0].title == "New thing"

    def test_menu_and_mark_next_done(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = time.time()
        item = dl.add("Thing", now + 3600, path=path, now=now)
        plugin = dl.DeadlinesPlugin(path)
        labels = [m.label for m in plugin.get_menu_items()]
        assert "Add Deadline..." in labels and "Manage Deadlines..." in labels
        handled, toast, _color = plugin.execute_action("deadlines:next")
        assert handled and toast == "DONE"
        assert dl.load(path)[0].done is True
        assert plugin.items[0].done is True
        assert item.id

    def test_notified_bookkeeping_survives_a_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "deadlines.json"
        now = time.time()
        item = dl.add("Tomorrow", now + 20 * 3600, path=path, now=now)
        plugin = dl.DeadlinesPlugin(path)
        plugin._last_check = 0.0
        plugin.tick()
        plugin.pop_notification()
        saved = plugin.to_dict()
        again = dl.DeadlinesPlugin(path)
        again.load_dict(saved)
        again._last_check = 0.0
        assert again.tick() is False
        assert again.pop_notification() is None
        assert item.id in saved["notified"]


class TestGrowthMath:
    def test_level_curve(self) -> None:
        assert xp_needed(1) == 100 and xp_needed(2) == 150
        assert [level_for(x) for x in (0, 99, 100, 249, 250, 251)] == [1, 1, 2, 2, 3, 3]
        level, into, need = progress(260)
        assert (level, into, need) == (3, 10, 200)
        assert title_for(1) == "Hatchling"

    def test_award_counts_totals_and_days(self, tmp_path: Path) -> None:
        plugin = DevGrowthPlugin()
        day1 = _stamp("2026-12-01 12:00")
        assert plugin.award("edit", 2, now=day1) is True
        assert plugin.xp == 8 and plugin.totals["edits"] == 2 and plugin.day_xp == 8
        assert plugin.streak == 1
        assert plugin.award("focus_minute", now=day1 + 86400) is True
        assert plugin.streak == 2
        assert plugin.award("commit", now=day1 + 3 * 86400) is True
        assert plugin.streak == 1 and plugin.totals["commits"] == 1

    def test_unknown_kind_changes_nothing(self) -> None:
        plugin = DevGrowthPlugin()
        assert plugin.award("nonsense") is False
        assert plugin.xp == 0

    def test_level_up_notice_and_achievement(self) -> None:
        plugin = DevGrowthPlugin()
        for _ in range(4):  # 4 commits = 100 XP, level 2, plus First commit
            plugin.award("commit")
        assert plugin.level == 2
        notes = []
        while (note := plugin.pop_notification()) is not None:
            notes.append(note[0])
        assert any(note.startswith("LEVEL 2") for note in notes)
        assert any("FIRST COMMIT" in note for note in notes)
        assert "first_commit" in plugin.achievements

    def test_achievements_unlock_once(self) -> None:
        plugin = DevGrowthPlugin()
        plugin.award("test_pass", 100)
        assert plugin.achievements.count("ten_tests") == 1
        assert "hundred_tests" in plugin.achievements
        assert len(plugin.achievements) == len(set(plugin.achievements))
        assert len(plugin.achievements) <= len(ACHIEVEMENTS)

    def test_focus_tick_needs_an_editor_and_a_present_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        plugin = DevGrowthPlugin()
        plugin._last_focus_check = 0.0
        monkeypatch.setattr("src.tools.growth.foreground_app", lambda: "chrome.exe")
        monkeypatch.setattr("src.tools.growth.foreground_title", lambda: "Inbox - Gmail")
        monkeypatch.setattr("src.tools.growth.idle_seconds", lambda: 5.0)
        plugin.tick()  # a new day may repaint once; it must not earn XP for a browser tab
        assert plugin.xp == 0 and plugin.totals["focus_minutes"] == 0 and plugin.streak == 0
        monkeypatch.setattr("src.tools.growth.foreground_app", lambda: "code.exe")
        plugin._last_focus_check = 0.0
        assert plugin.tick() is True
        assert plugin.totals["focus_minutes"] == 1 and plugin.xp == 2
        monkeypatch.setattr("src.tools.growth.idle_seconds", lambda: 600.0)
        plugin._last_focus_check = 0.0
        assert plugin.tick() is False

    def test_web_ide_counts_but_only_with_a_code_title(self, monkeypatch: pytest.MonkeyPatch) -> None:
        plugin = DevGrowthPlugin()
        monkeypatch.setattr("src.tools.growth.foreground_app", lambda: "chrome.exe")
        monkeypatch.setattr("src.tools.growth.idle_seconds", lambda: 1.0)
        monkeypatch.setattr("src.tools.growth.foreground_title",
                            lambda: "solution.py - my-repo - Visual Studio Code")
        plugin._last_focus_check = 0.0
        assert plugin.tick() is True

    def test_focus_cap_and_tracking_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        plugin = DevGrowthPlugin()
        plugin.day = date.today().isoformat()
        monkeypatch.setattr("src.tools.growth.foreground_app", lambda: "code.exe")
        monkeypatch.setattr("src.tools.growth.idle_seconds", lambda: 1.0)
        plugin._focus_minutes_today = FOCUS_DAILY_CAP
        plugin._last_focus_check = 0.0
        plugin.tick()
        assert plugin.xp == 0 and plugin.totals["focus_minutes"] == 0
        plugin.focus_tracking = False
        plugin._last_focus_check = 0.0
        assert plugin.tick() is False
        plugin.focus_tracking = True
        handled, toast, _color = plugin.execute_action("growth:focus")
        assert handled and toast == "TRACKING OFF"

    def test_state_round_trip_and_stale_streak(self) -> None:
        plugin = DevGrowthPlugin()
        plugin.award("commit")
        saved = json.loads(json.dumps(plugin.to_dict()))
        again = DevGrowthPlugin()
        again.load_dict(saved)
        assert again.xp == plugin.xp and again.totals == plugin.totals
        assert again.achievements == plugin.achievements

        stale = DevGrowthPlugin()
        stale.load_dict({"xp": 50, "streak": 9, "day": "2000-01-01", "day_xp": 50})
        assert stale.streak == 0 and stale.day_xp == 0

    def test_hud_and_menu(self) -> None:
        plugin = DevGrowthPlugin()
        assert plugin.get_hud_data().badge_left == "DEV"
        assert plugin.get_hud_data().badge_right == "LVL 1"
        plugin.award("commit")
        hud = plugin.get_hud_data()
        assert hud.badge_right == "LVL 1" and "XP today" in hud.detail
        assert [m.callback_id for m in plugin.get_menu_items()] == ["growth:profile", "growth:focus"]


class TestTestRunner:
    def test_detects_pytest_and_prefers_the_project_venv(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_a.py").write_text("def test_a(): pass", encoding="utf-8")
        plan = detect(tmp_path)
        assert plan is not None and plan.label == "pytest"
        assert plan.command[:3] == ("python", "-m", "pytest")
        assert detect(tmp_path, "tests/test_a.py").command[-1] == "tests/test_a.py"
        venv = tmp_path / ".venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        assert detect(tmp_path).command[0] == str(venv / "python.exe")

    def test_a_project_that_already_quiets_pytest_gets_no_second_q(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_a.py").write_text("def test_a(): pass", encoding="utf-8")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\naddopts = "-q"\n', encoding="utf-8")
        plan = detect(tmp_path)
        assert plan is not None and "-q" not in plan.command  # a second -q would hide the summary

    def test_detects_npm_test_and_ignores_the_placeholder(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest --watch"}}), encoding="utf-8")
        plan = detect(tmp_path)
        assert plan is not None and plan.label == "npm test"
        (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "echo \"Error: no test specified\" && exit 1"},
                                                          "devDependencies": {"vitest": "1"}}), encoding="utf-8")
        plan = detect(tmp_path)
        assert plan is not None and plan.label == "vitest"

    def test_detects_other_runners(self, tmp_path: Path) -> None:
        cases = {"Cargo.toml": "cargo test", "go.mod": "go test", "pom.xml": "maven test"}
        for marker, label in cases.items():
            (tmp_path / marker).write_text("x", encoding="utf-8")
            plan = detect(tmp_path)
            assert plan is not None and plan.label == label, marker
            (tmp_path / marker).unlink()
        (tmp_path / "app.csproj").write_text("<Project/>", encoding="utf-8")
        assert detect(tmp_path).label == "dotnet test"  # type: ignore[union-attr]
        (tmp_path / "app.csproj").unlink()
        (tmp_path / "build.gradle").write_text("", encoding="utf-8")
        assert detect(tmp_path).label == "gradle test"  # type: ignore[union-attr]

    def test_no_runner_is_none(self, tmp_path: Path) -> None:
        assert detect(tmp_path) is None

    def test_summarize_pytest(self) -> None:
        out = "tests/test_a.py::test_x FAILED\ntests/test_b.py .....\n1 failed, 12 passed, 2 skipped in 0.4s"
        result = summarize(out)
        assert result["counts"] == {"failed": 1, "passed": 12, "skipped": 2}
        assert any("test_a.py::test_x" in name for name in result["failures"])
        assert sentence(result).startswith("Tests: 12 passed, 1 failed")

    def test_summarize_dotnet_and_cargo(self) -> None:
        dotnet = "Passed!  - Failed:     0, Passed:    12, Skipped:     1, Total:    13"
        assert summarize(dotnet)["counts"] == {"failed": 0, "passed": 12, "skipped": 1}
        cargo = "test result: ok. 3 passed; 0 failed; 0 ignored"
        assert summarize(cargo)["counts"]["passed"] == 3

    def test_sentence_with_no_summary(self) -> None:
        assert sentence({"counts": {}, "failures": []}) == ""
        assert "no pass/fail" in sentence({"counts": {}, "failures": ["x"]})


class TestToolSurface:
    def test_new_tools_are_core_and_not_plan_safe(self) -> None:
        from src.tools.ai_tools import CORE_TOOL_NAMES, PLAN_SAFE, TOOL_SPECS, tool_group_of

        names = {spec["function"]["name"] for spec in TOOL_SPECS}
        assert {"run_tests", "deadlines"} <= names
        assert {"run_tests", "deadlines"} <= CORE_TOOL_NAMES
        assert not {"run_tests", "deadlines"} & PLAN_SAFE
        assert tool_group_of("run_tests") == ""

    def test_new_skills_are_listed_and_load_without_helpers(self, tmp_path: Path) -> None:
        from src.tools.ai_tools import load_skill, skills_prompt
        from src.tools.builtin_skills import helpers_path

        root = tmp_path / "skills"
        prompt = skills_prompt(root)
        for name in ("debugging", "code-review", "dsa-coach"):
            assert f"- {name}:" in prompt
            body = load_skill(root, name)
            assert not body.startswith("error") and "{helpers}" not in body
            assert helpers_path(name) == Path()

    def test_system_prompt_names_the_practice_rules(self) -> None:
        from src.tools.ai_assist import SYSTEM_PROMPT

        assert "run_tests" in SYSTEM_PROMPT and "complexity" in SYSTEM_PROMPT
        assert "debugging" in SYSTEM_PROMPT and "dsa-coach" in SYSTEM_PROMPT


class TestHostTools:
    def _host(self, qapp: object, repo: Path, chat: object, growth: object | None = None):
        from types import SimpleNamespace

        from PyQt6.QtCore import QObject

        from src.ui.ai_tool_host import AiToolHost

        plugins = {"project": SimpleNamespace(repo=repo), "growth": growth}

        class Window(QObject):
            _ai_chat = chat
            _state_machine = SimpleNamespace(registry=SimpleNamespace(get_plugin=lambda name: plugins.get(name)))

        mcp = SimpleNamespace(server_of=lambda _n: None, specs=lambda: [], close=lambda: None)
        return AiToolHost(Window(), mcp=mcp)

    @staticmethod
    def _on_thread(app: object, work: object) -> None:
        import threading

        thread = threading.Thread(target=work)
        thread.start()
        while thread.is_alive():
            app.processEvents()  # type: ignore[attr-defined]

    def test_deadlines_tool_adds_and_completes(self, qapp: object, tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
        asked: list[str] = []

        class Chat:
            def confirm(self, key, text, what, done, **_kw):
                asked.append(text)
                done(True)

        host = self._host(qapp, tmp_path, Chat())
        out: list[str] = []

        def work() -> None:
            out.append(host.run("deadlines", {"action": "add", "title": "Ship the build",
                                              "due": "2027-01-02 10:00", "tag": "Work"}))
            out.append(host.run("deadlines", {"action": "list"}))
            deadline_id = dl.load()[0].id
            out.append(host.run("deadlines", {"action": "done", "id": deadline_id}))

        self._on_thread(qapp, work)
        assert out[0].startswith("added deadline")
        assert "Ship the build" in out[1] and "[Work]" in out[1]
        assert out[2].startswith("marked done")
        assert len(asked) == 2 and "Ship the build" in asked[0]
        assert dl.pending(dl.load()) == []

    def test_run_tests_summarizes_and_marks_verified(self, qapp: object, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
        from src.ui import ai_tool_host

        awards: list[tuple[str, int]] = []

        class Growth:
            def award(self, kind: str, amount: int = 1) -> bool:
                awards.append((kind, amount))
                return True

        chat = type("Chat", (), {"confirm": lambda self, key, text, what, done, **kw: done(True)})()
        host = self._host(qapp, tmp_path, chat, Growth())
        host.edit_gen, host.verified_gen = 2, 0
        monkeypatch.setattr(ai_tool_host, "detect_tests",
                            lambda _root, _target: RunnerPlan("pytest", ("python", "-m", "pytest", "-q")))
        monkeypatch.setattr(ai_tool_host, "run_command",
                            lambda *_a, **_k: "1 failed, 4 passed in 0.2s\nFAILED tests/test_a.py::test_x")
        out: list[str] = []
        self._on_thread(qapp, lambda: out.append(host.run("run_tests", {})))
        assert "Tests: 4 passed, 1 failed" in out[0]
        assert "tests/test_a.py::test_x" in out[0]
        assert awards == [("test_fail", 1)]
        assert host.verified_gen == 0  # a red suite proves nothing

        monkeypatch.setattr(ai_tool_host, "run_command", lambda *_a, **_k: "5 passed in 0.2s")
        self._on_thread(qapp, lambda: out.append(host.run("run_tests", {})))
        assert "Tests: 5 passed" in out[1]
        assert awards[-1] == ("test_pass", 5)
        assert host.verified_gen == host.edit_gen

    def test_run_tests_says_so_when_no_runner_is_configured(self, qapp: object, tmp_path: Path) -> None:
        host = self._host(qapp, tmp_path, type("Chat", (), {})())
        out: list[str] = []
        self._on_thread(qapp, lambda: out.append(host.run("run_tests", {})))
        assert out[0].startswith("error: no test command")


class TestMenuAndAppWiring:
    def test_menu_has_deadlines_and_growth_submenus(self, qapp: object, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
        from src.main import PaperduckApp
        from src.storage.storage_manager import StorageManager

        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        controller = PaperduckApp(app=qapp, storage=StorageManager(tmp_path / "menu_state.json"),
                                  enable_tray=False)
        try:
            menu = controller.window.build_context_menu()
            labels = set(menu.plugin_submenus)
            assert {"Deadlines", "Dev Growth"} <= labels
            actions = [a.text() for a in menu.plugin_submenus["Deadlines"].actions()]
            assert "Add Deadline..." in actions and "Manage Deadlines..." in actions
        finally:
            controller.quit()

    def test_a_commit_seen_by_the_project_feeds_dev_growth(self, qapp: object, tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
        from src.main import PaperduckApp
        from src.storage.storage_manager import StorageManager

        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        controller = PaperduckApp(app=qapp, storage=StorageManager(tmp_path / "state.json"), enable_tray=False)
        try:
            project = controller.state_machine.registry.get_plugin("project")
            growth = controller.state_machine.registry.get_plugin("growth")
            assert callable(project.on_commit)
            project.on_commit(None)
            assert growth.totals["commits"] == 1
            assert growth.xp == 25
        finally:
            controller.quit()

    def test_dialogs_opened_from_the_pet_go_above_it(self, qapp: object, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
        from src.main import PaperduckApp
        from src.storage.storage_manager import StorageManager

        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        controller = PaperduckApp(app=qapp, storage=StorageManager(tmp_path / "d.json"), enable_tray=False)
        try:
            class Fake:
                def __init__(self) -> None:
                    self.flags: list[tuple[object, bool]] = []
                    self.ran = self.deleted = False

                def setWindowFlag(self, flag: object, on: bool) -> None:
                    self.flags.append((flag, on))

                def exec(self) -> None:
                    self.ran = True

                def deleteLater(self) -> None:
                    self.deleted = True

            fake = Fake()
            controller.window._always_on_top = True
            controller.window._exec_dialog(fake)
            assert fake.ran and fake.deleted and fake.flags and fake.flags[0][1] is True
        finally:
            controller.quit()

    def test_menu_layout_knows_the_new_sections(self) -> None:
        from src.ui.menu_layout import MenuLayout

        layout = MenuLayout()
        layout.set_hidden("Deadlines", True)
        layout.set_hidden("Dev Growth", True)
        assert layout.is_hidden("Deadlines") and layout.is_hidden("Dev Growth")
        layout.set_pinned("deadlines:add", True)
        assert layout.label_for("deadlines:add") == "Add Deadline"

    def test_dialogs_build_and_save(self, qapp: object, tmp_path: Path) -> None:
        from PyQt6.QtCore import QDateTime

        from src.ui.deadline_dialog import DeadlinesDialog
        from src.ui.dev_profile import DevProfileDialog

        path = tmp_path / "deadlines.json"
        dialog = DeadlinesDialog(None, path=path)
        dialog.title_edit.setText("Demo day")
        dialog.due_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(time.time()) + 86_400))
        dialog._add()
        assert len(dl.pending(dl.load(path))) == 1
        assert "Added" in dialog.status.text()
        dl.add("Another", "2027-02-02 10:00", "", path)
        dialog.reload()
        dialog.list.setCurrentRow(1)
        chosen = dialog._selected()
        dialog._refresh_times()  # the 30s tick updates countdowns without stealing the selection
        assert dialog._selected() == chosen
        dialog._done()
        assert len(dl.pending(dl.load(path))) == 1  # only the selected one was finished
        assert "Marked done." in dialog.status.text()
        dialog.deleteLater()

        plugin = DevGrowthPlugin()
        plugin.award("commit")
        profile = DevProfileDialog(plugin, None)
        profile.deleteLater()


@pytest.fixture(scope="module")
def qapp() -> object:
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app

"""Open-app context uses disposable fixtures, never the developer's real windows or tabs."""
from types import SimpleNamespace

import pytest

from src.tools import screen_context as ctx
from src.tools.browser_cdp import CdpTab


def window(hwnd, name, exe="editor.exe"):
    return dict(hwnd=hwnd, title=name, exe=exe, state="normal")


def tab(name, key="A"):
    return CdpTab(key, name, "https://example.org/article", "ws://127.0.0.1:9222/demo", 9222)


@pytest.fixture
def desktop(monkeypatch):
    windows = [window(11, "report.py - VS Code"), window(12, "Quarterly budget - Excel")]
    tabs = [tab("Roadmap - Atlas")]
    monkeypatch.setattr(ctx.computer, "front_app", lambda: 11)
    monkeypatch.setattr(ctx.computer, "list_windows", lambda: windows)
    monkeypatch.setattr(ctx.browser_cdp, "list_tabs", lambda **kw: (9222, tabs))
    return windows, tabs


@pytest.mark.parametrize("text", ["Explain this", "Explain this function.", "What does this mean?",
                                   "What is wrong here?", "Kenapa function ni error?", "Apa maksud ni?"])
def test_foreground_first(desktop, text):
    match = ctx.match_request(text)
    assert match.kind == "front" and match.hwnd == 11


def test_rank_and_disclose_only_identifier(desktop):
    groups = []
    host = SimpleNamespace(activate_groups=groups.extend)
    result = ctx.match_request("Review my quarterly budget")
    assert result.hwnd == 12 and result.kind == "window"
    hint = result.guidance(host)
    assert "hwnd=12" in hint and "Excel" not in hint and "computer_control" in groups
    result = ctx.match_request("Summarize the Atlas tab")
    assert result.tab.id == "A"
    hint = result.guidance(host)
    assert "tab_id=A" in hint and "9222" in hint and "example.org" not in hint and "Roadmap" not in hint


def test_ambiguity_and_private_sources(desktop):
    windows, tabs = desktop
    windows.append(window(23, "Atlas billing"))
    tabs.extend([tab("Atlas notes", "B"), tab("Atlas - Sign in", "C")])
    assert ctx.match_request("Review the Atlas tab").kind == "ambiguous"
    tabs.pop(1)
    assert ctx.match_request("Review the Atlas tab").tab.id == "A"
    windows.extend([window(25, "Vault", "bitwarden.exe"), window(26, "Payroll - private browsing")])
    for question in ("Read my Vault", "Show my payroll", "What is a hash table?",
                     "Don't use my screen to explain this", "Review https://example.org/report"):
        assert ctx.match_request(question) is None


def test_active_wins_equal_match_and_follow_up(desktop):
    windows, _ = desktop
    windows.append(window(13, "report.py - Other"))
    assert ctx.match_request("Review my report").hwnd == 11
    assert ctx.match_request("How would you test it?", "Explain this function.").kind == "front"


def test_background_read_is_scoped_and_revalidated(monkeypatch, desktop):
    match = ctx.match_request("Read the quarterly budget window")
    monkeypatch.setattr(ctx.login_vault, "typed_password_shown", lambda: False)
    monkeypatch.setattr(ctx.computer, "window_exe", lambda _: "excel.exe")
    titles = iter([match.title, match.title, match.title, "unrelated"])
    monkeypatch.setattr(ctx.computer, "window_state", lambda _: (next(titles), False))
    monkeypatch.setattr(ctx.computer, "ui_elements", lambda hwnd, **kw:
                        "0,0,10,10\tText\tBudget totals\n0,0,10,10\tEdit\tsecret" if hwnd == 12 else "")
    assert ctx.shared_text(match) == "Budget totals"
    assert ctx.shared_text(match) == ""


def test_browser_without_cdp_matches_only_tab_labels(desktop, monkeypatch):
    windows, tabs = desktop
    tabs.clear()
    windows.append(window(90, "Other article - Edge", "msedge.exe"))
    probes = []
    def labels(hwnd, **kwargs):
        probes.append((hwnd, kwargs["control_types"]))
        return "0,0,20,15\tTabItem\tAtlas notes\n0,0,20,15\tTabItem\tAtlas - Login"
    monkeypatch.setattr(ctx.computer, "ui_elements", labels)
    match = ctx.match_request("Read the Atlas tab")
    assert match.kind == "tab_label" and match.hwnd == 90
    assert ctx.shared_text(match) == "" and probes == [(90, ["TabItem"])]
    assert "TabItem" in match.guidance(SimpleNamespace(activate_groups=lambda groups: None))


def test_attached_tab_text_drops_urls_and_rejects_navigation(monkeypatch):
    cdp = ctx.browser_cdp
    target = tab("Quarterly results")
    doc = dict(title=target.title, url=target.url, text="Only this page")
    class Socket:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def call(self, method, params):
            assert method == "Runtime.evaluate" and "input[type=password]" in params["expression"]
            return {"result": {"value": doc}}
    monkeypatch.setattr(cdp, "_CdpSocket", Socket)
    monkeypatch.setattr(cdp, "resolve_tab", lambda target: target)
    assert cdp.visible_text(target) == "Only this page"
    doc["url"] = "https://example.org/other"
    assert cdp.visible_text(target) == ""

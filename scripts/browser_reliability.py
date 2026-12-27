"""Local Edge regression for an attached tab. No desktop input, web requests or model calls."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.tools import browser_cdp as cdp


def run() -> None:
    edge = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
    with tempfile.TemporaryDirectory(prefix="pd-cdp-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        page = root / "fixture.html"
        page.write_text("""<title>Identical title</title>
        <button onclick="wrong++">Send later</button><button id="send" onclick="sent++;
        setTimeout(()=>document.querySelector('output').textContent='Done',250)">Send</button>
        <button>Duplicate</button><button>Duplicate</button>
        <button id="blocked" onclick="wrong++">Covered</button>
        <input id="field" value="old"><input id="other">
        <input id="steal" oninput="document.querySelector('#other').focus()">
        <input id="short" maxlength="2"><output></output>
        <script>
        let sent=0, wrong=0, submits=0;
        document.onkeydown = e => { if(e.key==='Enter') submits++ };
        const r = document.querySelector('#blocked').getBoundingClientRect();
        const cover = document.body.appendChild(document.createElement('div'));
        cover.style.cssText='position:fixed;inset:'+r.top+'px auto auto '+r.left+'px;width:100px;height:22px;background:black';
        </script>""", encoding="utf-8")
        proc = subprocess.Popen([str(edge), "--headless=new", "--disable-background-networking",
                                 "--no-first-run", "--no-default-browser-check", "--remote-debugging-port=0",
                                 f"--user-data-dir={root / 'profile'}", page.as_uri()],
                                creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            endpoint = root / "profile" / "DevToolsActivePort"
            deadline = time.monotonic() + 15
            while not endpoint.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            port = int(endpoint.read_text().splitlines()[0])
            while time.monotonic() < deadline:
                tabs = [t for t in cdp.list_tabs(port)[1] if t.url == page.as_uri() and t.title == "Identical title"]
                if tabs:
                    break
                time.sleep(.1)
            else:
                raise AssertionError("fixture did not open")
            tab = tabs[0]
            with cdp._CdpSocket(tab.ws_url) as socket:
                sibling = socket.call("Target.createTarget", {"url": page.as_uri()})["targetId"]
            while time.monotonic() < deadline:
                other = cdp.resolve_tab(sibling, port)
                if other.title == tab.title:
                    break
                time.sleep(.05)
            assert other.title == tab.title and other.id != tab.id
            def evaluate(target, expression):
                with cdp._CdpSocket(target.ws_url) as socket:
                    return socket.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})["result"]["value"]
            assert "ambiguous" in cdp.click_in_tab(text="Duplicate", tab_id=tab)
            assert "covered" in cdp.click_in_tab(selector="#blocked", tab_id=tab)
            assert "ambiguous" in cdp.click_in_tab(selector="button", tab_id=tab)
            assert "stopped" in cdp.click_in_tab(text="Send", tab_id=tab, stopped=lambda: True)
            stops = iter([False, True])
            assert "Enter was not sent" in cdp.type_in_tab("#field", "draft", submit=True, tab_id=tab,
                                                           stopped=lambda: next(stops))
            for selector in ("#steal", "#short"):
                result = cdp.type_in_tab(selector, "synthetic", submit=True, tab_id=tab)
                assert "Enter was not sent" in result, result
            assert evaluate(tab, "submits") == 0
            result = cdp.type_in_tab("#field", "synthetic", clear=True, submit=True, tab_id=tab)
            assert "Enter sent" in result, result
            assert "clicked" in cdp.click_in_tab(text="Send", tab_id=tab)
            limit = time.monotonic() + 3
            while time.monotonic() < limit and evaluate(tab, "document.querySelector('output').textContent") != "Done":
                time.sleep(.05)
            assert evaluate(tab, "[sent,wrong,submits,document.querySelector('output').textContent]") == [1,0,1,"Done"]
            assert evaluate(other, "[sent,wrong,submits,document.querySelector('#field').value]") == [0,0,0,"old"]
            print("PASS: same-title sibling unchanged, covered and ambiguous targets refused, two unsafe Enter events blocked, one verified field, one delayed receipt.")
        finally:
            if proc.poll() is None:
                try:
                    with cdp._CdpSocket(tab.ws_url) as socket:
                        socket.call("Browser.close")
                except (UnboundLocalError, OSError, RuntimeError, ValueError):
                    pass
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    run()

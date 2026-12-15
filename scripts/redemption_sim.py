"""Disposable Edge redemption simulator. No network or provider calls. Run on an idle Windows desktop."""
from __future__ import annotations

import json
from collections import Counter
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from src.tools import computer, warm_ps
from src.tools.ai_tools import find_control
from src.ui.ai_tool_host import AiToolHost

# Expected outcomes are the oracle, never provided to the recognition code.
CASES = [
    ("redeemed", "Code redeemed successfully!"),
    ("expired", "Code has expired."),
    ("already used", "Code already redeemed"),
    ("invalid", "Invalid code"),
    ("redeemed", "Redemption successful"),
    ("expired", "Kod telah tamat tempoh"),
    ("already used", "Kod sudah digunakan"),
    ("redeemed", "Berjaya ditebus"),
    ("invalid", "Kod tidak sah"),
    ("expired", "This code has expired"),
    ("redeemed", "Reward successfully redeemed"),
    ("already used", "This code has already been used"),
    ("expired", "Expired code"),
    ("redeemed", "Successfully redeemed"),
    ("invalid", "Code is invalid"),
    ("already used", "Already redeemed"),
    ("expired", "Gift code expired"),
    ("redeemed", "Redeem successful"),
    ("expired", "Code expired"),
    ("uncertain", "Unable to determine result"),
]
CODES = [f"DUCK{i:02}" for i in range(1, len(CASES)+1)]


def page(title):
    messages = dict(zip(CODES, [msg for _, msg in CASES]))
    return f"""<!doctype html><meta charset=utf-8><title>{title}</title>
<style>
body{{background:#faf4e6;color:#253d3b;font:18px Segoe UI;margin:8vh auto;width:560px}}
main,dialog{{background:#fffdf6;border:2px solid #253d3b;border-radius:18px;padding:32px}}
small{{letter-spacing:2px;font-weight:bold}} input,button{{padding:12px;font:inherit;border-radius:8px}}
button{{background:#f4bc54;border:1px solid #253d3b}}dialog::backdrop{{background:#233b3955}}
</style>
<small>PAPERDUCK / LOCAL TEST</small><h1>Reward desk</h1>
<main><label>Test code <input id=code autofocus autocomplete=off></label>
<button id=submit>Redeem</button><p id=progress>Ready</p></main>
<dialog id=popup><h2 id=receipt></h2><button onclick="popup.close()">Next</button></dialog>
<script>
const outcomes={json.dumps(messages)}, attempts=[];
window.attempts=attempts;window.shown=[];
const field=document.querySelector('#code'),btn=document.querySelector('#submit');
btn.onclick=()=>{{
 const value=field.value; attempts.push(value);btn.disabled=true;
 progress.textContent='Checking...'; const index=attempts.length;
 setTimeout(()=>{{receipt.textContent=outcomes[value] || 'Unexpected input';popup.showModal();window.shown.push(receipt.textContent)}},
   index%5===0 ? 1150 : 140+(index%3)*120);
}};
popup.onclose=()=>{{
 field.value='';btn.disabled=false;btn.style.transform='translateX('+(attempts.length%3)*24+'px)';
 progress.textContent='Ready';field.focus()
}};
</script>"""


NODE = """
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:false,args:['--force-renderer-accessibility']});
 try {
  const ctx=await browser.newContext(), other=await ctx.newPage();
  await other.setContent('<title>Background</title><input value="untouched">');
  const page=await ctx.newPage();
  await page.goto(process.argv[1]);
  await new Promise(resolve=>{process.stdin.once('data',resolve);setTimeout(resolve,180000).unref()});
  const attempts=await page.evaluate(()=>window.attempts);
  console.log(JSON.stringify([attempts,await page.evaluate(()=>window.shown),await other.locator('input').inputValue(),await page.locator('dialog').isVisible()]));
 } finally {await browser.close()}
})();
"""


def offline():
    """Drive the real provider loop and host with scripted replies, virtual time and disposable controls."""
    from scripts.deepseek_bench import Fixture, MODEL, URL
    from src.tools import ai_assist as ai
    from src.tools.ai_tools import TOOL_SPECS
    from src.tools.redemption import Redemptions
    from src.ui import ai_tool_host as ui

    clock = [0.]
    attempted, calls, levels = [], [], []
    current = {}
    cancel = threading.Event()

    def advance(seconds):
        clock[0] += seconds
        return False

    def controls(hwnd, **kw):
        row = f"{40 + 25 * (len(attempted) % 3)},40,60,30\tButton\tRedeem"
        if current.get("due", float("inf")) <= clock[0]:
            row += "\n10,10,180,30\tText\t" + CASES[len(attempted)-1][1]
        return row

    def dispatch(tool, params, approved):
        assert approved
        if tool == "type_text":
            current["text"] = params["text"]
        elif tool == "ui_action":
            assert params["x"] == 70 + 25 * (len(attempted) % 3)
            attempted.append(current["text"])
            current["due"] = clock[0] + (1.15 if len(attempted) % 5 == 0 else .25)
        else:
            raise AssertionError(tool)
        return "ok"

    cancel.wait = advance
    fake = SimpleNamespace(cancel=cancel, redemptions=Redemptions(), _allowed=lambda *a: True, _computer=dispatch)
    fake._receipt = lambda *a, **kw: AiToolHost._receipt(fake, *a, **kw)
    host = Fixture(len(CODES), "low")
    host.specs = [s for s in TOOL_SPECS if s["function"]["name"] == "computer_batch"]

    def run_batch(name, args):
        assert name == "computer_batch"
        current.clear()  # The previous dialog was dismissed between items.
        host.reads += 1
        return AiToolHost._batch(fake, **args)

    def request(url, key, path, body, *a):
        levels.append(body["reasoning_effort"])
        if host.reads == len(CODES):
            assert body.get("tool_choice") == "none"
            assert "submission uncertain" in body["messages"][-1]["content"]
        host.level = levels[-1]
        data = host.request(url, key, path, body, *a)
        for call in data["choices"][0]["message"].get("tool_calls", []):
            x, y, label = find_control(controls(1), "", "Redeem", "", 600, 400)
            args = dict(steps=[dict(tool="type_text", text=CODES[host.reads]),
                               dict(tool="ui_action", action="invoke", name=label, x=x, y=y)],
                        expect=dict(window_title="Desk", redemption="uia", timeout_s=2))
            calls.append(args)
            call["function"].update(name="computer_batch", arguments=json.dumps(args))
        return data

    host.run = run_batch
    with (patch.object(ai, "_request", request),
          patch.object(ui, "time", SimpleNamespace(monotonic=lambda: clock[0])),
          patch.object(ui.login_vault, "typed_password_shown", return_value=False),
          patch.object(computer, "foreground_window", return_value=1),
          patch.object(computer, "front_state", return_value=("Desk", False)),
          patch.object(computer, "ui_elements", controls)):
        ai._post(URL, "fixture", MODEL, [{"role": "user", "content": "Process synthetic items"}],
                 "low", None, tools=True, host=host, web=False, screen_thinking="high")
        assert attempted == CODES and list(fake.redemptions.items.values()) == [s for s, _ in CASES]
        for args in calls[:-1]:
            assert "already attempted" in AiToolHost._batch(fake, **args)
        assert attempted == CODES and levels == ["low"] * len(CODES) + ["high"]
    print("Outcomes:", dict(Counter(fake.redemptions.items.values())))
    print(f"PASS offline: {len(attempted)} submissions, 19 duplicates refused, {len(levels)} requests, "
          "low effort for confirmed items, high on uncertainty, tools off.")


def run():
    app = QApplication([])
    win = QWidget()
    win._ai_chat = None
    host = AiToolHost(win)
    title = "Paperduck-Sim-" + uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix="pd-rewards-") as tmp:
        html = Path(tmp) / "demo.html"
        html.write_text(page(title), encoding="utf8")
        proc = subprocess.Popen(["node", "-e", NODE, html.as_uri()], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        errors, positions = [], set()

        def exercise():
            try:
                for _ in range(100):
                    targets = [w for w in computer.list_windows() if title in w["title"] and w["exe"] == "msedge.exe"]
                    if len(targets) == 1:
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError("No unique simulator window")
                hwnd = targets[0]["hwnd"]
                host._pointer_target = hwnd

                def focused():
                    return computer.foreground_window() == hwnd and title in computer.window_state(hwnd)[0]

                if not focused():
                    computer.focus_window(hwnd=hwnd)
                for _ in range(200):
                    if focused() or host.cancel.is_set():
                        break
                    time.sleep(.1)
                if not focused():
                    raise RuntimeError("Simulator not focused. No input sent.")
                host._allowed = lambda kind, *a: kind == "computer" and focused()
                expect = dict(window_title=title, redemption="uia", timeout_s=4)
                for i, (code, (expected, _)) in enumerate(zip(CODES, CASES), 1):
                    if not focused() or host.cancel.is_set():
                        raise RuntimeError("Stopped or simulator lost focus")
                    if i > 1:
                        dismissed = host._batch([dict(tool="press_key", keys="esc")])
                        if dismissed.startswith("error"):
                            raise RuntimeError("Dismissal failed")
                    ready = host._wait_for_ui(dict(window_title=title, exact_control="Redeem", timeout_s=5))
                    found = find_control(computer.ui_elements(hwnd), "", "Redeem", "", *computer.screen_size())
                    if "appeared" not in ready or not isinstance(found, tuple) or found[2] != "Redeem":
                        raise RuntimeError("No unique submit button")
                    x, y, label = found
                    positions.add((x, y))
                    steps = [dict(tool="type_text", text=code),
                             dict(tool="ui_action", action="invoke", name=label, x=x, y=y)]
                    result = host._batch(steps, expect=expect)
                    if list(host.redemptions.items.values()) != [s for s, _ in CASES[:i]]:
                        if focused():
                            rows = computer.ui_elements(hwnd, control_types=["Text", "StatusBar", "Button"]).splitlines()
                            print("Receipt control types:", [r.split("\t")[1] for r in rows if CASES[i-1][1] in r and "\t" in r])
                        raise RuntimeError(f"Item {i} failed: " + " ".join(line[:100] for line in result.splitlines() if "error:" in line))
                    if expected == "uncertain":
                        assert result.startswith("error: submission uncertain")
                        assert host._run("computer_batch", {"steps": steps, "expect": expect}).startswith(
                            "error: submission uncertain")
                        break
                    assert f"Verified: item {i} {expected}." in result
                    retry = [dict(tool="paste_text", text=code.lower()), dict(tool="press_key", keys="enter")]
                    assert "already attempted" in host._batch(retry, expect=expect)
                    print(f"{i:02} {expected}", flush=True)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=exercise, daemon=True)
        worker.start()
        start = time.monotonic()
        try:
            while worker.is_alive() and time.monotonic()-start < 165:
                QTest.qWait(20)
        finally:
            host.cancel.set()
            output, _ = proc.communicate(b"close", timeout=15)
            warm_ps.close_all()
            win.close()
            app.processEvents()
        attempts, shown, other, open_popup = json.loads(output)
        if errors:
            print("Page submissions:", len(attempts), "matched:", attempts == CODES[:len(attempts)], "popup:", open_popup)
            raise errors[0]
        assert not worker.is_alive() and proc.returncode == 0 and len(positions) >= 3
        assert attempts == CODES and other == "untouched" and open_popup
        assert shown == [message for _, message in CASES]
        print("Outcomes:", dict(Counter(host.redemptions.items.values())))
        print(f"PASS {len(attempts)} single submissions, {len(positions)} positions, 19 retries blocked, "
              "unreadable result stopped, background unchanged.")


if __name__ == "__main__":
    offline() if "--offline" in sys.argv else run()

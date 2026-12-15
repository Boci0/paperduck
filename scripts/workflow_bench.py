"""Windows-only local workflows. Uses temporary windows, synthetic content and no AI calls."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from src.tools import computer, warm_ps
from src.tools.ai_tools import find_control
from src.ui.ai_tool_host import AiToolHost


def exercise(window, marker, label, outcome, destination):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        matches = [w for w in computer.list_windows() if marker in w["title"]]
        if len(matches) == 1:
            break
        QTest.qWait(150)
    else:
        raise RuntimeError("Test window did not appear")
    hwnd = matches[0]["hwnd"]
    print("Fixture window", matches[0]["exe"], flush=True)
    QTest.qWait(650)
    if computer.foreground_window() != hwnd and computer.focus_window(hwnd=hwnd).startswith("error"):
        raise RuntimeError("Test window did not gain focus")
    while time.monotonic() < deadline:
        controls = computer.ui_elements(hwnd, query=label)
        found = find_control(controls, "", label, "", *computer.screen_size())
        if isinstance(found, tuple) and found[2] == label:
            break
        QTest.qWait(200)
    else:
        raise RuntimeError("Test control not found")
    x, y, _ = found
    host = AiToolHost(window)
    host._pointer_target = hwnd
    # Only the synthetic, uniquely named fixture can be invoked. No general approval settings change.
    host._allowed = lambda kind, text, *_: (kind == "computer" and label in text
                                            and computer.foreground_window() == hwnd)
    step = dict(tool="ui_action", name=label, action="invoke", x=x, y=y)
    steps = [dict(tool="wait_for_ui", window_title=marker, exact_control=label, timeout_s=5), step]
    results = []
    started = time.monotonic()
    worker = threading.Thread(target=lambda: results.append(
        host._batch(steps, expect={"window_title": outcome, "exact_control": destination, "timeout_s": 5})), daemon=True)
    worker.start()
    while worker.is_alive() and time.monotonic() - started < 20:
        QTest.qWait(20)
    if not results or "Verified:" not in results[0] or outcome not in computer.window_state(hwnd)[0]:
        host.cancel.set()
        raise RuntimeError("Window outcome was not confirmed: " + str([line.splitlines()[0][:70] for line in results]))
    print(f"PASS verified {label.split('-')[0]} in {time.monotonic() - started:.2f}s", flush=True)


def word_preview(tmp):
    from src.tools.doc_preview import preview_document

    source = Path(tmp) / "fixture.rtf"
    original = rb"{\rtf1\ansi Paperduck first page\page Paperduck second page}"
    source.write_bytes(original)
    start = time.monotonic()
    note, sheet = preview_document(source)
    if sheet is None or sheet.isNull() or "pages 1 to 2" not in note or source.read_bytes() != original:
        raise RuntimeError("Word preview or unchanged source check failed: " + note)
    print(f"PASS Word two-page preview and unchanged source in {time.monotonic() - start:.2f}s", flush=True)


def run():
    app = QApplication([])
    window = QWidget()
    window._ai_chat = None
    window.setWindowTitle("Paperduck workflow test")
    window.resize(250, 80)
    suffix = uuid.uuid4().hex[:10]
    start, end, button = "Start-" + suffix, "Done-" + suffix, "Confirm-" + suffix
    with tempfile.TemporaryDirectory(prefix="paperduck-workflow-") as tmp:
        if "--word" in sys.argv:
            word_preview(tmp)
        root = Path(tmp) / ("Paperduck-" + suffix)
        folder = root / ("Folder-" + suffix)
        folder.mkdir(parents=True)
        child = folder / ("Child-" + suffix)
        child.mkdir()
        os.startfile(root)
        try:
            exercise(window, root.name, folder.name, folder.name, child.name)
        finally:
            # Close only the active test tab, never another Explorer window.
            hwnd = computer.foreground_window()
            if hwnd and any(n in computer.window_state(hwnd)[0] for n in (root.name, folder.name)):
                computer.press(computer.parse_keys("ctrl+w"))
                QTest.qWait(300)
        page = Path(tmp) / "sample.html"
        destination = "Receipt-" + suffix
        page.write_text(f"""<title>{start}</title><button onclick="document.title='{end}';
            this.disabled=true;setTimeout(()=>document.querySelector('#result').textContent='{destination}',850)">
            {button}</button><button id="result">{destination}-pending</button>""")
        # A dedicated Edge profile keeps the fixture separate from normal browsing.
        browser = subprocess.Popen(["node", "-e", """
const {chromium} = require('playwright');
(async () => {
 const browser = await chromium.launch({channel:'msedge',headless:false,args:['--force-renderer-accessibility']});
 try {
  const page = await browser.newPage();
  await page.goto(process.argv[1]);
  await new Promise(resolve => {process.stdin.once('data',resolve);setTimeout(resolve,45000).unref()});
 } finally {await browser.close();process.exit(0)}
})();
""", page.as_uri()], stdin=subprocess.PIPE)
        try:
            exercise(window, start, button, end, destination)
        finally:
            browser.communicate(b"close", timeout=10)
    warm_ps.close_all()
    window.close()
    app.processEvents()
    subprocess.run([sys.executable, str(Path(__file__).with_name("pointer_smoke.py")), "--switch"], check=True, timeout=20)


if __name__ == "__main__":
    run()

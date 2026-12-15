"""Offline Edge layout smoke test. Requires Node with Playwright on NODE_PATH."""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.tools.phone_bridge import _app_html

PROBE = """
const {chromium} = require('playwright');
(async () => {
  const browser = await chromium.launch({channel:'msedge', headless:true});
  try {
    const page = await browser.newPage({isMobile:true, hasTouch:true});
    await page.route('**/*', route => route.abort());
    const source = require('fs').readFileSync(0,'utf8');
    const rows = [];
    for (const [width,height,inset] of [[320,568,0],[360,318,0],[390,844,34],[430,380,34],[844,300,21]]) {
      await page.setViewportSize({width,height});
      // Desktop Edge reports zero insets. Exercise the CSS with fixture values.
      await page.setContent(source.replaceAll('env(safe-area-inset-bottom, 0px)', inset + 'px'));
      await page.fill('#draft','Boleh explain this example? '.repeat(5));
      await page.waitForFunction(() => document.documentElement.style.getPropertyValue('--app-h')
          === Math.round(visualViewport.height) + 'px');
      rows.push(await page.evaluate(inset => {
        const rect = id => document.getElementById(id).getBoundingClientRect();
        return [innerWidth,innerHeight,inset,document.documentElement.scrollWidth,
          rect('chatPane').height,rect('draft').width,rect('sendBtn').right,
          rect('sendBtn').bottom,rect('attachBtn').left];
      }, inset));
    }
    const text = 'Boleh explain this example? '.repeat(4);
    await page.setViewportSize({width:320,height:568});
    await page.fill('#draft', text);
    await page.waitForFunction(() => document.querySelector('#draft').offsetHeight > 80);
    const narrow = await page.locator('#draft').evaluate(el => el.offsetHeight);
    await page.setViewportSize({width:844,height:300});
    await page.waitForFunction(h => document.querySelector('#draft').offsetHeight < h, narrow, {timeout:3000});
    if (await page.inputValue('#draft') !== text) throw Error('Draft changed on rotation');
    console.log(JSON.stringify(rows));
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode=1});
"""


if __name__ == "__main__":
    page = _app_html("fixture", "fixture").replace("<head>", """<head><script>
      window.fetch = () => new Promise(() => {});
      window.EventSource = class { addEventListener() {} close() {} };
    </script>""")
    rows = json.loads(subprocess.check_output(["node", "-e", PROBE], input=page.encode(), timeout=45))
    for w, h, inset, width, chat, draft, right, bottom, left in rows:
        print(f"{w}x{h}: inset {inset}px, chat {chat:.0f}px, draft {draft:.0f}px, send ({right:.0f}, {bottom:.0f})")
        assert width <= w and chat >= 40 and draft >= 80 and left >= 0 and 0 < right <= w and 0 < bottom <= h - inset, rows

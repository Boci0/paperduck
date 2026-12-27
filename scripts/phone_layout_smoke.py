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
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.setDefaultTimeout(3500);
    await page.route('**/*', route => route.abort());
    const source = require('fs').readFileSync(0,'utf8');
    const rows = [];
    for (const [width,height,inset] of [[320,568,0],[360,318,0],[390,844,34],[430,380,34],[844,300,21]]) {
      await page.setViewportSize({width,height});
      // Desktop Edge reports zero insets. Exercise the CSS with fixture values.
      await page.setContent(source.replaceAll('env(safe-area-inset-bottom, 0px)', inset + 'px'));
      await page.waitForSelector('#quickChats');
      if (await page.evaluate(() => {
        const pane = document.querySelector('#chatPane').getBoundingClientRect();
        const hero = document.querySelector('#emptyNote').getBoundingClientRect();
        return hero.top < pane.top - 1 || (innerHeight > 440 && hero.bottom > pane.bottom + 1);
      })) throw Error('Clipped welcome at ' + width);
      await page.click('#settingsBtn');
      await page.click('#chatsBtn');
      await page.fill('#chatFilter', 'FIELD');
      await page.waitForSelector('.session-row');
      if (await page.locator('.session-row:visible').count() !== 1) throw Error('Session filter at ' + width);
      await page.fill('#chatFilter', 'missing');
      await page.waitForSelector('#noMatches');
      await page.click('#closeChatsBtn');
      await page.click('#screenBtn');
      await page.waitForSelector('#screenDrawer');
      await page.click('.screen-opts summary');
      await page.selectOption('#screenFmtSelect', 'png');
      await page.click('#screenBtn');
      await page.evaluate(() => window.stateEvent({data:JSON.stringify({
        target:'phone', busy:true, model:'fixture', approvals:[{
          id:'test', intro:'Confirm action', detail:'Review this request', choices:['once','chat']
        }]
      })}));
      await page.waitForSelector('.approval-actions');
      const controls = await page.locator('.approval-actions button, #stopBtn, .target-btn').evaluateAll(
        buttons => buttons.map(b => b.getBoundingClientRect().toJSON()));
      if (controls.length !== 6 || controls.some(r => r.height < 44 || r.left < 0 || r.right > width))
        throw Error('Touch targets at ' + width + JSON.stringify(controls));
      await page.evaluate(() => window.stateEvent({data:JSON.stringify({target:'phone',model:'fixture'})}));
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
    await page.setViewportSize({width:375,height:667});
    await page.setInputFiles('#fileInput', {name:'notes.txt', mimeType:'text/plain', buffer:Buffer.from('notes')});
    await page.click('#targetLaptopBtn');
    await page.waitForSelector('#targetLaptopBtn.active');
    if (await page.inputValue('#draft') || await page.isVisible('#attachStrip')) throw Error('Draft crossed targets');
    await page.click('.user .copy-link');
    if (await page.inputValue('#draft') !== 'Earlier request') throw Error('Reuse text');
    await page.click('#targetPhoneBtn');
    await page.waitForSelector('#targetPhoneBtn.active');
    if (await page.inputValue('#draft') !== text || !await page.isVisible('#attachStrip')) throw Error('Lost draft');
    await page.click('#sendBtn');
    await page.waitForSelector('#queueBar');
    await page.evaluate(() => window.dispatchEvent(new Event('online')));
    await page.click('#targetLaptopBtn');
    await page.waitForSelector('#targetLaptopBtn.active');
    if (!await page.isDisabled('#queueRetryBtn')) throw Error('Wrong destination retry');
    await page.click('#targetPhoneBtn');
    await page.waitForSelector('#targetPhoneBtn.active');
    await page.click('#queueRetryBtn');
    await page.waitForSelector('#queueBar', {state:'hidden'});
    const sent = await page.evaluate(() => window.sent);
    if (sent.length !== 2 || sent.some(m => m.target !== 'phone' || !m.attachments[0].data_b64))
      throw Error('Unexpected retry or upload');
    await page.context().setOffline(true);
    await page.fill('#draft', 'Offline note');
    await page.click('#sendBtn');
    await page.waitForSelector('#queueBar');
    await page.context().setOffline(false);
    await page.waitForSelector('#queueBar', {state:'hidden'});
    const messages = await page.evaluate(() => window.messages);
    if (messages.length !== 1 || messages[0].target !== 'phone' || messages[0].text !== 'Offline note')
      throw Error('Offline queue');
    if (errors.length) throw Error(errors.join(', '));
    console.log(JSON.stringify(rows));
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode=1});
"""


if __name__ == "__main__":
    page = _app_html("fixture", "fixture").replace("<head>", """<head><script>
      window.sent = [];
      window.messages = [];
      var target = 'phone';
      window.fetch = async (url, options) => {
        const body = JSON.parse(options?.body || '{}');
        if (url === '/api/target') target = body.target;
        if (url === '/api/send') window.messages.push(body);
        if (url.startsWith('/api/screen?')) return Response.json({error:'Offline fixture'}, {status:503});
        if (url === '/api/upload') {
          window.sent.push(body);
          if (window.sent.length === 1) throw Error('connection dropped');
        }
        const state = {target, ready:true, model:'fixture',
          history:target === 'phone' ? [] : [{role:'user', text:'Earlier request'}]};
        const sessions = ['Field notes','Other'].map(title => ({title,turns:2,age:'1h'}));
        return Response.json(url === '/api/state' ? state : {ok:true,state,sessions});
      };
      window.EventSource = class { addEventListener(_, fn) { window.stateEvent = fn; } close() {} };
    </script>""")
    rows = json.loads(subprocess.check_output(["node", "-e", PROBE], input=page.encode(), timeout=45))
    for w, h, inset, width, chat, draft, right, bottom, left in rows:
        print(f"{w}x{h}: inset {inset}px, chat {chat:.0f}px, draft {draft:.0f}px, send ({right:.0f}, {bottom:.0f})")
        assert width <= w and chat >= 40 and draft >= 80 and left >= 0 and 0 < right <= w and 0 < bottom <= h - inset, rows

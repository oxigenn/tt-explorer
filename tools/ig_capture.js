// Instagram authenticated capture: injects a Cookie header + UA, opens the
// logged-in profile, opens followers/following and records the
// /api/v1/friendships/ requests (URL, headers, response body).
//
// env: IG_COOKIE_FILE, IG_UA_FILE, IG_TARGET (optional @username)
// writes /tmp/ig_capture.json
const fs = require('fs');
const { chromium } = require('/home/user/.reverse-api/node/rae-playwright-mcp@0.0.9/node_modules/playwright-core');

const EXE = '/home/user/.cache/ms-playwright/chromium-1259/chrome-linux64/chrome';
const UA = fs.readFileSync(process.env.IG_UA_FILE, 'utf8').trim();
const COOKIE = fs.readFileSync(process.env.IG_COOKIE_FILE, 'utf8').trim();
const TARGET = (process.env.IG_TARGET || '').replace(/^@/, '').trim();

function parseCookies(header) {
  return header.split(';').map(s => s.trim()).filter(Boolean).map(kv => {
    const i = kv.indexOf('=');
    return { name: kv.slice(0, i), value: kv.slice(i + 1), domain: '.instagram.com', path: '/' };
  });
}

(async () => {
  const browser = await chromium.launch({
    headless: true, executablePath: EXE,
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  });
  const ctx = await browser.newContext({
    userAgent: UA, viewport: { width: 1280, height: 900 }, locale: 'en-US',
  });
  await ctx.addCookies(parseCookies(COOKIE));

  const page = await ctx.newPage();
  const captured = [];
  page.on('request', async req => {
    if (!req.url().includes('/api/v1/friendships/')) return;
    let headers = {};
    try { headers = await req.allHeaders(); } catch (e) {}
    captured.push({ type: 'request', url: req.url(), method: req.method(), headers });
  });
  page.on('response', async resp => {
    if (!resp.url().includes('/api/v1/friendships/')) return;
    let body = '';
    try { body = await resp.text(); } catch (e) {}
    captured.push({ type: 'response', url: resp.url(), status: resp.status(), body: body.slice(0, 400000) });
  });

  await page.goto('https://www.instagram.com/', { waitUntil: 'load', timeout: 60000 });
  await page.waitForTimeout(3500);
  const title = await page.title();
  const loginForm = await page.locator('input[name="username"]').count();

  let target = TARGET;
  if (!target) {
    const href = await page.evaluate(() => {
      const links = [...document.querySelectorAll('a[href]')];
      for (const a of links) {
        const h = a.getAttribute('href') || '';
        if (/^\/[A-Za-z0-9._]+\/$/.test(h) && a.querySelector('img')) return h;
      }
      return null;
    });
    if (href) target = href.replace(/\//g, '');
  }
  console.log(JSON.stringify({ step: 'login', title, loginForm: !!loginForm, target: target || null }));

  if (!target) {
    await browser.close();
    console.log(JSON.stringify({ error: 'could not determine target username; set IG_TARGET' }));
    process.exit(1);
  }

  for (const kind of ['following', 'followers']) {
    await page.goto(`https://www.instagram.com/${target}/${kind}/`, { waitUntil: 'load', timeout: 60000 });
    await page.waitForTimeout(4000);
    for (let i = 0; i < 4; i++) {
      const h = await page.evaluateHandle(() => {
        let best = null, bestLinks = -1;
        for (const d of document.querySelectorAll('div')) {
          if (!(d.scrollHeight > d.clientHeight + 80 && d.clientHeight > 200)) continue;
          const n = d.querySelectorAll('a[href^="/"]').length;
          if (n > bestLinks) { bestLinks = n; best = d; }
        }
        return best;
      }).catch(() => null);
      const el = h && h.asElement();
      if (el) {
        await el.evaluate(e => {
          e.setAttribute('tabindex', '-1'); e.focus(); e.scrollTop = e.scrollHeight;
        }).catch(() => {});
      }
      await page.keyboard.press('End').catch(() => {});
      await page.mouse.wheel(0, 3000).catch(() => {});
      await page.waitForTimeout(1500);
    }
    await page.waitForTimeout(1500);
  }

  fs.writeFileSync('/tmp/ig_capture.json', JSON.stringify(captured, null, 2));
  console.log(JSON.stringify({
    done: true,
    requests: captured.filter(r => r.type === 'request').length,
    responses: captured.filter(r => r.type === 'response').length,
  }));
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });

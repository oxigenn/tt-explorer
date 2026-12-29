// Authenticated TikTok capture of /api/user/list/ for Following & Followers tabs.
const fs = require('fs');
const { chromium } = require('/home/user/.npm/_npx/f6cd8587ad343a10/node_modules/playwright-core');

const EXE = '/home/user/.cache/ms-playwright/chromium-1259/chrome-linux64/chrome';
const PROXY = { server: 'http://127.0.0.1:17890' };
const SID = fs.readFileSync(process.env.SID_FILE, 'utf8').trim();
const TTWID = process.env.TTWID_FILE ? fs.readFileSync(process.env.TTWID_FILE, 'utf8').trim() : '';
const HANDLE = process.env.HANDLE || 'ededed2213';

const out = { handle: HANDLE, captures: [] };
const log = (...a) => console.error('[cap]', ...a);

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: EXE, proxy: PROXY,
    args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  const ctx = await browser.newContext({
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    viewport: { width: 1280, height: 900 }, locale: 'en-US',
  });
  const cookies = [{ name: 'sessionid', value: SID, domain: '.tiktok.com', path: '/', httpOnly: true, secure: true, sameSite: 'Lax' }];
  if (TTWID) cookies.push({ name: 'ttwid', value: TTWID, domain: '.tiktok.com', path: '/', httpOnly: true, secure: true, sameSite: 'Lax' });
  await ctx.addCookies(cookies);

  const page = await ctx.newPage();
  let phase = 'load';
  page.on('response', async (resp) => {
    if (resp.url().includes('/api/user/list/')) {
      let body = '';
      try { body = await resp.text(); } catch (e) { body = ''; }
      const scene = (resp.url().split('?')[1] || '').match(/scene=(\d+)/)?.[1] || '?';
      out.captures.push({ phase, scene, status: resp.status(), len: body.length, url: resp.url(), body: body.slice(0, 30000) });
      log('captured scene', scene, 'phase', phase, 'status', resp.status(), 'len', body.length);
    }
  });

  await page.goto(`https://www.tiktok.com/@${HANDLE}`, { waitUntil: 'load', timeout: 45000 });
  await page.waitForTimeout(3000);

  for (const [label, sel] of [['following', '[data-e2e="following-count"]'], ['followers', '[data-e2e="followers-count"]']]) {
    phase = label;
    try {
      const el = page.locator(sel).first();
      await el.click({ timeout: 10000 });
      log('clicked', label, 'via', sel);
    } catch (e) {
      log('click fail', label, e.message.split('\n')[0]);
      // fallback: click the stat strong by text near label
    }
    await page.waitForTimeout(5000);
    // close any modal by pressing Escape to reset
    await page.keyboard.press('Escape').catch(() => {});
    await page.waitForTimeout(1000);
  }
  await page.screenshot({ path: '/tmp/tt_after2.png' });
  fs.writeFileSync('/tmp/tt_userlist_capture2.json', JSON.stringify(out, null, 2));
  log('total captures', out.captures.length);
  await browser.close();
})().catch(e => { console.error('FATAL', e.message); process.exit(1); });

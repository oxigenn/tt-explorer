// Headless fetch of a TikTok account's Following/Followers via the logged-in
// web session. TikTok signs /api/user/list/ in JS (X-Dynosaur/X-Gnarly), so a
// plain HTTP client gets an empty body; a real browser is required.
//
// env: HANDLE, TYPE (following|followers), MAX_PAGES, SID_FILE or TT_SESSIONID,
//      TTWID_FILE or TT_TTWID. Prints one JSON object on stdout.
const fs = require('fs');

// Портативная загрузка playwright: локальный node_modules (Docker),
// глобальный пакет или путь из reverse-api на сервере.
function loadPlaywright() {
  const tries = [];
  if (process.env.PLAYWRIGHT_MODULE) tries.push(process.env.PLAYWRIGHT_MODULE);
  tries.push('playwright-core', 'playwright',
    '/home/user/.reverse-api/node/rae-playwright-mcp@0.0.9/node_modules/playwright-core');
  for (const m of tries) {
    try { return require(m); } catch (e) { /* next */ }
  }
  throw new Error('playwright-core не найден');
}
const { chromium } = loadPlaywright();

function findChrome() {
  const candidates = [
    process.env.TT_CHROME,
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    '/home/user/.cache/ms-playwright/chromium-1259/chrome-linux64/chrome',
  ].filter(Boolean);
  for (const p of candidates) {
    try { if (fs.existsSync(p)) return p; } catch (e) { /* next */ }
  }
  return null; // пусть playwright возьмёт свой установленный браузер
}

const EXE = findChrome();
const PROXY = process.env.TT_PROXY ? { server: process.env.TT_PROXY } : null;
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';

const HANDLE = (process.env.HANDLE || '').replace(/^@/, '').trim();
const TYPE = process.env.TYPE === 'followers' ? 'followers' : 'following';
const SCENE = TYPE === 'followers' ? '67' : '21';
const MAX_PAGES = Math.max(1, parseInt(process.env.MAX_PAGES || '80', 10));
const SEL = TYPE === 'followers' ? '[data-e2e="followers-count"]' : '[data-e2e="following-count"]';

function readSecret(envFile, envVal) {
  if (envVal) return envVal.trim();
  if (envFile && fs.existsSync(envFile)) return fs.readFileSync(envFile, 'utf8').trim();
  return '';
}
const SID = readSecret(process.env.SID_FILE, process.env.TT_SESSIONID);
const TTWID = readSecret(process.env.TTWID_FILE, process.env.TT_TTWID);
const log = (...a) => console.error('[tt-list]', ...a);

if (!HANDLE) { console.log(JSON.stringify({ error: 'no handle' })); process.exit(2); }
if (!SID) { console.log(JSON.stringify({ error: 'no sessionid' })); process.exit(2); }

const users = new Map();
let reportedTotal = null, hasMore = true, pagesSeen = 0;

(async () => {
  const launchOpts = {
    headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  };
  if (EXE) launchOpts.executablePath = EXE;
  if (PROXY) launchOpts.proxy = PROXY;
  log('chrome', EXE || '(playwright bundled)', 'proxy', PROXY ? PROXY.server : 'none');
  const browser = await chromium.launch(launchOpts);
  const ctx = await browser.newContext({ userAgent: UA, viewport: { width: 1280, height: 900 }, locale: 'en-US' });
  const cookies = [{ name: 'sessionid', value: SID, domain: '.tiktok.com', path: '/', httpOnly: true, secure: true, sameSite: 'Lax' }];
  if (TTWID) cookies.push({ name: 'ttwid', value: TTWID, domain: '.tiktok.com', path: '/', httpOnly: true, secure: true, sameSite: 'Lax' });
  await ctx.addCookies(cookies);

  const page = await ctx.newPage();
  page.on('response', async (resp) => {
    const url = resp.url();
    if (!url.includes('/api/user/list/')) return;
    const scene = (url.split('?')[1] || '').match(/scene=(\d+)/)?.[1];
    if (scene !== SCENE) return;
    let b;
    try { b = JSON.parse(await resp.text()); } catch { return; }
    pagesSeen++;
    if (typeof b.total === 'number') reportedTotal = b.total;
    if (b.hasMore === false) hasMore = false;
    for (const it of (b.userList || [])) {
      const u = it.user || it;
      if (!u.id || !u.uniqueId || users.has(u.id)) continue;
      users.set(u.id, {
        id: String(u.id),
        uniqueId: u.uniqueId || '',
        nickname: u.nickname || '',
        secUid: u.secUid || '',
        signature: u.signature || '',
        avatarUrl: u.avatarLarger || u.avatarMedium || u.avatarThumb || '',
        verified: !!u.verified,
        privateAccount: !!u.privateAccount,
      });
    }
  });

  await page.goto(`https://www.tiktok.com/@${HANDLE}`, { waitUntil: 'load', timeout: 45000 });
  await page.waitForTimeout(2500);

  // Профиль владельца уже в HTML страницы — забираем без отдельного запроса.
  const owner = await page.evaluate(() => {
    const el = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
    if (!el) return null;
    try {
      const d = JSON.parse(el.textContent);
      const info = d.__DEFAULT_SCOPE__ && d.__DEFAULT_SCOPE__['webapp.user-detail'];
      const ud = info && info.userInfo;
      const u = ud && ud.user;
      if (!u || !u.uniqueId) return null;
      const st = ud.stats || {};
      return {
        id: String(u.id || ''), uniqueId: u.uniqueId, nickname: u.nickname || '',
        signature: u.signature || '', avatarUrl: u.avatarLarger || u.avatarMedium || '',
        verified: !!u.verified, followerCount: st.followerCount, followingCount: st.followingCount,
      };
    } catch { return null; }
  }).catch(() => null);

  try { await page.locator(SEL).first().click({ timeout: 10000 }); log('opened', TYPE, 'modal'); }
  catch (e) { log('open fail', e.message.split('\n')[0]); }

  // Grab the modal's actual scroll container and wheel directly over it.
  const picked = await page.evaluateHandle(() => {
    let best = null, bestLinks = -1;
    for (const el of document.querySelectorAll('div')) {
      if (!(el.scrollHeight > el.clientHeight + 40 && el.clientHeight > 150)) continue;
      const n = el.querySelectorAll('a[href^="/@"]').length;
      if (n > bestLinks) { bestLinks = n; best = el; }
    }
    return best;
  }).catch(() => null);
  const listEl = picked && picked.asElement();
  if (listEl) {
    await listEl.scrollIntoViewIfNeeded().catch(() => {});
    await listEl.evaluate(el => { el.setAttribute('tabindex', '-1'); el.focus(); }).catch(() => {});
  }
  log('listEl', !!listEl);

  let lastCount = -1, idle = 0;
  for (let i = 0; i < MAX_PAGES; i++) {
    if (listEl) {
      await listEl.evaluate(el => { el.focus(); el.scrollTop = el.scrollHeight; el.dispatchEvent(new Event('scroll', { bubbles: true })); }).catch(() => {});
      await page.keyboard.press('End').catch(() => {});
      await page.keyboard.press('PageDown').catch(() => {});
    }
    await page.waitForTimeout(1200);
    if (i % 4 === 0) log('step', i, 'users', users.size, 'pages', pagesSeen);
    if (users.size === lastCount) { idle++; } else { idle = 0; lastCount = users.size; }
    if (users.size >= (reportedTotal || Infinity) && !hasMore) break;
    if (idle >= 8) break; // no progress
  }

  const list = Array.from(users.values());
  const result = {
    handle: HANDLE, type: TYPE, scene: Number(SCENE),
    owner, reportedTotal, hasMore, pagesSeen, count: list.length,
    users: list,
  };
  await browser.close();
  // U+2028/U+2029 допустимы в JSON, но многие парсеры считают их переводом строки.
  const payload = JSON.stringify(result)
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
  console.log(payload);
})().catch(e => { console.log(JSON.stringify({ error: e.message })); process.exit(1); });

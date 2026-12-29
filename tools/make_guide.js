// Рендер скриншотов для раздела «Инструкция».
// Запуск: node tools/make_guide.js
const path = require('path');
const { chromium } = require('/home/user/.reverse-api/node/rae-playwright-mcp@0.0.9/node_modules/playwright-core');

const EXE = '/home/user/.cache/ms-playwright/chromium-1259/chrome-linux64/chrome';
const ROOT = path.resolve(__dirname, '..');
const SRC = 'file://' + path.join(ROOT, 'static/guide/mockup.html');

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: EXE, args: ['--no-sandbox'] });
  const ctx = await browser.newContext({ viewport: { width: 1240, height: 760 }, deviceScaleFactor: 2 });
  const page = await ctx.newPage();
  await page.goto(SRC, { waitUntil: 'load' });
  await page.evaluate(() => document.fonts && document.fonts.ready);
  await page.waitForTimeout(300);
  const shots = await page.$$('.shot');
  for (let i = 0; i < shots.length; i++) {
    const out = path.join(ROOT, `static/guide/step-${i + 1}.png`);
    await shots[i].screenshot({ path: out });
    console.log('saved', out);
  }
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });

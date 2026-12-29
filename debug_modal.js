const fs = require('fs');
const { chromium } = require('/home/user/.npm/_npx/f6cd8587ad343a10/node_modules/playwright-core');
const EXE = '/home/user/.cache/ms-playwright/chromium-1259/chrome-linux64/chrome';
const PROXY = { server: 'http://127.0.0.1:17890' };
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const SID = fs.readFileSync(process.env.SID_FILE,'utf8').trim();
const TTWID = process.env.TTWID_FILE ? fs.readFileSync(process.env.TTWID_FILE,'utf8').trim() : '';
(async()=>{
  const b=await chromium.launch({headless:true,executablePath:EXE,proxy:PROXY,args:['--no-sandbox','--disable-dev-shm-usage']});
  const ctx=await b.newContext({userAgent:UA,viewport:{width:1280,height:900},locale:'en-US'});
  await ctx.addCookies([{name:'sessionid',value:SID,domain:'.tiktok.com',path:'/',httpOnly:true,secure:true,sameSite:'Lax'},
    ...(TTWID?[{name:'ttwid',value:TTWID,domain:'.tiktok.com',path:'/',httpOnly:true,secure:true,sameSite:'Lax'}]:[])]);
  const p=await ctx.newPage();
  await p.goto('https://www.tiktok.com/@ededed2213',{waitUntil:'load',timeout:45000});
  await p.waitForTimeout(2500);
  await p.locator('[data-e2e="following-count"]').first().click({timeout:10000}).catch(()=>{});
  await p.waitForTimeout(3500);
  const info=await p.evaluate(()=>{
    const out={dialogs:document.querySelectorAll('[role="dialog"]').length, scrollables:[], links:document.querySelectorAll('a[href^="/@"]').length, buttons:[]};
    for(const el of document.querySelectorAll('div')){
      if(el.scrollHeight>el.clientHeight+40 && el.clientHeight>150){
        out.scrollables.push({cls:(el.className||'').toString().slice(0,40),sh:el.scrollHeight,ch:el.clientHeight,st:el.scrollTop, links:el.querySelectorAll('a[href^="/@"]').length});
      }
    }
    out.scrollables=out.scrollables.slice(0,8);
    for(const bt of document.querySelectorAll('button,[role="button"]')){
      const t=(bt.textContent||'').trim(); if(t && t.length<30) out.buttons.push(t);
    }
    out.buttons=out.buttons.slice(0,15);
    return out;
  });
  console.log(JSON.stringify(info,null,2));
  await b.close();
})().catch(e=>{console.error('ERR',e.message);process.exit(1)});

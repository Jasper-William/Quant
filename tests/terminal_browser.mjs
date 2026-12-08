import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {existsSync} from 'node:fs';
import {readFile,writeFile,mkdtemp,mkdir} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

const base = new URL(process.env.DOROTHY_TERMINAL_URL || 'http://127.0.0.1:18765/terminal');
assert.equal(base.protocol,'http:');
assert.ok(['127.0.0.1','localhost'].includes(base.hostname));
assert.equal(base.pathname,'/terminal');
assert.ok(!base.username && !base.password && !base.search && !base.hash);
const home = process.env.DOROTHY_TERMINAL_TEST_HOME;
assert.ok(home,'An isolated test home is required');
const output = process.env.DOROTHY_TERMINAL_CAPTURE_DIR;
const useArchive = process.env.DOROTHY_TERMINAL_REAL_FIXTURE === '1';
const password = (await readFile(join(home,'.env'),'utf8')).split('\n')
  .find(line=>line.startsWith('DOROTHY_TERMINAL_PASSWORD=')).split('=')[1];
const browser = process.env.DOROTHY_CHROME_BIN ||
  ['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','/usr/bin/google-chrome','/usr/bin/chromium']
    .find(path=>existsSync(path));
assert.ok(browser,'Chromium or Chrome is required');
const args = ['--headless=new','--no-first-run','--disable-background-networking','--no-proxy-server','--disable-extensions','--disable-sync',
  '--remote-debugging-address=127.0.0.1','--remote-debugging-port=0'];
if (process.env.GITHUB_ACTIONS==='true' && process.platform==='linux') {
  args.push('--no-sandbox','--disable-dev-shm-usage');
}
const delay = ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function until(fn,description,seconds=12) {
  const end=Date.now()+seconds*1000;
  while (Date.now()<end) {
    let value;
    try { value=await fn(); } catch { value=false; }
    if (value) return value;
    await delay(200);
  }
  throw new Error('Browser validation did not complete: '+description);
}

async function launchBrowser() {
  const failures = [];
  for (let attempt=1; attempt<=2; attempt++) {
    const profile = await mkdtemp(join(tmpdir(),'dorothy-browser-'));
    const chrome = spawn(browser,[...args,'--user-data-dir='+profile,'about:blank'],{stdio:'ignore'});
    let spawnError;
    chrome.once('error', error=>{spawnError=error.code || error.name;});
    const deadline = Date.now()+25000;
    while (!spawnError && chrome.exitCode===null && chrome.signalCode===null && Date.now()<deadline) {
      // Chrome can create the file before it finishes writing the port.
      const value = await readFile(join(profile,'DevToolsActivePort'),'utf8').catch(()=> '');
      const port = value.split('\n')[0].trim();
      if (/^\d+$/.test(port) && Number(port)>0 && Number(port)<=65535) return {chrome,port};
      await delay(200);
    }
    failures.push(spawnError || chrome.exitCode || chrome.signalCode || 'debug port timeout');
    chrome.kill();
  }
  throw new Error('Chrome did not expose a DevTools port: '+failures.join(', '));
}

let ws;
const {chrome,port} = await launchBrowser();
try {
  const tab = await until(async () => {
    const targets = await (await fetch('http://127.0.0.1:'+port+'/json/list')).json();
    return targets.find(target => target.type === 'page' && target.url === 'about:blank');
  },'isolated browser tab');
  ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{
    ws.addEventListener('open',resolve,{once:true});
    ws.addEventListener('error',reject,{once:true});
  });
  const pending=new Map();
  let sequence=0;
  ws.addEventListener('message',event=>{
    const msg=JSON.parse(event.data);
    if (!pending.has(msg.id)) return;
    const [resolve,reject]=pending.get(msg.id);
    pending.delete(msg.id);
    if(msg.error) reject(new Error(msg.error.message));
    else resolve(msg.result);
  });
  function cdp(method,params={}) {
    return new Promise((resolve,reject)=>{
      const id=++sequence;
      pending.set(id,[resolve,reject]);
      ws.send(JSON.stringify({id,method,params}));
    });
  }
  async function js(expression) {
    const result=await cdp('Runtime.evaluate',{expression,returnByValue:true});
    if(result.exceptionDetails) throw new Error('Browser JS evaluation failed');
    return result.result.value;
  }
  const address=base.href;
  const screens = [
    ['overview','数据覆盖','OVERVIEW'],['bitcoin','真实现货行情','BITCOIN'],
    ['gold',useArchive?'HISTORICAL_SAMPLE':'历史报价','GOLD'],['derivatives','持仓量归档及快照','DERIVATIVES'],
    ['macro','观测与版本',null],['research',useArchive?'24 个预设组合':'已注册因子','RESEARCH'],
    ['forward','Forward Research',null],['short-horizon','Market Data Monitor',null],['warehouse','SQLite 元数据',null],['system','任务与失败明细',null],
  ];
  await cdp('Emulation.setDeviceMetricsOverride',{width:1440,height:960,deviceScaleFactor:1,mobile:false});
  await cdp('Page.navigate',{url:address});
  try {
    await until(()=>js("location.pathname==='/terminal/login' && document.readyState==='complete' && !!document.querySelector('#password')"),'unauthenticated login');
  } catch (error) {
    const page = await js("location.pathname+' · '+document.body?.innerText.slice(0,160)").catch(()=> 'unavailable');
    throw new Error(error.message+' · '+page);
  }
  await js(`document.querySelector('#password').value=${JSON.stringify(password)}; document.querySelector('#login').requestSubmit();`);
  try {
    await until(()=>js("location.pathname==='/terminal' && !!document.querySelector('#screen')"),'browser login');
  } catch (error) {
    const reason=await js("document.querySelector('#login-result')?.textContent || ''");
    throw new Error(error.message+(reason ? ' ('+reason+')' : ''));
  }
  assert.equal(await js("localStorage.length+sessionStorage.length"),0);
  assert.equal(await js("document.cookie.includes('dorothy_terminal')"),false);

  for (const [path,marker,filename] of screens) {
    await js('location.hash='+JSON.stringify(path));
    try {
      await until(()=>js(`document.querySelector('#screen')?.innerText.includes(${JSON.stringify(marker)})`),path);
    } catch (error) {
      const visible=await js("document.querySelector('#screen')?.innerText.slice(0,220)");
      throw new Error(path+': '+String(visible));
    }
    assert.equal(await js("document.querySelector('#screen').innerText.startsWith('ERROR')"),false);
    if (path==='forward') {
      assert.ok(await js("document.body.innerText.includes('LIVE DISABLED')"));
      if (process.env.DOROTHY_EXPECT_FORWARD_REPLAY==='1') {
        assert.ok(await js("document.querySelector('#screen').innerText.includes('REPLAY_ONLY')"));
        assert.ok(await js("!!document.querySelector('#screen canvas.chart')"));
      } else {
        assert.ok(await js("document.querySelector('#screen').innerText.includes('NOT_STARTED')"));
      }
    }
    if (path==='short-horizon') {
      assert.ok(await js("document.querySelector('#screen').innerText.includes('NO_DATA')"));
      assert.ok(await js("document.querySelector('#screen').innerText.includes('DATA_BLOCKED')"));
      await js("const intervalSelect=document.querySelector('[aria-label=聚合周期]'); intervalSelect.value='60'; intervalSelect.dispatchEvent(new Event('change'))");
      await until(()=>js("document.querySelector('#screen')?.innerText.includes('Beta & Risk')"),'V5.1 1m view');
      const evidence=join(home,'.runtime','v51-microstructure');
      await mkdir(evidence,{recursive:true,mode:0o700});
      await writeFile(join(evidence,'schema'),'invalid synthetic receipt');
      await js("document.querySelector('#refresh').click()");
      await until(()=>js("document.querySelector('#screen')?.innerText.includes('EVIDENCE_BLOCKED')"),'V5.1 integrity failure');
    }
    if (filename && output) {
      await mkdir(output,{recursive:true,mode:0o700});
      await delay(220);
      const shot=await cdp('Page.captureScreenshot',{format:'png',fromSurface:true});
      await writeFile(join(output,`DOROTHY_TERMINAL_V2.0_${filename}.png`),Buffer.from(shot.data,'base64'),{mode:0o600});
    }
    if (path==='research' && useArchive) {
      await js("(()=>{const field=document.querySelector('[aria-label=因子快照]'); field.selectedIndex=1; field.dispatchEvent(new Event('change'));})()");
      await until(()=>js("document.querySelector('#screen').innerText.includes('快照因子值') && !!document.querySelector('canvas')"),
                  'archived factor values');
    }
    console.log('PASS',path);
  }
  if (!useArchive) {
    await js("location.hash='micro'");
    await until(()=>js("document.querySelector('#screen').innerText.includes('配置独立模拟账户')"), 'isolated micro configuration');
    await js(`(() => {
      const labels = Array.from(document.querySelectorAll('input'));
      for (const [name,value] of [['1 USDT 对应 CNY','4'],['汇率来源或假设说明','synthetic browser fixture']]) {
        const field = labels.find(input => input.getAttribute('aria-label') === name);
        field.value = value;
        field.dispatchEvent(new Event('change'));
      }
      Array.from(document.querySelectorAll('button')).find(x=>x.textContent==='配置模拟账户').click();
    })()`);
    await until(()=>js("document.querySelector('#screen').innerText.includes('启动模拟会话')"), 'micro account');
    await js("Array.from(document.querySelectorAll('button')).find(x=>x.textContent==='启动模拟会话').click()");
    await until(()=>js("document.querySelector('#screen').innerText.includes('NO_TRADE')"), 'cash-only paper session');
    await js("Array.from(document.querySelectorAll('button')).find(x=>x.textContent==='暂停').click()");
    await until(()=>js("document.querySelector('#screen').innerText.includes('PAUSED')"), 'cash-only pause');
    await js("Array.from(document.querySelectorAll('button')).find(x=>x.textContent==='复核并恢复').click()");
    await until(()=>js("document.querySelector('#screen').innerText.includes('NO_TRADE')"), 'cash-only resume');
    await cdp('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
    await delay(200);
    assert.equal(await js('document.documentElement.scrollWidth <= innerWidth'),true);
    await cdp('Emulation.setDeviceMetricsOverride',{width:1440,height:960,deviceScaleFactor:1,mobile:false});
    if (output) {
      await mkdir(output,{recursive:true,mode:0o700});
      const shot=await cdp('Page.captureScreenshot',{format:'png',fromSurface:true});
      await writeFile(join(output,'DOROTHY_TERMINAL_MICRO.png'),Buffer.from(shot.data,'base64'),{mode:0o600});
    }
    await js("Array.from(document.querySelectorAll('button')).find(x=>x.textContent==='结束会话').click()");
    await until(()=>js("document.querySelector('#screen').innerText.includes('ENDED')"), 'cash-only end');
    console.log('PASS micro configure, start, pause, resume, end');
  }

  await js("location.hash='bitcoin'");
  await until(()=>js("document.querySelector('canvas')?.width>0"),'candlestick rendering');
  const hover=await js("(()=>{const r=document.querySelector('canvas').getBoundingClientRect(); return {x:r.x+r.width*.55,y:r.y+r.height*.45};})()");
  await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',...hover});
  await until(()=>js("document.querySelector('.legend')?.innerText.includes(' UTC')"),'crosshair');
  await js("Array.from(document.querySelectorAll('button')).find(x=>x.textContent==='放大').click()");
  await cdp('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
  await delay(400);
  assert.equal(await js('document.documentElement.scrollWidth <= innerWidth'),true);
  assert.equal(await js("!!document.querySelector('[aria-current=page]')"),true);
  if (output) {
    const mobile=await cdp('Page.captureScreenshot',{format:'png',fromSurface:true});
    await writeFile(join(output,'DOROTHY_TERMINAL_V2.0_MOBILE.png'),Buffer.from(mobile.data,'base64'),{mode:0o600});
  }
  console.log('PASS crosshair, responsive viewport, browser credential handling');

  await js("document.querySelector('#logout').click()");
  await until(()=>js("location.pathname==='/terminal/login'"),'logout');
  const gate=await fetch(new URL('/data/coverage',base));
  assert.equal(gate.status,401);
  console.log('PASS logout and protected API');
} finally {
  ws?.close();
  chrome.kill();
}

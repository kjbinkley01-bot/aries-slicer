/* Browser end-to-end test: Aries Slice page served by Aries Link, talking to tests/fake_aries.py.  Run with tests/run-e2e.sh */
const { chromium } = require('playwright');
const path = require('path'), fs = require('fs');
const here = __dirname, deps = process.env.THREE_DIR; // optional local copy of three@0.147.0 when the CDN isn't reachable
const out = process.env.FAKE_OUT || path.join(here, 'out');
const t0 = Date.now(); const log = (...a) => console.log(((Date.now() - t0) / 1000).toFixed(1) + 's', ...a);
(async () => {
  const b = await chromium.launch({ args: ['--use-gl=swiftshader', '--enable-unsafe-swiftshader'] });
  const ctx = await b.newContext({ viewport: { width: 1440, height: 1000 } });
  const p = await ctx.newPage(); const errs = [];
  p.on('pageerror', (e) => errs.push('pageerror: ' + e.message)); p.on('console', (m) => { if (m.type() === 'error') errs.push(m.text()); });
  let sent = null; p.on('request', (r) => { if (r.url().includes('/api/send')) sent = { url: r.url(), body: r.postDataBuffer() }; });
  await ctx.route('**/*', (r) => { const u = r.request().url();
    if (deps && u.includes('three@0.147.0/')) return r.fulfill({ path: path.join(deps, u.split('three@0.147.0/')[1]), contentType: 'application/javascript' });
    if (u.includes('fonts.g')) return r.fulfill({ body: '', contentType: 'text/css' });
    return r.continue(); });
  await p.goto(process.env.LINK_URL || 'http://localhost:8642/');
  await p.waitForSelector('#wifiOn:not([hidden])', { timeout: 10000 }); log('Wi-Fi panel shown; pill =', await p.textContent('#linkPill'));
  await p.waitForFunction(() => !document.querySelector('#saveBtn').disabled, null, { timeout: 30000 });
  await p.setInputFiles('#fileIn', path.join(here, 'table.stl')); await p.waitForTimeout(150);
  await p.waitForFunction(() => !document.querySelector('#saveBtn').disabled, null, { timeout: 30000 }); log('sliced');
  await p.click('#findBtn');
  await p.waitForFunction(() => document.querySelector('#findBtn').textContent === 'Find', null, { timeout: 60000 });
  log('find -> ip', await p.inputValue('#ipIn'), '| list:', (await p.textContent('#foundList')).trim().slice(0, 120));
  if (!(await p.inputValue('#ipIn'))) { await p.fill('#ipIn', '127.0.0.1'); await p.dispatchEvent('#ipIn', 'change'); }
  await p.waitForFunction(() => /Nozzle: \d+/.test(document.querySelector('#chips').textContent), null, { timeout: 15000 });
  log('status pill =', await p.textContent('#linkPill'), '| chips', (await p.textContent('#chips')).replace(/\s+/g, ' '));
  await p.screenshot({ path: path.join(out, 'e2e-1-ready.png') });
  await p.check('#showPrinter'); await p.waitForTimeout(300); await p.screenshot({ path: path.join(out, 'e2e-1b-printer.png') }); await p.uncheck('#showPrinter');
  // Upload only
  await p.click('#uploadBtn');
  await p.waitForFunction(() => /Saved .* on the printer/.test(document.querySelector('#wifiHint').textContent), null, { timeout: 60000 });
  log('upload only:', await p.textContent('#wifiHint'));
  const up = sent; const upName = decodeURIComponent(up.url.match(/name=([^&]+)/)[1]);
  // Send and print, two clicks
  await p.click('#sendBtn'); log('after 1st click:', await p.textContent('#sendBtn'));
  await p.click('#sendBtn');
  await p.waitForSelector('#jobBox:not([hidden])'); await p.waitForTimeout(150); await p.screenshot({ path: path.join(out, 'e2e-2-sending.png') });
  log('during send:', await p.textContent('#jobText'));
  await p.waitForFunction(() => /started printing/.test(document.querySelector('#wifiHint').textContent), null, { timeout: 60000 });
  log('send:', await p.textContent('#wifiHint'));
  await p.waitForSelector('#pauseBtn:not([hidden])', { timeout: 15000 });
  log('printing:', await p.textContent('#jobText'), await p.textContent('#jobPct'), '| pill', await p.textContent('#linkPill'));
  await p.screenshot({ path: path.join(out, 'e2e-3-printing.png') });
  await p.click('#pauseBtn'); await p.waitForSelector('#resumeBtn:not([hidden])', { timeout: 10000 }); log('paused, pill', await p.textContent('#linkPill'));
  await p.click('#resumeBtn'); await p.waitForSelector('#pauseBtn:not([hidden])', { timeout: 10000 }); log('resumed');
  await p.click('#cancelBtn'); log('cancel 1st click:', await p.textContent('#cancelBtn'));
  await p.click('#cancelBtn'); await p.waitForSelector('#cancelBtn', { state: 'hidden', timeout: 10000 }); log('cancelled, pill', await p.textContent('#linkPill'));
  // compare bytes
  let ok = true;
  const files = fs.readdirSync(out).filter((f) => f.endsWith('.gcode'));
  for (const f of files) { const d = fs.readFileSync(path.join(out, f)); const same = Buffer.compare(d, sent.body) === 0; ok = ok && same; log("printer has", f, d.length, "bytes; matches slice:", same); }
  log('upload name', upName);
  console.log(errs.join("\n") || "no page errors"); await b.close(); if (!ok || errs.length || !files.length) { console.log("FAIL"); process.exit(1); } console.log("PASS");
})();

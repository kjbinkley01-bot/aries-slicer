/* Browser test of the Printer sheet against the fake Aries running 20x faster than real time.
   Run with tests/run-diag-e2e.sh. Screenshots go to tests/out/. */
const { chromium } = require('playwright');
const path = require('path'), fs = require('fs');
const here = __dirname, deps = process.env.THREE_DIR, out = process.env.FAKE_OUT || path.join(here, 'out');
const t0 = Date.now(); const log = (...a) => console.log(((Date.now() - t0) / 1000).toFixed(1) + 's', ...a);
const shot = (p, name) => p.screenshot({ path: path.join(out, name) });
(async () => {
  const b = await chromium.launch({ args: ['--use-gl=swiftshader', '--enable-unsafe-swiftshader'] });
  const ctx = await b.newContext({ viewport: { width: 1440, height: 1000 } });
  await ctx.grantPermissions(['notifications'], { origin: 'http://localhost:8642' });
  const p = await ctx.newPage(); const errs = [];
  p.on('pageerror', (e) => errs.push('pageerror: ' + e.message)); p.on('console', (m) => { if (m.type() === 'error') errs.push(m.text()); });
  await ctx.route('**/*', (r) => { const u = r.request().url();
    if (deps && u.includes('three@0.147.0/')) return r.fulfill({ path: path.join(deps, u.split('three@0.147.0/')[1]), contentType: 'application/javascript' });
    if (u.includes('fonts.g')) return r.fulfill({ body: '', contentType: 'text/css' });
    return r.continue(); });
  const fail = (m) => { console.log('FAIL', m); process.exitCode = 1; };
  await p.goto('http://localhost:8642/');
  await p.waitForSelector('#wifiOn:not([hidden])');
  await p.fill('#ipIn', '127.0.0.1'); await p.dispatchEvent('#ipIn', 'change');
  await p.waitForFunction(() => !document.querySelector('#saveBtn').disabled, null, { timeout: 30000 });

  // Health test: heater, two clicks
  await p.click('#printerBtn'); await p.click('#tabs [data-v="tests"]');
  const run = '[data-test="heater"] [data-role="run"]';
  await p.click(run); log('arm:', await p.textContent(run)); await p.click(run);
  await p.waitForFunction(() => /Done|Stopped/.test(document.querySelector('[data-test="heater"] [data-role="phase"]').textContent), null, { timeout: 120000 });
  log('heater test:', (await p.textContent('[data-test="heater"] [data-role="finds"]')).trim().slice(0, 100));
  await shot(p, 'diag-tests.png');

  // Leveling: rate squares and diagnose; paper-test moves
  await p.click('#tabs [data-v="level"]');
  const rate = async (i, v) => p.click(`#lvGrid [data-i="${i}"] button[data-v="${v}"]`);
  await rate(0, 1); await rate(2, 0); await rate(6, 1); await rate(8, 0); await rate(4, 0);
  const lv = (await p.textContent('#lvResult')).trim(); log('level diagnosis:', lv.slice(0, 160));
  if (!/left/i.test(lv)) fail('expected the left side to be called out');
  await p.click('#lvHome'); await p.click('#lvHome');
  await p.waitForFunction(() => /Homed/.test(document.querySelector('#lvMsg').textContent), null, { timeout: 20000 });
  await p.click('#lvPts [data-p="6"]'); await p.waitForFunction(() => /point 7/.test(document.querySelector('#lvMsg').textContent));
  log('paper test:', await p.textContent('#lvMsg'));
  await p.click('#lvOff');
  await shot(p, 'diag-level.png');

  // Print: send from the Wi-Fi panel, then watch the Live tab
  await p.click('#lvLoadBtn');
  await p.waitForFunction(() => document.querySelector('#fileName').textContent === 'Level check' && !document.querySelector('#saveBtn').disabled, null, { timeout: 30000 });
  await p.waitForFunction(() => !document.querySelector('#sendBtn').disabled, null, { timeout: 15000 });
  await p.click('#tabs [data-v="live"]');
  await p.click('#sendBtn'); await p.click('#sendBtn');
  await p.waitForFunction(() => /Printing/.test(document.querySelector('#lvTitle').textContent), null, { timeout: 30000 });
  await p.waitForTimeout(8000);
  log('live:', await p.textContent('#lvTitle'), '|', (await p.textContent('#lvTiles')).replace(/\s+/g, ' ').slice(0, 140));
  log('follow row visible:', await p.isVisible('#followRow'), '| layer slider', await p.inputValue('#layerRange'));
  await shot(p, 'diag-live.png');
  await p.click('#sheetClose'); await p.waitForSelector('#liveBar:not([hidden])', { timeout: 15000 });
  await p.waitForTimeout(6000);
  const nums = (await p.textContent('#liveNums')).replace(/\s+/g, ' '), note = await p.textContent('#liveNote'); log('live view:', nums, '|', note);
  const card = (await p.textContent('#liveBar')).replace(/\s+/g, ' ');
  if (!/X-?[\d.]+ mm/.test(nums) || !/Bed gap0\.2\d mm/.test(nums) || !/Layer 1 of 1/.test(card) || !/210 °C/.test(card)) fail('live view readouts are wrong');
  if (!(await p.isVisible('#pauseBtn')) || await p.isVisible('#wifiBlock')) fail('live view should carry the print controls and hide the side panel');
  await shot(p, 'diag-liveview.png');
  await p.click('#printerBtn'); await p.click('#tabs [data-v="live"]');
  const hover = await p.$('#chNozzle svg .hit'); const box = await hover.boundingBox();
  await p.mouse.move(box.x + box.width * 0.7, box.y + 60); await p.waitForTimeout(200);
  log('tooltip:', (await p.textContent('#chNozzle .tip').catch(() => 'none')).replace(/\s+/g, ' '));
  await shot(p, 'diag-live-hover.png');
  await p.waitForFunction(() => /Finished/.test(document.querySelector('#lvTitle').textContent) || /Finished/.test(document.querySelector('#sheetPill').textContent), null, { timeout: 240000 });
  log('finished');
  const kept = await p.evaluate(() => { const s = [{ s: 'BUILDING_FROM_SD', nt: 210 }, { s: 'READY', nt: 0, bt: 0 }]; return [chartSamples(s, true).length, chartSamples(s, false).length]; });
  if (kept.join() !== '2,1') fail('live charts must keep drawing after a print ends');

  // History and upkeep
  await p.click('#tabs [data-v="history"]'); await p.waitForSelector('#histList [data-id]');
  log('history:', (await p.textContent('#histList')).replace(/\s+/g, ' ').slice(0, 160));
  await p.click('#histList [data-id]'); await p.waitForSelector('#histView:not([hidden])');
  log('history findings:', (await p.textContent('#hvFinds')).replace(/\s+/g, ' ').slice(0, 200));
  await shot(p, 'diag-history.png');
  await p.click('#tabs [data-v="upkeep"]'); await p.fill('#spoolIn', '1'); await p.click('#spoolSet');
  await p.waitForFunction(() => /left/.test(document.querySelector('#spoolInfo').textContent));
  log('upkeep:', (await p.textContent('#upTiles')).replace(/\s+/g, ' '), '|', await p.textContent('#spoolInfo'));
  const spool = await p.textContent('#spoolInfo');
  if (!/more than is left/.test(spool)) fail('expected a spool warning for a 2 g print with 1 g left');
  await shot(p, 'diag-upkeep.png');
  await p.click('#tabs [data-v="info"]'); await p.click('#probeBtn');
  await p.waitForFunction(() => /M115/.test(document.querySelector('#probeOut').textContent));
  log('probe ok');
  await p.setViewportSize({ width: 390, height: 844 }); await p.click('#tabs [data-v="live"]'); await p.waitForTimeout(500);
  await shot(p, 'diag-phone.png');
  console.log(errs.join('\n') || 'no page errors'); if (errs.length) process.exitCode = 1;
  console.log(process.exitCode ? 'FAIL' : 'PASS');
  await b.close();
})();

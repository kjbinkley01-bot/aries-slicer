/* Does the drawn nozzle follow the real one? Plays the sliced G-code with real speeds and acceleration, hands the page a
   position every couple of seconds as Aries Link would, and compares the drawn nozzle with the true position at every frame.
   Run: THREE_DIR=... NODE_PATH=$(npm root -g) node tests/track-e2e.js */
const { chromium } = require('playwright');
const path = require('path'), fs = require('fs'), root = path.join(__dirname, '..'), deps = process.env.THREE_DIR;
const types = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css' };
(async () => {
  const b = await chromium.launch({ args: ['--use-gl=swiftshader', '--enable-unsafe-swiftshader'] });
  const p = await (await b.newContext({ viewport: { width: 1300, height: 900 } })).newPage(); let bad = 0;
  p.on('pageerror', (e) => { console.log('pageerror', e.message); bad++; });
  await p.route('**/*', (r) => { const u = new URL(r.request().url());
    if (deps && u.href.includes('three@0.147.0/')) return r.fulfill({ path: path.join(deps, u.href.split('three@0.147.0/')[1]), contentType: types['.js'] });
    const f = path.join(root, u.pathname === '/' ? 'index.html' : u.pathname);
    if (u.pathname === '/') return r.fulfill({ contentType: types['.html'], body: fs.readFileSync(f, 'utf8').replace('window.liveProbe =', 'window.T = { S, out, SIM, LIVE, simSync, simStep };\nwindow.liveProbe =') }); // let the test reach inside
    if (u.host === 'aries.test' && fs.existsSync(f)) return r.fulfill({ path: f, contentType: types[path.extname(f)] || 'application/octet-stream' });
    return r.fulfill({ status: 404, body: '' }); });
  await p.goto('http://aries.test/'); await p.waitForTimeout(500);
  await p.evaluate(() => document.querySelector('#lvLoadBtn').click());
  await p.waitForFunction(() => document.querySelector('#fileName').textContent === 'Level check' && !document.querySelector('#saveBtn').disabled, null, { timeout: 15000 });
  for (const c of [{ name: 'normal', every: 2, accel: 800, pace: 1 }, { name: 'slow printer', every: 2, accel: 400, pace: 0.75 }, { name: 'patchy Wi-Fi', every: 2, accel: 800, pace: 1, lose: 0.4 }]) {
    const r = await p.evaluate((c) => {
      const { S, out, SIM, LIVE, simSync, simStep } = window.T, half = S.origin === 'center', ox = half ? S.bedX / 2 : 0, oy = half ? S.bedY / 2 : 0, path = [];
      let x = 0, y = 0, e = 0, F = 3000, t = 0, on = false;
      for (const line of new TextDecoder().decode(out.bytes).split('\n')) {
        if (line.startsWith(';LAYER:')) { on = true; continue; }
        if (!/^G[01] /.test(line) || line.includes(';')) continue;
        const v = (k) => { const m = line.match(new RegExp(k + '(-?[\\d.]+)')); return m ? +m[1] : null; };
        const nx = v('X') ?? x, ny = v('Y') ?? y, ne = v('E') ?? e; F = v('F') ?? F;
        const d = Math.hypot(nx - x, ny - y) || Math.abs(ne - e), s = F / 60;
        if (on && d) { const dt = (d / s + Math.min(s / c.accel, Math.sqrt(d / c.accel))) / c.pace; path.push([t, t + dt, x, y, nx, ny]); t += dt; }
        x = nx; y = ny; e = ne;
      }
      let i = 0, seed = 7; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
      const truth = (q) => { while (i < path.length - 1 && path[i][1] < q) i++; const a = path[i], u = Math.max(0, Math.min(1, (q - a[0]) / (a[1] - a[0]))); return [a[2] + (a[4] - a[2]) * u, a[3] + (a[5] - a[3]) * u]; };
      const real = Date.now, T0 = 1.7e9; let clock = 0; Date.now = () => (T0 + clock) * 1000;
      Object.assign(SIM, { on: false, ly: -1, anchor: null, off: Infinity, seen: 0, rate: 0.8, t: 0, t1: null }); LIVE.match = true;
      const errs = [], dt = 1 / 30; let next = 0, inbox = [], last = null, fastest = 0, lurch = 0, n = 0;
      for (clock = 0; clock < Math.min(t, 600); clock += dt) {
        const [tx, ty] = truth(clock);
        if (clock >= next) { next += c.every; if (rnd() >= (c.lose || 0)) inbox.push([clock + 0.2 + rnd() * 1.8, { s: 'BUILDING_FROM_SD', ly: 0, x: +(tx).toFixed(2), y: +(ty).toFixed(2), t: T0 + clock }]); }
        while (inbox.length && inbox[0][0] <= clock) simSync(inbox.shift()[1]);
        if (!SIM.on) { last = null; continue; }
        const q = simStep(dt); if (!q) { last = null; continue; }
        n++; if (clock > 20) errs.push(Math.hypot(q[0] - tx - ox, q[1] - ty - oy));
        if (last) { const v = Math.hypot(q[0] - last[0], q[1] - last[1]) / dt; fastest = Math.max(fastest, v); if (v > 400) lurch++; }
        last = q;
      }
      Date.now = real; errs.sort((a, b) => a - b); const at = (f) => +errs[Math.floor(errs.length * f)]?.toFixed(1);
      return { secs: Math.round(clock), drawn: n, typical: at(0.5), p90: at(0.9), worst: at(0.999), fastest: Math.round(fastest), lurch, rate: +SIM.rate.toFixed(2) };
    }, c);
    const ok = r.typical < 4 && r.p90 < 20; if (!ok) bad++;
    console.log(ok ? 'ok  ' : 'FAIL', c.name, JSON.stringify(r));
  }
  await b.close(); process.exitCode = bad ? 1 : 0;
})();

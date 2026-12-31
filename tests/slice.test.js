/* Slicer smoke test: slices a few shapes and checks the G-code stays on the Aries bed.  node tests/slice.test.js */
const A = require('../slicer.js');
const assert = require('assert');
function tube(cx, cy, r0, r1, h, n=64) { const t=[]; for (let i=0;i<n;i++){ const a=i/n*2*Math.PI, b=(i+1)/n*2*Math.PI;
  const P=(r,ang,z)=>[cx+r*Math.cos(ang), cy+r*Math.sin(ang), z];
  // outer wall (normal out)
  t.push(...P(r1,a,0),...P(r1,b,0),...P(r1,b,h), ...P(r1,a,0),...P(r1,b,h),...P(r1,a,h));
  // inner wall (normal in)
  t.push(...P(r0,a,0),...P(r0,b,h),...P(r0,b,0), ...P(r0,a,0),...P(r0,a,h),...P(r0,b,h));
  // top ring
  t.push(...P(r0,a,h),...P(r1,a,h),...P(r1,b,h), ...P(r0,a,h),...P(r1,b,h),...P(r0,b,h));
  // bottom ring
  t.push(...P(r0,a,0),...P(r1,b,0),...P(r1,a,0), ...P(r0,a,0),...P(r0,b,0),...P(r1,b,0));
 } return t; }
function sphere(cx, cy, cz, r, nu=48, nv=24) { const t=[]; const P=(u,v)=>{const th=u/nu*2*Math.PI, ph=v/nv*Math.PI; return [cx+r*Math.sin(ph)*Math.cos(th), cy+r*Math.sin(ph)*Math.sin(th), cz-r*Math.cos(ph)];};
  for (let u=0;u<nu;u++) for (let v=0;v<nv;v++){ const a=P(u,v),b=P(u+1,v),c=P(u+1,v+1),d=P(u,v+1);
    t.push(...a,...c,...b, ...a,...d,...c); } return t; }
const tests = {
  tube: new Float32Array(tube(100,100,8,15,20)),
  sphere: new Float32Array(sphere(100,100,20,20)),
  tshape: new Float32Array([...A.box(95,95,0,105,105,30), ...A.box(80,80,28,120,120,33)]),
  inverted: (()=>{ const b=A.box(90,90,0,110,110,10); for(let i=0;i<b.length;i+=9){ for(let k=0;k<3;k++){ const t=b[i+3+k]; b[i+3+k]=b[i+6+k]; b[i+6+k]=t; } } return new Float32Array(b); })(),
  bedtest: A.bedTestMesh({}),
};
const cfgs = { tube:{infillPattern:'gyroid'}, sphere:{support:'plate', adhesion:'brim'}, tshape:{support:'everywhere', adhesion:'raft'}, inverted:{}, bedtest:{} };
let failed = 0;
for (const [name, tris] of Object.entries(tests)) {
  const t0 = Date.now();
  const res = A.slice(tris, cfgs[name]);
  const g = A.toGcode(res, { name });
  let minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9, lastE = 0, negE = 0, lines = 0;
  for (const ln of g.text.split('\n')) {
    if (!/^G[01] /.test(ln)) continue; lines++;
    const X = /X(-?[\d.]+)/.exec(ln), Y = /Y(-?[\d.]+)/.exec(ln), E = /E(-?[\d.]+)/.exec(ln);
    if (X) { minX = Math.min(minX, +X[1]); maxX = Math.max(maxX, +X[1]); }
    if (Y) { minY = Math.min(minY, +Y[1]); maxY = Math.max(maxY, +Y[1]); }
    if (E && X && +E[1] < lastE - 1e-6) negE++;
    if (E) lastE = +E[1];
  }
  try {
    assert(res.layers.length > 0, 'no layers');
    assert(lines > 100, 'too few moves');
    assert(minX >= -100 && maxX <= 100 && minY >= -100 && maxY <= 100, `off the bed: X[${minX},${maxX}] Y[${minY},${maxY}]`);
    assert.strictEqual(negE, 0, 'extrusion moves going backwards');
    assert(g.stats.time > 0 && g.stats.grams > 0, 'empty stats');
    console.log('ok  ', name.padEnd(9), `${Date.now() - t0} ms, ${res.layers.length} layers, ${(g.stats.time / 60).toFixed(1)} min, ${g.stats.grams.toFixed(1)} g`);
  } catch (e) { failed++; console.log('FAIL', name.padEnd(9), e.message); }
}

/* Run the file the way the Aries does: it skips every line containing a ;, after homing and heating by itself. */
function purge(text) {
  let z = 200, e = 0, high = 0, purged = 0;
  for (const ln of text.slice(0, text.indexOf(';LAYER:0')).split('\n')) {
    if (ln.includes(';')) continue;
    const Z = /Z(-?[\d.]+)/.exec(ln), E = /E(-?[\d.]+)/.exec(ln);
    if (Z) z = +Z[1];
    if (/^G92/.test(ln)) { if (E) e = +E[1]; continue; }
    if (E) { if (+E[1] > e) { purged += +E[1] - e; high = Math.max(high, z); } e = +E[1]; }
  }
  return { high, purged };
}
{
  const level = A.slice(A.levelTestMesh(), {});
  const check = (name, ok, note) => { if (!ok) failed++; console.log(ok ? 'ok  ' : 'FAIL', name, note || ''); };
  const text = A.toGcode(level, { name: 'level' }).text, p = purge(text);
  check('purge line on the bed', p.purged > 10 && p.high <= 0.3, `${p.purged} mm at Z${p.high}`);
  check('no command shares a line with a note', !text.split('\n').some((l) => /^\s*[^;\s].*;/.test(l)));
  check('no second homing', !/^G28/m.test(text));
  check('temperatures set once at the start', /^M104 S210$/m.test(text) && /^M140 S60$/m.test(text));
  const own = A.toGcode(Object.assign({}, level, { settings: Object.assign({}, level.settings, { startGcode: 'G1 Z4 F600 ; mine\n; note\nM107' }) }), { name: 'x' }).text;
  check('notes dropped from custom code', own.includes('\nG1 Z4 F600\n; note\nM107\n'));
  for (const [i, old] of A.OLD_START.entries()) {
    const raw = old.replace(/\{left\+(\d+)\}/g, (m, n) => -100 + +n).replace(/\{front\+([\d.]+)\}/g, (m, n) => -100 + +n);
    check(`old start ${i + 1} is caught by this test`, purge(raw + '\n;LAYER:0').high === 5);
  }
}
process.exit(failed ? 1 : 0);

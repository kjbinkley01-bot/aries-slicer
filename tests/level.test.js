/* The levelling advice must only use what the Aries has: a Z offset and two front knobs. Run: node tests/level.test.js */
const fs = require('fs'), path = require('path');
const s = fs.readFileSync(path.join(__dirname, '../index.html'), 'utf8');
const A = { LEVEL_POINTS: [[-70, 70], [0, 70], [70, 70], [-70, 0], [0, 0], [70, 0], [-70, -70], [0, -70], [70, -70]] };
const f = new Function('A', s.slice(s.indexOf('const LV_NAMES'), s.indexOf('let lvRatings')) + s.slice(s.indexOf('function diagnoseLevel'), s.indexOf('function renderLevel')) + ';return diagnoseLevel')(A);
let bad = 0; const check = (name, r, want, not) => { const t = f(r).map((x) => x.title).join(' | '); const ok = want.every((w) => t.includes(w)) && !not.some((w) => t.includes(w)); if (!ok) bad++; console.log(ok ? 'ok  ' : 'FAIL', name, '->', t); };
check('real print, 31 Dec', [1, 0, 0, 1, 0, 0, 0, -1, -1], ['Lower the front right knob'], ['front left', 'whole bed']);
check('all far', Array(9).fill(1), ['whole bed closer'], ['knob']);
check('all close', Array(9).fill(-1), ['whole bed away'], ['knob']);
check('front far', [0, 0, 0, 0, 0, 0, 1, 1, 1], ['Raise the front left knob', 'Raise the front right knob'], ['whole bed']);
check('back far', [1, 1, 1, 0, 0, 0, 0, 0, 0], ['whole bed closer', 'Lower the front left', 'Lower the front right'], []);
check('all good', Array(9).fill(0), ['level'], ['knob']);
process.exitCode = bad ? 1 : 0;

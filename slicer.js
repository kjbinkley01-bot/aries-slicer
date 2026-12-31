/* Aries Slice engine: STL -> layers -> ordered toolpaths -> Marlin-style G-code.
   Plain JavaScript with Clipper (polygon offsets and booleans). Runs in a Web Worker, on a page, or in Node. */
(function (root, factory) {
  var CL = root && root.ClipperLib;
  if (!CL && typeof require === 'function') CL = require('./clipper.js');
  var api = factory(CL);
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AriesSlice = api;
})(typeof self !== 'undefined' ? self : this, function (CL) {
  'use strict';

  const SC = 1000; // Clipper integer units per mm (1 unit = 1 micron)
  const PT = CL.PolyType, CT = CL.ClipType, PF = CL.PolyFillType, JT = CL.JoinType, ET = CL.EndType;
  const NZ = PF.pftNonZero;

  // Path types, shared with the preview
  const T = { OUTER: 0, INNER: 1, SKIN: 2, INFILL: 3, SUPPORT: 4, ROOF: 5, ADHESION: 6, TRAVEL: 7 };
  const TYPE_NAMES = ['Outer wall', 'Inner wall', 'Top/bottom', 'Infill', 'Support', 'Support roof', 'Skirt/brim/raft', 'Travel'];
  // Cura-style ;TYPE: tags, so Aries Link (and other tools) can tell which feature is printing at any byte.
  const GCODE_TYPES = ['WALL-OUTER', 'WALL-INNER', 'SKIN', 'FILL', 'SUPPORT', 'SUPPORT-INTERFACE', 'SKIRT', 'TRAVEL'];

  // Voxelab Aries defaults. Machine values follow a working Cura setup for the Aries
  // (200 mm cube, origin at bed centre, Marlin flavour, 0.4 mm nozzle, 1.75 mm filament,
  // 5 mm retraction at 45 mm/s, 150 mm/s travel).
  const DEFAULTS = {
    bedX: 200, bedY: 200, bedZ: 200, origin: 'center', nozzle: 0.4, filament: 1.75,
    layerHeight: 0.2, firstLayerHeight: 0.24, lineWidth: 0.42, firstLayerWidth: 0.46,
    walls: 3, topLayers: 4, bottomLayers: 3, infill: 15, infillPattern: 'grid', seam: 'rear',
    nozzleTemp: 205, firstNozzleTemp: 210, bedTemp: 60, firstBedTemp: 60, fan: 100, fanFromLayer: 2,
    flow: 100, density: 1.24, spoolPrice: 20, spoolGrams: 1000,
    retract: 5, retractSpeed: 45, retractMin: 1.5, zHop: 0, retractLayerChange: true,
    firstSpeed: 20, outerSpeed: 30, innerSpeed: 45, skinSpeed: 40, infillSpeed: 55, supportSpeed: 50, travelSpeed: 150,
    minLayerTime: 8, minSpeed: 10,
    support: 'off', supportAngle: 55, supportDensity: 15, supportGapLayers: 1, supportGapXY: 0.7, supportRoofLayers: 2,
    adhesion: 'skirt', skirtDistance: 4, skirtLoops: 2, brimWidth: 6, raftMargin: 4, raftGap: 0.2,
    // The Aries homes, applies its own bed height and heats to the first M104/M140 before it runs the file, so none of
    // that is repeated here: homing again could lose the height it set. Notes after a ; are removed when saving.
    startGcode: [
      '; ---- Aries start v3 ----',
      'M140 S{bed}           ; bed temperature',
      'M104 S{nozzle}        ; nozzle temperature',
      'G90                   ; absolute positions',
      'M82                   ; absolute extrusion',
      'G1 Z5 F600            ; bring the bed up near the nozzle',
      'G1 X{left+10} Y{front+4} F4800',
      'G1 Z0.3 F600          ; and up to purge height',
      'G92 E0',
      'G1 E3 F150            ; refill what oozed out',
      'G1 X{left+110} Y{front+4} E13 F900 ; purge line along the front',
      'G1 X{left+110} Y{front+4.6} F900',
      'G1 X{left+20} Y{front+4.6} E21 F900',
      'G1 X{left+12} F4800   ; wipe the tip on the line',
      'G92 E0',
      '; ---- end of start ----'
    ].join('\n'),
    endGcode: [
      '; ---- end gcode ----',
      'G92 E0',
      'G1 E-2 F2700          ; pull filament back',
      'M104 S0',
      'M140 S0',
      'M107                  ; the printer lowers the bed and parks by itself'
    ].join('\n')
  };

  // Earlier defaults. The Aries skips every line that contains a ;, so most of these never ran and the purge line came out
  // 5 mm up. Browsers that saved them are moved to the current ones.
  const OLD_START = [
[
    '; ---- Aries start ----',
    'M140 S{bed}           ; heat bed',
    'M104 S{nozzle}        ; heat nozzle',
    'G90                   ; absolute positions',
    'M82                   ; absolute extrusion',
    'G28                   ; home all axes',
    'G1 Z5 F600',
    'M190 S{bed}           ; wait for bed',
    'M109 S{nozzle}        ; wait for nozzle',
    'G92 E0',
    'G1 X{left+10} Y{front+4} Z0.3 F4800 ; purge line along the front',
    'G1 X{left+110} Y{front+4} E10 F1200',
    'G1 X{left+110} Y{front+4.6} F1200',
    'G1 X{left+20} Y{front+4.6} E18 F1200',
    'G92 E0',
    'G1 Z1 F600',
    '; ---- end of start ----'
  ].join('\n'),
[
      '; ---- Aries start v2 ----',
      'M140 S{bed}           ; heat bed',
      'G90                   ; absolute positions',
      'M82                   ; absolute extrusion',
      'G28                   ; home all axes',
      'G1 Z5 F600',
      'M190 S{bed}           ; wait for bed',
      'G1 X{left+10} Y{front+4} F4800',
      'G1 Z0.3 F600          ; wait just above the bed so ooze sticks there instead of dangling',
      'M104 S{nozzle}        ; heat nozzle',
      'M109 S{nozzle}        ; wait for nozzle',
      'G92 E0',
      'G1 E3 F150            ; refill what oozed out',
      'G1 X{left+110} Y{front+4} E13 F900 ; purge line along the front',
      'G1 X{left+110} Y{front+4.6} F900',
      'G1 X{left+20} Y{front+4.6} E21 F900',
      'G1 X{left+12} F4800   ; wipe the tip on the line',
      'G92 E0',
      '; ---- end of start ----'
    ].join('\n')
  ];
  const OLD_END = [
      '; ---- Aries end ----',
      'G91                   ; relative moves',
      'G1 E-2 F2700          ; pull filament back',
      'G1 Z10 F600           ; lift',
      'G90',
      'G1 X{left+5} Y{back-5} F6000 ; park head, bring bed forward',
      'M104 S0',
      'M140 S0',
      'M107',
      'M84                   ; motors off'
    ].join('\n');

  /* ---------------- STL ---------------- */

  function parseSTL(buf) {
    const dv = new DataView(buf);
    if (buf.byteLength >= 84) {
      const n = dv.getUint32(80, true);
      if (84 + n * 50 === buf.byteLength) {
        const out = new Float32Array(n * 9);
        for (let i = 0; i < n; i++) {
          const o = 84 + i * 50 + 12;
          for (let k = 0; k < 9; k++) out[i * 9 + k] = dv.getFloat32(o + k * 4, true);
        }
        return out;
      }
    }
    const text = new TextDecoder().decode(new Uint8Array(buf));
    const re = /vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)/g;
    const v = []; let m;
    while ((m = re.exec(text))) v.push(+m[1], +m[2], +m[3]);
    if (!v.length || v.length % 9) throw new Error('This file is not a readable STL.');
    return new Float32Array(v);
  }

  function bounds(tris) {
    const min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
    for (let i = 0; i < tris.length; i += 3) for (let k = 0; k < 3; k++) {
      const v = tris[i + k]; if (v < min[k]) min[k] = v; if (v > max[k]) max[k] = v;
    }
    return { min, max, size: [max[0] - min[0], max[1] - min[1], max[2] - min[2]] };
  }

  /* ---------------- Clipper helpers ---------------- */

  function run(type, a, b, fill) {
    const c = new CL.Clipper();
    if (a.length) c.AddPaths(a, PT.ptSubject, true);
    if (b && b.length) c.AddPaths(b, PT.ptClip, true);
    const out = [];
    c.Execute(type, out, fill || NZ, fill || NZ);
    return out;
  }
  const union = (a, b) => (!a.length && !(b && b.length)) ? [] : run(CT.ctUnion, a, b || []);
  const diff = (a, b) => (!a.length ? [] : !b.length ? a : run(CT.ctDifference, a, b));
  const inter = (a, b) => (!a.length || !b.length ? [] : run(CT.ctIntersection, a, b));
  function offset(paths, mm, round) {
    if (!paths.length) return [];
    const co = new CL.ClipperOffset(2, 0.01 * SC);
    co.AddPaths(paths, round ? JT.jtRound : JT.jtMiter, ET.etClosedPolygon);
    const out = [];
    co.Execute(out, mm * SC);
    return out;
  }
  const opening = (paths, mm) => offset(offset(paths, -mm), mm); // removes slivers thinner than 2*mm
  const area = (p) => CL.Clipper.Area(p) / (SC * SC);
  function dropSmall(paths, mm2) { return paths.filter((p) => Math.abs(area(p)) >= mm2); }

  function clipLines(lines, region) {
    if (!lines.length || !region.length) return [];
    const c = new CL.Clipper();
    c.AddPaths(lines, PT.ptSubject, false);
    c.AddPaths(region, PT.ptClip, true);
    const tree = new CL.PolyTree();
    c.Execute(CT.ctIntersection, tree, NZ, NZ);
    return CL.Clipper.OpenPathsFromPolyTree(tree);
  }

  // Split a region into islands: [outer, ...holes] each.
  function islands(paths) {
    if (!paths.length) return [];
    const c = new CL.Clipper();
    c.AddPaths(paths, PT.ptSubject, true);
    const tree = new CL.PolyTree();
    c.Execute(CT.ctUnion, tree, NZ, NZ);
    const out = [];
    const walk = (node) => {
      for (const ch of node.Childs()) {
        if (ch.IsHole()) { walk(ch); continue; }
        const isl = [ch.Contour()];
        for (const h of ch.Childs()) { isl.push(h.Contour()); walk(h); }
        out.push(isl);
      }
    };
    walk(tree);
    return out;
  }

  /* ---------------- Mesh slicing ---------------- */

  function sliceMesh(tris, planes, prog) {
    const nt = (tris.length / 9) | 0;
    const keyMap = new Map(), V = [];
    const idx = new Uint32Array(nt * 3);
    for (let i = 0; i < nt * 3; i++) {
      const x = tris[i * 3], y = tris[i * 3 + 1], z = tris[i * 3 + 2];
      const k = Math.round(x * 2e3) + ',' + Math.round(y * 2e3) + ',' + Math.round(z * 2e3);
      let id = keyMap.get(k);
      if (id === undefined) { id = V.length / 3; keyMap.set(k, id); V.push(x, y, z); }
      idx[i] = id;
    }
    keyMap.clear();
    const nv = V.length / 3;
    const zmin = new Float64Array(nt), zmax = new Float64Array(nt);
    for (let t = 0; t < nt; t++) {
      const a = V[idx[t * 3] * 3 + 2], b = V[idx[t * 3 + 1] * 3 + 2], c = V[idx[t * 3 + 2] * 3 + 2];
      zmin[t] = Math.min(a, b, c); zmax[t] = Math.max(a, b, c);
    }
    const order = Array.from({ length: nt }, (_, i) => i).sort((a, b) => zmin[a] - zmin[b]);
    let ptr = 0, active = [];
    const result = [];
    const edgePt = (p, q, z, out) => {
      const pz = V[p * 3 + 2], qz = V[q * 3 + 2], t = (z - pz) / (qz - pz);
      out.push(V[p * 3] + (V[q * 3] - V[p * 3]) * t, V[p * 3 + 1] + (V[q * 3 + 1] - V[p * 3 + 1]) * t, p < q ? p * nv + q : q * nv + p);
    };
    for (let li = 0; li < planes.length; li++) {
      const z = planes[li];
      while (ptr < nt && zmin[order[ptr]] <= z) active.push(order[ptr++]);
      active = active.filter((t) => zmax[t] > z);
      const seg = []; // x0,y0,k0,x1,y1,k1 per segment
      const tmp = [];
      for (const t of active) {
        const a = idx[t * 3], b = idx[t * 3 + 1], c = idx[t * 3 + 2];
        const A = V[a * 3 + 2] > z, B = V[b * 3 + 2] > z, Cc = V[c * 3 + 2] > z;
        if (A === B && B === Cc) continue;
        tmp.length = 0;
        if (A !== B) edgePt(a, b, z, tmp);
        if (B !== Cc) edgePt(b, c, z, tmp);
        if (Cc !== A) edgePt(c, a, z, tmp);
        if (tmp.length !== 6) continue;
        // orient so the outward normal is on the right of travel
        const ux = V[b * 3] - V[a * 3], uy = V[b * 3 + 1] - V[a * 3 + 1], uz = V[b * 3 + 2] - V[a * 3 + 2];
        const vx = V[c * 3] - V[a * 3], vy = V[c * 3 + 1] - V[a * 3 + 1], vz = V[c * 3 + 2] - V[a * 3 + 2];
        const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz;
        const dx = tmp[3] - tmp[0], dy = tmp[4] - tmp[1];
        if (dy * nx - dx * ny >= 0) seg.push(tmp[0], tmp[1], tmp[2], tmp[3], tmp[4], tmp[5]);
        else seg.push(tmp[3], tmp[4], tmp[5], tmp[0], tmp[1], tmp[2]);
      }
      result.push(chain(seg));
      if (prog && (li & 15) === 0) prog(li / planes.length);
    }
    return result;
  }

  // Join segments into loops by shared edge keys. Direction is voted per loop so a few bad triangles don't flip it.
  function chain(seg) {
    const ns = seg.length / 6;
    const byKey = new Map();
    const add = (k, s) => { const l = byKey.get(k); if (l) l.push(s); else byKey.set(k, [s]); };
    for (let s = 0; s < ns; s++) { add(seg[s * 6 + 2], s); add(seg[s * 6 + 5], s); }
    const used = new Uint8Array(ns);
    const loops = [], open = [];
    for (let s0 = 0; s0 < ns; s0++) {
      if (used[s0]) continue;
      used[s0] = 1;
      const pts = [seg[s0 * 6], seg[s0 * 6 + 1]];
      let vote = 0, s = s0, fwd = true, closed = false;
      const startKey = seg[s0 * 6 + 2];
      for (let guard = 0; guard < ns + 2; guard++) {
        const o = s * 6;
        const ex = fwd ? seg[o + 3] : seg[o], ey = fwd ? seg[o + 4] : seg[o + 1], ek = fwd ? seg[o + 5] : seg[o + 2];
        const len = Math.hypot(seg[o + 3] - seg[o], seg[o + 4] - seg[o + 1]);
        vote += fwd ? len : -len;
        if (ek === startKey) { closed = true; break; }
        pts.push(ex, ey);
        const cand = byKey.get(ek);
        let next = -1;
        if (cand) for (const c of cand) if (!used[c]) { next = c; break; }
        if (next < 0) break;
        used[next] = 1;
        fwd = seg[next * 6 + 2] === ek;
        s = next;
      }
      if (closed) { if (pts.length >= 6) loops.push(vote >= 0 ? pts : reversePts(pts)); }
      else if (pts.length >= 4) open.push(vote >= 0 ? pts : reversePts(pts));
    }
    // repair open chains (non-manifold meshes): join ends that are close, close what's nearly closed
    const tol = 1.0;
    let changed = true;
    while (open.length && changed) {
      changed = false;
      for (let i = 0; i < open.length && !changed; i++) {
        const a = open[i], ax = a[a.length - 2], ay = a[a.length - 1];
        if (Math.hypot(ax - a[0], ay - a[1]) < tol && a.length >= 6) { loops.push(a); open.splice(i, 1); changed = true; break; }
        let best = -1, bd = tol, rev = false;
        for (let j = 0; j < open.length; j++) {
          if (j === i) continue;
          const b = open[j];
          const d1 = Math.hypot(b[0] - ax, b[1] - ay), d2 = Math.hypot(b[b.length - 2] - ax, b[b.length - 1] - ay);
          if (d1 < bd) { bd = d1; best = j; rev = false; }
          if (d2 < bd) { bd = d2; best = j; rev = true; }
        }
        if (best >= 0) {
          const b = rev ? reversePts(open[best]) : open[best];
          open[i] = a.concat(b);
          open.splice(best, 1);
          changed = true;
        }
      }
    }
    for (const a of open) if (a.length >= 6 && Math.hypot(a[a.length - 2] - a[0], a[a.length - 1] - a[1]) < 3) loops.push(a);
    return loops;
  }

  function reversePts(p) {
    const r = new Array(p.length);
    for (let i = 0, n = p.length / 2; i < n; i++) { r[i * 2] = p[(n - 1 - i) * 2]; r[i * 2 + 1] = p[(n - 1 - i) * 2 + 1]; }
    return r;
  }

  function loopsToRegion(loops) {
    let paths = loops.map((l) => {
      const p = [];
      for (let i = 0; i < l.length; i += 2) p.push({ X: Math.round(l[i] * SC), Y: Math.round(l[i + 1] * SC) });
      return p;
    });
    paths = CL.Clipper.CleanPolygons(paths, 0.012 * SC).filter((p) => p.length >= 3);
    if (!paths.length) return [];
    // A mesh with inverted normals gives clockwise outers: flip everything if the total is negative.
    let total = 0; for (const p of paths) total += CL.Clipper.Area(p);
    if (total < 0) for (const p of paths) p.reverse();
    let out = run(CT.ctUnion, paths, [], NZ);
    if (!out.length) out = run(CT.ctUnion, paths, [], PF.pftEvenOdd);
    return dropSmall(CL.Clipper.CleanPolygons(out, 0.012 * SC), 0.01);
  }

  /* ---------------- Fill patterns ---------------- */

  // Parallel lines at an angle, on a global phase so lines line up between layers.
  function hatch(region, deg, spacing, phase) {
    if (!region.length || spacing <= 0) return [];
    const a = (deg * Math.PI) / 180, ca = Math.cos(a), sa = Math.sin(a);
    let minU = Infinity, maxU = -Infinity, minV = Infinity, maxV = -Infinity;
    for (const p of region) for (const q of p) {
      const u = q.X * ca + q.Y * sa, v = -q.X * sa + q.Y * ca;
      if (u < minU) minU = u; if (u > maxU) maxU = u; if (v < minV) minV = v; if (v > maxV) maxV = v;
    }
    const sp = spacing * SC, ph = (phase || 0) * SC;
    const lines = [];
    let i = 0;
    for (let v = Math.ceil((minV - ph) / sp) * sp + ph; v <= maxV; v += sp, i++) {
      const u0 = minU - SC, u1 = maxU + SC;
      lines.push([{ X: Math.round(u0 * ca - v * sa), Y: Math.round(u0 * sa + v * ca) }, { X: Math.round(u1 * ca - v * sa), Y: Math.round(u1 * sa + v * ca) }]);
    }
    return clipLines(lines, region);
  }

  // Gyroid: sin x cos y + sin y cos z + sin z cos x = 0, solved per layer as two families of waves.
  const GYROID_K = 0.3918; // isoline length per unit area for period 2*pi (calibrated in tests)
  function gyroid(region, z, w, density) {
    if (!region.length || density <= 0) return [];
    const L = (2 * Math.PI * GYROID_K * w) / density; // period in mm
    const k = (2 * Math.PI) / L, zz = z * k, sz = Math.sin(zz), cz = Math.cos(zz);
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const p of region) for (const q of p) {
      if (q.X < minX) minX = q.X; if (q.X > maxX) maxX = q.X; if (q.Y < minY) minY = q.Y; if (q.Y > maxY) maxY = q.Y;
    }
    minX = (minX / SC) * k; maxX = (maxX / SC) * k; minY = (minY / SC) * k; maxY = (maxY / SC) * k;
    const swap = Math.abs(sz) > Math.abs(cz); // solve x(y) instead of y(x) where needed
    const a0 = swap ? minY : minX, a1 = swap ? maxY : maxX, b0 = swap ? minX : minY, b1 = swap ? maxX : maxY;
    const step = Math.PI / 6; // 12 points per period: within ~0.06 mm of the true curve
    const lines = [];
    const n0 = Math.floor((b0 - 2 * Math.PI) / (2 * Math.PI)), n1 = Math.ceil((b1 + 2 * Math.PI) / (2 * Math.PI));
    for (let sign = -1; sign <= 1; sign += 2) {
      for (let n = n0; n <= n1; n++) {
        const line = [];
        for (let a = a0 - step; a <= a1 + step; a += step) {
          let phi, v, b;
          if (!swap) { // y(x): sin x cos y + cos z sin y = -sin z cos x
            const A = Math.sin(a), B = cz, R = Math.hypot(A, B);
            phi = Math.atan2(B, A); v = (-sz * Math.cos(a)) / R;
          } else { // x(y): sin z cos x + cos y sin x = -sin y cos z
            const A = sz, B = Math.cos(a), R = Math.hypot(A, B);
            phi = Math.atan2(B, A); if (A < 0 && phi < 0) phi += 2 * Math.PI;
            v = (-Math.sin(a) * cz) / R;
          }
          b = phi + sign * Math.acos(Math.max(-1, Math.min(1, v))) + 2 * Math.PI * n;
          const x = swap ? b : a, y = swap ? a : b;
          line.push({ X: Math.round((x / k) * SC), Y: Math.round((y / k) * SC) });
        }
        lines.push(line);
      }
    }
    return clipLines(lines, region);
  }

  function sparseFill(region, s, li, z) {
    const d = Math.min(1, Math.max(0, s.infill / 100));
    if (d <= 0 || !region.length) return [];
    const w = s.lineWidth;
    switch (s.infillPattern) {
      case 'lines': return hatch(region, li % 2 ? 135 : 45, w / d, 0);
      case 'gyroid': return gyroid(region, z, w, d);
      case 'triangles': return [0, 60, 120].flatMap((a) => hatch(region, a, (3 * w) / d, 0));
      default: return hatch(region, 45, (2 * w) / d, 0).concat(hatch(region, 135, (2 * w) / d, 0));
    }
  }

  /* ---------------- Ordering ---------------- */

  const toFlat = (path) => { const f = new Array(path.length * 2); for (let i = 0; i < path.length; i++) { f[i * 2] = path[i].X / SC; f[i * 2 + 1] = path[i].Y / SC; } return f; };

  // Start a closed loop at the seam point.
  function seamLoop(flat, s, pos) {
    const n = flat.length / 2;
    let best = 0, bv = -Infinity;
    for (let i = 0; i < n; i++) {
      const x = flat[i * 2], y = flat[i * 2 + 1];
      const v = s.seam === 'rear' ? y - Math.abs(x - pos[0]) * 0.02 : -Math.hypot(x - pos[0], y - pos[1]);
      if (v > bv) { bv = v; best = i; }
    }
    const out = new Array(flat.length);
    for (let i = 0; i < n; i++) { out[i * 2] = flat[((i + best) % n) * 2]; out[i * 2 + 1] = flat[((i + best) % n) * 2 + 1]; }
    return out;
  }

  // Greedy nearest-endpoint ordering of open polylines, with a grid so big layers stay fast.
  function orderLines(lines, pos) {
    const n = lines.length;
    if (n <= 1) return lines.slice();
    const cell = 5, grid = new Map();
    const key = (x, y) => (Math.floor(x / cell) + 4096) * 8192 + (Math.floor(y / cell) + 4096);
    const put = (x, y, v) => { const k = key(x, y); const l = grid.get(k); if (l) l.push(v); else grid.set(k, [v]); };
    for (let i = 0; i < n; i++) { const l = lines[i]; put(l[0], l[1], i * 2); put(l[l.length - 2], l[l.length - 1], i * 2 + 1); }
    const used = new Uint8Array(n), out = [];
    let px = pos[0], py = pos[1];
    for (let c = 0; c < n; c++) {
      let best = -1, bd = Infinity;
      const cx = Math.floor(px / cell), cy = Math.floor(py / cell);
      for (let r = 0; r < 200; r++) {
        for (let gx = cx - r; gx <= cx + r; gx++) for (let gy = cy - r; gy <= cy + r; gy++) {
          if (r && gx !== cx - r && gx !== cx + r && gy !== cy - r && gy !== cy + r) continue;
          const l = grid.get((gx + 4096) * 8192 + (gy + 4096));
          if (!l) continue;
          for (const v of l) {
            const i = v >> 1; if (used[i]) continue;
            const L = lines[i], e = v & 1;
            const d = Math.hypot((e ? L[L.length - 2] : L[0]) - px, (e ? L[L.length - 1] : L[1]) - py);
            if (d < bd) { bd = d; best = v; }
          }
        }
        if (best >= 0 && bd <= r * cell) break;
      }
      if (best < 0) { for (let i = 0; i < n; i++) if (!used[i]) { best = i * 2; break; } }
      const i = best >> 1; used[i] = 1;
      const L = (best & 1) ? reversePts(lines[i]) : lines[i];
      out.push(L); px = L[L.length - 2]; py = L[L.length - 1];
    }
    return out;
  }

  /* ---------------- The slicer ---------------- */

  function slice(tris, settings, onProgress) {
    const s = Object.assign({}, DEFAULTS, settings || {});
    const prog = onProgress || (() => {});
    const t0 = Date.now();
    const b = bounds(tris);
    if (!isFinite(b.min[0])) throw new Error('The model is empty.');
    const w = s.lineWidth, h = s.layerHeight, h0 = s.firstLayerHeight;
    const H = b.size[2];
    const zl = [{ top: h0, h: h0 }];
    while (zl[zl.length - 1].top + h <= H + h * 0.5) zl.push({ top: +(zl[zl.length - 1].top + h).toFixed(4), h });
    const planes = zl.map((l, i) => b.min[2] + Math.min(H - 1e-4, l.top - l.h / 2) + (i === 0 ? 0 : 0));
    prog('Slicing the mesh', 0);
    const loops = sliceMesh(tris, planes, (p) => prog('Slicing the mesh', p * 0.25));
    const NL = zl.length;
    const outline = loops.map(loopsToRegion);
    const wallsIn = [];
    const inner = new Array(NL);
    for (let i = 0; i < NL; i++) {
      const lw = i === 0 ? s.firstLayerWidth : w;
      inner[i] = s.walls > 0 ? offset(outline[i], -(lw / 2 + (s.walls - 1) * w + w / 2)) : outline[i];
      if ((i & 15) === 0) prog('Walls', 0.25 + (i / NL) * 0.1);
    }

    // top and bottom skins
    const solid = new Array(NL), sparse = new Array(NL);
    for (let i = 0; i < NL; i++) {
      let above = null;
      for (let j = i + 1; j <= i + s.topLayers; j++) {
        if (j >= NL) { above = []; break; }
        above = above === null ? outline[j] : inter(above, outline[j]);
        if (!above.length) break;
      }
      let below = null;
      for (let j = i - 1; j >= i - s.bottomLayers; j--) {
        if (j < 0) { below = []; break; }
        below = below === null ? outline[j] : inter(below, outline[j]);
        if (!below.length) break;
      }
      let sol;
      if (s.infill >= 100) sol = inner[i];
      else {
        const top = s.topLayers > 0 ? diff(inner[i], above || []) : [];
        const bot = s.bottomLayers > 0 ? diff(inner[i], below || []) : [];
        sol = union(top, bot);
        sol = inter(offset(opening(sol, w * 0.4), w * 0.6), inner[i]); // drop slivers, overlap a bit so skins anchor
      }
      solid[i] = dropSmall(sol, w * w * 2);
      sparse[i] = diff(inner[i], solid[i]);
      if ((i & 15) === 0) prog('Top and bottom skins', 0.35 + (i / NL) * 0.15);
    }

    // supports
    const support = new Array(NL).fill(null).map(() => []), roof = new Array(NL).fill(null).map(() => []);
    if (s.support !== 'off' && NL > 2) {
      const allow = h * Math.tan((s.supportAngle * Math.PI) / 180);
      const over = new Array(NL).fill(null).map(() => []);
      for (let i = 1; i < NL; i++) over[i] = dropSmall(diff(outline[i], offset(outline[i - 1], allow)), 0.02); // thin rings add up over layers; cleaned after merging
      const g = Math.max(0, s.supportGapLayers | 0);
      let acc = [];
      const cum = []; // union of everything at or below each layer (for "touching plate" mode)
      if (s.support === 'plate') { let c = []; for (let i = 0; i < NL; i++) { c = CL.Clipper.CleanPolygons(union(c, outline[i]), 0.05 * SC); cum.push(c); } }
      for (let j = NL - 1; j >= 0; j--) {
        const src = j + 1 + g;
        if (src < NL && over[src].length) acc = CL.Clipper.CleanPolygons(union(acc, offset(over[src], w * 0.5)), 0.05 * SC);
        if (!acc.length) continue;
        if (s.support === 'everywhere') acc = diff(acc, outline[j]);
        let sup = diff(acc, offset(outline[j], s.supportGapXY, true));
        if (s.support === 'everywhere') for (let k = 1; k <= g; k++) if (j - k >= 0) sup = diff(sup, outline[j - k]);
        if (s.support === 'plate' && j > 0) sup = diff(sup, offset(cum[j - 1], s.supportGapXY, true));
        sup = dropSmall(opening(sup, w * 0.6), 1.5);
        support[j] = sup;
        if (sup.length && s.supportRoofLayers > 0) {
          let up = [];
          for (let k = j + 1 + g; k <= j + g + s.supportRoofLayers && k < NL; k++) up = union(up, outline[k]);
          roof[j] = dropSmall(inter(sup, up), 1.0);
          if (roof[j].length) support[j] = dropSmall(diff(sup, roof[j]), 1.0);
        }
        if ((j & 15) === 0) prog('Supports', 0.5 + ((NL - j) / NL) * 0.15);
      }
    }

    // raft lifts the model
    const raft = [];
    let zOff = 0;
    if (s.adhesion === 'raft') {
      const base = offset(union(outline[0], union(support[0], roof[0])), s.raftMargin, true);
      const R = [
        { h: 0.3, w: Math.max(w, s.nozzle * 1.8), sp: 2.0, ang: 0 },
        { h: 0.25, w: w, sp: w * 1.6, ang: 90 },
        { h: 0.2, w: w, sp: w, ang: 0 },
        { h: 0.2, w: w, sp: w, ang: 90 }
      ];
      let z = 0;
      for (const r of R) { z += r.h; raft.push(Object.assign({ region: base, z }, r)); }
      zOff = z + s.raftGap;
    }

    // build ordered toolpaths per layer
    const layers = [];
    let pos = [s.bedX / 2, s.bedY / 2];
    const push = (L, t, flat, closed, lw) => { if (flat.length >= 4) L.paths.push({ t, pts: flat, closed, w: lw }); };

    for (const r of raft) {
      const L = { z: r.z, h: r.h, paths: [], outline: r.region, raft: true };
      const loop = offset(r.region, -r.w / 2);
      for (const p of loop) { const f = seamLoop(toFlat(p), s, pos); push(L, T.ADHESION, f, true, r.w); pos = [f[0], f[1]]; }
      for (const l of orderLines(hatch(offset(r.region, -r.w * 0.9), r.ang, r.sp, 0).map(toFlat), pos)) { push(L, T.ADHESION, l, false, r.w); pos = [l[l.length - 2], l[l.length - 1]]; }
      layers.push(L);
    }

    for (let i = 0; i < NL; i++) {
      const lw0 = i === 0 ? s.firstLayerWidth : w;
      const L = { z: +(zl[i].top + zOff).toFixed(4), h: zl[i].h, paths: [], outline: outline[i], index: i };

      if (i === 0 && (s.adhesion === 'skirt' || s.adhesion === 'brim')) {
        const base = union(outline[0], union(support[0], roof[0]));
        if (s.adhesion === 'skirt') {
          const hull = offset(offset(base, s.skirtDistance + 6, true), -6, true);
          for (let k = s.skirtLoops - 1; k >= 0; k--) {
            for (const p of offset(hull, k * lw0, true)) { const f = seamLoop(toFlat(p), s, pos); push(L, T.ADHESION, f, true, lw0); pos = [f[0], f[1]]; }
          }
        } else {
          const outers = base.filter((p) => CL.Clipper.Orientation(p));
          const n = Math.max(1, Math.round(s.brimWidth / lw0));
          for (let k = n - 1; k >= 0; k--) {
            for (const p of offset(outers, lw0 / 2 + k * lw0)) { const f = seamLoop(toFlat(p), s, pos); push(L, T.ADHESION, f, true, lw0); pos = [f[0], f[1]]; }
          }
        }
      }

      // islands nearest-first
      const isl = islands(outline[i]);
      const centers = isl.map((I) => { const bb = CL.Clipper.GetBounds([I[0]]); return [(bb.left + bb.right) / 2 / SC, (bb.top + bb.bottom) / 2 / SC]; });
      const done = new Uint8Array(isl.length);
      for (let c = 0; c < isl.length; c++) {
        let bi = -1, bd = Infinity;
        for (let k = 0; k < isl.length; k++) if (!done[k]) { const d = Math.hypot(centers[k][0] - pos[0], centers[k][1] - pos[1]); if (d < bd) { bd = d; bi = k; } }
        done[bi] = 1;
        const I = isl[bi];
        // walls, innermost first, outer wall last
        const rings = [];
        for (let k = 0; k < s.walls; k++) {
          const r = offset(I, -(lw0 / 2 + k * w));
          if (!r.length) break;
          rings.push(r);
        }
        for (let k = rings.length - 1; k >= 0; k--) {
          for (const p of rings[k]) { const f = seamLoop(toFlat(p), s, pos); push(L, k === 0 ? T.OUTER : T.INNER, f, true, k === 0 ? lw0 : w); pos = [f[0], f[1]]; }
        }
        const innerI = s.walls > 0 ? offset(I, -(lw0 / 2 + (s.walls - 1) * w + w / 2)) : I;
        if (!innerI.length) continue;
        const sol = inter(solid[i], innerI);
        if (sol.length) {
          const ang = i === 0 ? 45 : (i % 2 ? 135 : 45);
          const lines = hatch(offset(sol, -(w * 0.5 - w * 0.15)), ang, i === 0 ? lw0 : w, 0).map(toFlat);
          for (const l of orderLines(lines, pos)) { push(L, T.SKIN, l, false, i === 0 ? lw0 : w); pos = [l[l.length - 2], l[l.length - 1]]; }
        }
        const sp = inter(sparse[i], innerI);
        if (sp.length) {
          const lines = sparseFill(offset(sp, -(w * 0.5 - w * 0.25)), s, i, L.z).map(toFlat).filter((l) => Math.hypot(l[0] - l[l.length - 2], l[1] - l[l.length - 1]) > w * 0.8 || l.length > 4);
          for (const l of orderLines(lines, pos)) { push(L, T.INFILL, l, false, w); pos = [l[l.length - 2], l[l.length - 1]]; }
        }
      }

      // support after the model on each layer
      if (support[i].length) {
        const lines = hatch(offset(support[i], -w / 2), 0, w / Math.max(0.05, s.supportDensity / 100), 0).map(toFlat);
        for (const l of orderLines(lines, pos)) { push(L, T.SUPPORT, l, false, w); pos = [l[l.length - 2], l[l.length - 1]]; }
      }
      if (roof[i].length) {
        const lines = hatch(offset(roof[i], -w / 2), i % 2 ? 90 : 0, w / 0.75, 0).map(toFlat);
        for (const l of orderLines(lines, pos)) { push(L, T.ROOF, l, false, w); pos = [l[l.length - 2], l[l.length - 1]]; }
      }
      layers.push(L);
      if ((i & 7) === 0) prog('Toolpaths', 0.65 + (i / NL) * 0.3);
    }
    prog('Toolpaths', 1);
    return { settings: s, layers, bounds: b, ms: Date.now() - t0, modelLayers: NL };
  }

  /* ---------------- G-code ---------------- */

  // The Aries ignores a whole line if it contains a ; anywhere, so notes can't share a line with a command.
  function dropNotes(code) {
    return code.split(/\r?\n/).map((l) => (/^\s*;/.test(l) ? l.trim() : l.replace(/\s*;.*$/, '').trim())).filter(Boolean).join('\n');
  }

  function fill(tpl, vars) {
    return tpl.replace(/\{\s*([a-zA-Z]+)\s*(?:([+-])\s*([0-9.]+))?\s*\}/g, (m, k, op, n) => {
      if (!(k in vars)) return m;
      let v = vars[k];
      if (op) v = op === '+' ? v + +n : v - +n;
      return String(+(+v).toFixed(3));
    });
  }

  // Grid of the layer's outline edges, to tell whether a travel crosses a wall (then retract) or stays inside.
  function edgeGrid(outline) {
    const cell = 3, segs = [], grid = new Map();
    for (const p of outline) for (let i = 0; i < p.length; i++) {
      const a = p[i], b = p[(i + 1) % p.length];
      const id = segs.length / 4;
      segs.push(a.X / SC, a.Y / SC, b.X / SC, b.Y / SC);
      const x0 = Math.floor(Math.min(a.X, b.X) / SC / cell), x1 = Math.floor(Math.max(a.X, b.X) / SC / cell);
      const y0 = Math.floor(Math.min(a.Y, b.Y) / SC / cell), y1 = Math.floor(Math.max(a.Y, b.Y) / SC / cell);
      for (let x = x0; x <= x1; x++) for (let y = y0; y <= y1; y++) { const k = x * 100003 + y; const l = grid.get(k); if (l) l.push(id); else grid.set(k, [id]); }
    }
    const stamp = new Uint32Array(segs.length / 4); let tick = 0;
    return function crosses(ax, ay, bx, by) {
      tick++;
      if (Math.hypot(bx - ax, by - ay) > 40) return true;
      const x0 = Math.floor(Math.min(ax, bx) / cell), x1 = Math.floor(Math.max(ax, bx) / cell);
      const y0 = Math.floor(Math.min(ay, by) / cell), y1 = Math.floor(Math.max(ay, by) / cell);
      for (let x = x0; x <= x1; x++) for (let y = y0; y <= y1; y++) {
        const l = grid.get(x * 100003 + y); if (!l) continue;
        for (const id of l) {
          if (stamp[id] === tick) continue; stamp[id] = tick;
          const cx = segs[id * 4], cy = segs[id * 4 + 1], dx = segs[id * 4 + 2], dy = segs[id * 4 + 3];
          const d1 = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax), d2 = (bx - ax) * (dy - ay) - (by - ay) * (dx - ax);
          const d3 = (dx - cx) * (ay - cy) - (dy - cy) * (ax - cx), d4 = (dx - cx) * (by - cy) - (dy - cy) * (bx - cx);
          if (((d1 > 0) !== (d2 > 0)) && ((d3 > 0) !== (d4 > 0))) return true;
        }
      }
      return false;
    };
  }

  function toGcode(res, meta) {
    const s = res.settings;
    const ox = s.origin === 'center' ? -s.bedX / 2 : 0, oy = s.origin === 'center' ? -s.bedY / 2 : 0;
    const fArea = Math.PI * (s.filament / 2) ** 2, flow = s.flow / 100;
    const f3 = (v) => (Math.round(v * 1000) / 1000).toString();
    const f5 = (v) => (Math.round(v * 100000) / 100000).toString();
    const speedFor = (t, li) => {
      if (li === 0 && t !== T.TRAVEL) return s.firstSpeed;
      return [s.outerSpeed, s.innerSpeed, s.skinSpeed, s.infillSpeed, s.supportSpeed, s.supportSpeed * 0.8, s.firstSpeed * 1.5, s.travelSpeed][t];
    };
    const body = [];
    let E = 0, x = NaN, y = NaN, z = 0, retracted = false, totalTime = 0, fanOn = false;
    const typeTime = new Float64Array(8), typeLen = new Float64Array(8);
    const travelF = s.travelSpeed * 60;
    const retractT = s.retract > 0 ? (2 * s.retract) / s.retractSpeed : 0;
    let maxZ = 0, minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    const nModel0 = res.layers.findIndex((l) => !l.raft);

    res.layers.forEach((L, li) => {
      const modelIdx = L.raft ? -1 : li - nModel0; // 0 = first model layer
      const first = li === 0;
      // layer time for minimum-layer-time slowdown
      let ext = 0, trv = 0, px = x, py = y;
      for (const p of L.paths) {
        const sp = speedFor(p.t, first ? 0 : 1);
        let len = 0; for (let k = 2; k < p.pts.length; k += 2) len += Math.hypot(p.pts[k] - p.pts[k - 2], p.pts[k + 1] - p.pts[k - 1]);
        if (p.closed) len += Math.hypot(p.pts[0] - p.pts[p.pts.length - 2], p.pts[1] - p.pts[p.pts.length - 1]);
        ext += len / sp;
        if (isFinite(px)) trv += Math.hypot(p.pts[0] - px, p.pts[1] - py) / s.travelSpeed;
        px = p.closed ? p.pts[0] : p.pts[p.pts.length - 2]; py = p.closed ? p.pts[1] : p.pts[p.pts.length - 1];
      }
      const slow = !first && s.minLayerTime > 0 && ext + trv < s.minLayerTime && ext > 0 ? Math.max(1, (s.minLayerTime - trv) / ext) : 1;

      body.push(`;LAYER:${li}`, `;Z:${f3(L.z)}`);
      if (L.raft && li === 0) body.push('M107');
      if (!L.raft && modelIdx === s.fanFromLayer - 1 && s.fan > 0) { body.push(`M106 S${Math.round((255 * s.fan) / 100)}`); fanOn = true; }
      if (!L.raft && modelIdx === 1) {
        if (s.nozzleTemp !== s.firstNozzleTemp) body.push(`M104 S${s.nozzleTemp}`);
        if (s.bedTemp !== s.firstBedTemp) body.push(`M140 S${s.bedTemp}`);
      }
      const crosses = edgeGrid(L.outline || []);
      if (!first && s.retractLayerChange && !retracted && s.retract > 0) { E -= s.retract; body.push(`G1 E${f5(E)} F${s.retractSpeed * 60}`); retracted = true; totalTime += retractT / 2; }
      body.push(`G0 Z${f3(L.z + (s.zHop > 0 && retracted ? s.zHop : 0))} F${Math.min(600, travelF)}`);
      totalTime += Math.abs(L.z - z) / 10; z = L.z; maxZ = Math.max(maxZ, z);
      let hopped = s.zHop > 0 && retracted;
      let curType = -1;

      for (const p of L.paths) {
        const pts = p.pts, n = pts.length / 2;
        const sx = pts[0], sy = pts[1];
        const td = isFinite(x) ? Math.hypot(sx - x, sy - y) : Infinity;
        if (td > 0.01) {
          const needRetract = s.retract > 0 && td >= s.retractMin && (!isFinite(x) || crosses(x, y, sx, sy) || p.t === T.SUPPORT || p.t === T.ROOF || p.t === T.ADHESION);
          if (needRetract && !retracted) { E -= s.retract; body.push(`G1 E${f5(E)} F${s.retractSpeed * 60}`); retracted = true; totalTime += retractT / 2; }
          if (retracted && s.zHop > 0 && !hopped) { body.push(`G0 Z${f3(z + s.zHop)} F600`); hopped = true; }
          body.push(`G0 X${f3(sx + ox)} Y${f3(sy + oy)} F${travelF}`);
          if (isFinite(td)) { totalTime += td / s.travelSpeed; typeTime[T.TRAVEL] += td / s.travelSpeed; typeLen[T.TRAVEL] += td; }
        }
        if (hopped) { body.push(`G0 Z${f3(z)} F600`); hopped = false; }
        if (retracted) { E += s.retract; body.push(`G1 E${f5(E)} F${s.retractSpeed * 60}`); retracted = false; totalTime += retractT / 2; }
        x = sx; y = sy;
        if (p.t !== curType) { body.push(`;TYPE:${GCODE_TYPES[p.t]}`); curType = p.t; }
        let sp = speedFor(p.t, first ? 0 : 1);
        if (slow > 1) sp = Math.max(s.minSpeed, sp / slow);
        const eMM = (p.w * L.h * flow) / fArea;
        body.push(`G1 F${Math.round(sp * 60)}`);
        const m = p.closed ? n + 1 : n;
        for (let k = 1; k < m; k++) {
          const nx = pts[(k % n) * 2], ny = pts[(k % n) * 2 + 1];
          const d = Math.hypot(nx - x, ny - y);
          if (d < 0.005) continue;
          E += d * eMM;
          body.push(`G1 X${f3(nx + ox)} Y${f3(ny + oy)} E${f5(E)}`);
          totalTime += d / sp; typeTime[p.t] += d / sp; typeLen[p.t] += d;
          x = nx; y = ny;
          if (nx < minX) minX = nx; if (nx > maxX) maxX = nx; if (ny < minY) minY = ny; if (ny > maxY) maxY = ny;
        }
      }
      body.push(`;TIME_ELAPSED:${Math.round(totalTime * 1.12 + 120)}`);
    });
    if (fanOn) body.push('M107');

    const filamentMM = E + (retracted ? s.retract : 0);
    const grams = (filamentMM * fArea * s.density) / 1000;
    const time = totalTime * 1.12 + 120; // acceleration and heat-up allowance
    const vars = { bed: s.firstBedTemp, nozzle: s.firstNozzleTemp, left: ox, right: ox + s.bedX, front: oy, back: oy + s.bedY, top: s.bedZ, maxz: maxZ };
    const header = [
      ';FLAVOR:Marlin',
      `;TIME:${Math.round(time)}`,
      `;Filament used: ${(filamentMM / 1000).toFixed(3)}m`,
      `;Filament weight: ${grams.toFixed(1)}g`,
      `;Layer height: ${s.layerHeight}`,
      `;MINX:${f3(minX + ox)}`, `;MINY:${f3(minY + oy)}`, `;MINZ:${f3(s.firstLayerHeight)}`,
      `;MAXX:${f3(maxX + ox)}`, `;MAXY:${f3(maxY + oy)}`, `;MAXZ:${f3(maxZ)}`,
      `;Generated by Aries Slice for Voxelab Aries${meta && meta.name ? ' - ' + String(meta.name).replace(/[\r\n]/g, ' ') : ''}`,
      `;Settings: ${s.layerHeight}mm layers, ${s.walls} walls, ${s.infill}% ${s.infillPattern}, support ${s.support}, ${s.adhesion}, ${s.firstNozzleTemp}/${s.nozzleTemp}C nozzle, ${s.bedTemp}C bed`,
      dropNotes(fill(s.startGcode, vars)),
      'G92 E0',
      'G90', 'M82'
    ];
    const footer = [`;TIME_ELAPSED:${Math.round(time)}`, dropNotes(fill(s.endGcode, vars)), ';End of Gcode'];
    const text = header.join('\n') + '\n' + body.join('\n') + '\n' + footer.join('\n') + '\n';
    return {
      text,
      stats: {
        time, filamentMM, grams, cost: (grams / s.spoolGrams) * s.spoolPrice,
        layers: res.layers.length, maxZ,
        min: [minX + ox, minY + oy], max: [maxX + ox, maxY + oy],
        typeTime: Array.from(typeTime), typeLen: Array.from(typeLen)
      }
    };
  }

  // Compact preview buffers: per layer, segments (x0,y0,x1,y1) and a type per segment, plus travel moves.
  function preview(res) {
    const out = [];
    let lx = NaN, ly = NaN;
    for (const L of res.layers) {
      let n = 0, tn = 0;
      for (const p of L.paths) n += p.pts.length / 2 - 1 + (p.closed ? 1 : 0);
      const seg = new Float32Array(n * 4), typ = new Uint8Array(n), wid = new Float32Array(n);
      const trav = new Float32Array(L.paths.length * 4);
      let o = 0;
      for (const p of L.paths) {
        const pts = p.pts, m = pts.length / 2, cnt = p.closed ? m : m - 1;
        if (isFinite(lx)) { trav.set([lx, ly, pts[0], pts[1]], tn * 4); tn++; }
        for (let k = 0; k < cnt; k++) {
          const a = k, b2 = (k + 1) % m;
          seg[o * 4] = pts[a * 2]; seg[o * 4 + 1] = pts[a * 2 + 1]; seg[o * 4 + 2] = pts[b2 * 2]; seg[o * 4 + 3] = pts[b2 * 2 + 1];
          typ[o] = p.t; wid[o] = p.w; o++;
        }
        lx = p.closed ? pts[0] : pts[pts.length - 2]; ly = p.closed ? pts[1] : pts[pts.length - 1];
      }
      out.push({ z: L.z, h: L.h, seg, typ, wid, trav: trav.slice(0, tn * 4) });
    }
    return out;
  }

  // Five thin squares (corners and centre) to check bed level and the origin. Returns triangles.
  function bedTestMesh(s) {
    const S2 = Object.assign({}, DEFAULTS, s || {});
    const size = 30, m = 15, t = S2.firstLayerHeight;
    const cx = [m + size / 2, S2.bedX - m - size / 2, S2.bedX / 2], cy = [m + size / 2, S2.bedY - m - size / 2, S2.bedY / 2];
    const spots = [[cx[0], cy[0]], [cx[1], cy[0]], [cx[0], cy[1]], [cx[1], cy[1]], [cx[2], cy[2]]];
    const tris = [];
    for (const [x, y] of spots) tris.push(...box(x - size / 2, y - size / 2, 0, x + size / 2, y + size / 2, t));
    return new Float32Array(tris);
  }
  function box(x0, y0, z0, x1, y1, z1) {
    const v = [[x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0], [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]];
    const f = [[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4], [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]];
    const out = [];
    for (const [a, b, c] of f) out.push(...v[a], ...v[b], ...v[c]);
    return out;
  }

  // Level check: nine thin pads on a 3 x 3 grid (bed-centre coordinates -70, 0, +70), one per leveling point.
  // Ordered as seen from the front of the printer: back row first, left to right.
  const LEVEL_POINTS = [70, 0, -70].flatMap((y) => [-70, 0, 70].map((x) => [x, y]));
  function levelTestMesh(s) {
    const S2 = Object.assign({}, DEFAULTS, s || {});
    const size = 25, t = S2.firstLayerHeight, tris = [];
    for (const [x, y] of LEVEL_POINTS) {
      const cx = x + S2.bedX / 2, cy = y + S2.bedY / 2;
      tris.push(...box(cx - size / 2, cy - size / 2, 0, cx + size / 2, cy + size / 2, t));
    }
    return new Float32Array(tris);
  }

  return { DEFAULTS, OLD_START, OLD_END, T, TYPE_NAMES, GCODE_TYPES, LEVEL_POINTS, levelTestMesh, parseSTL, bounds, slice, toGcode, preview, bedTestMesh, box, _gyroid: gyroid, _SC: SC };
});

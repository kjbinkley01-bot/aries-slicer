/* Aries Slice worker: slices off the main thread so the page stays responsive. */
importScripts('clipper.js', 'slicer.js');

self.onmessage = (e) => {
  const { id, tris, settings, name } = e.data;
  try {
    let lastP = -1;
    const res = AriesSlice.slice(tris, settings, (stage, p) => {
      const q = Math.round(p * 100);
      if (q !== lastP) { lastP = q; self.postMessage({ id, type: 'progress', stage, p }); }
    });
    self.postMessage({ id, type: 'progress', stage: 'Writing G-code', p: 0.97 });
    const g = AriesSlice.toGcode(res, { name });
    const bytes = new TextEncoder().encode(g.text);
    const pv = AriesSlice.preview(res);
    const transfer = [bytes.buffer];
    for (const l of pv) transfer.push(l.seg.buffer, l.typ.buffer, l.wid.buffer, l.trav.buffer);
    self.postMessage({ id, type: 'done', bytes, stats: g.stats, preview: pv, ms: res.ms, modelLayers: res.modelLayers }, transfer);
  } catch (err) {
    self.postMessage({ id, type: 'error', message: String((err && err.message) || err) });
  }
};

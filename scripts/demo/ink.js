// Variable-width ink ribbons for the demo: a pressure-sensitive outline around a stroke centerline,
// drawn up to any fraction of its length so playback can grow it point by point.
(function () {
  function cut(pts, frac) {
    if (frac >= 1 || pts.length < 2) return pts.slice();
    const L = [0];
    for (let i = 1; i < pts.length; i++) L.push(L[i - 1] + Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]));
    const target = L[L.length - 1] * Math.max(0, frac);
    const out = [pts[0]];
    for (let i = 1; i < pts.length; i++) {
      if (L[i] <= target) { out.push(pts[i]); continue; }
      const seg = L[i] - L[i - 1] || 1, t = (target - L[i - 1]) / seg;
      const a = pts[i - 1], b = pts[i];
      out.push([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, (a[2] ?? 0.5) + ((b[2] ?? 0.5) - (a[2] ?? 0.5)) * t]);
      break;
    }
    return out;
  }
  function f(n) { return Math.round(n * 100) / 100; }
  // size: nominal width in px at pressure 0.5
  function ribbon(pts, size, frac = 1, opts = {}) {
    const p = cut(pts, frac);
    if (p.length === 0) return "";
    const thin = opts.thin ?? 0.42, gain = opts.gain ?? 1.15;
    const w = p.map(q => size * (thin + gain * (q[2] ?? 0.5)) / (thin + gain * 0.5));
    if (p.length === 1 || (p.length === 2 && Math.hypot(p[1][0] - p[0][0], p[1][1] - p[0][1]) < 0.3)) {
      const r = w[0] / 2;
      return `M${f(p[0][0] - r)},${f(p[0][1])}a${f(r)},${f(r)} 0 1,0 ${f(2 * r)},0a${f(r)},${f(r)} 0 1,0 ${f(-2 * r)},0Z`;
    }
    const left = [], right = [];
    for (let i = 0; i < p.length; i++) {
      const a = p[Math.max(0, i - 1)], b = p[Math.min(p.length - 1, i + 1)];
      let dx = b[0] - a[0], dy = b[1] - a[1];
      const l = Math.hypot(dx, dy) || 1; dx /= l; dy /= l;
      const h = w[i] / 2;
      left.push([p[i][0] - dy * h, p[i][1] + dx * h]);
      right.push([p[i][0] + dy * h, p[i][1] - dx * h]);
    }
    const n = p.length - 1, re = w[n] / 2, rs = w[0] / 2;
    let d = `M${f(left[0][0])},${f(left[0][1])}`;
    for (let i = 1; i <= n; i++) {
      const m = i < n ? [(left[i][0] + left[i + 1][0]) / 2, (left[i][1] + left[i + 1][1]) / 2] : left[i];
      d += `Q${f(left[i][0])},${f(left[i][1])} ${f(m[0])},${f(m[1])}`;
    }
    d += `A${f(re)},${f(re)} 0 0,1 ${f(right[n][0])},${f(right[n][1])}`;
    for (let i = n - 1; i >= 0; i--) {
      const m = i > 0 ? [(right[i][0] + right[i - 1][0]) / 2, (right[i][1] + right[i - 1][1]) / 2] : right[i];
      d += `Q${f(right[i][0])},${f(right[i][1])} ${f(m[0])},${f(m[1])}`;
    }
    d += `A${f(rs)},${f(rs)} 0 0,1 ${f(left[0][0])},${f(left[0][1])}Z`;
    return d;
  }
  function length(pts) {
    let s = 0;
    for (let i = 1; i < pts.length; i++) s += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
    return s;
  }
  window.Ink = { ribbon, cut, length };
})();

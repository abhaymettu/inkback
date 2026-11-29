// Deterministic playback for the demo page: window.seek(t) puts every element where it belongs at time t (seconds).
// No CSS animations or timers, so a headless browser can capture any frame exactly. DATA comes from render_demo.py.
(function () {
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  function bez(x1, y1, x2, y2) {
    const cx = 3 * x1, bx = 3 * (x2 - x1) - cx, ax = 1 - cx - bx;
    const cy = 3 * y1, by = 3 * (y2 - y1) - cy, ay = 1 - cy - by;
    const sx = t => ((ax * t + bx) * t + cx) * t, sy = t => ((ay * t + by) * t + cy) * t;
    const dx = t => (3 * ax * t + 2 * bx) * t + cx;
    return x => {
      if (x <= 0) return 0; if (x >= 1) return 1;
      let t = x;
      for (let i = 0; i < 8; i++) { const e = sx(t) - x, d = dx(t); if (Math.abs(e) < 1e-6 || Math.abs(d) < 1e-6) break; t -= e / d; }
      let lo = 0, hi = 1;
      for (let i = 0; i < 30 && Math.abs(sx(t) - x) > 1e-6; i++) { if (sx(t) < x) lo = t; else hi = t; t = (lo + hi) / 2; }
      return sy(t);
    };
  }
  const EO = bez(0.23, 1, 0.32, 1);        // enters, UI feedback
  const EIO = bez(0.77, 0, 0.175, 1);      // on-screen movement, collapses
  const CAM = bez(0.65, 0, 0.35, 1);       // camera: long, gentle ease in-out
  const seg = (t, a, d, e = EO) => e(clamp((t - a) / d));

  const T = DATA.times;
  const content = $("#content"), rowsEl = $("#rows"), stage = $("#stage");
  const inkSvg = $("#ink"), hlSvg = $("#hl"), nib = $("#nib"), tap = $("#tap");
  const rows = $$(".row", rowsEl);
  const byA = {};
  rows.forEach(r => { if (r.dataset.a !== undefined && r.dataset.a !== "") byA[r.dataset.a] = r; });
  const measureRows = () => rows.forEach(r => { r.style.height = "auto"; r.style.opacity = ""; r._h = r.getBoundingClientRect().height; });

  // agent text streams in word by word: wrap words (inline code stays one unit)
  $$(".callout .cb2").forEach(cb => {
    const words = [];
    const walk = node => {
      Array.from(node.childNodes).forEach(ch => {
        if (ch.nodeType === 3) {
          const frag = document.createDocumentFragment();
          ch.textContent.split(/(\s+)/).forEach(w => {
            if (!w) return;
            if (/^\s+$/.test(w)) { frag.appendChild(document.createTextNode(w)); return; }
            const s = document.createElement("span"); s.className = "w"; s.textContent = w; frag.appendChild(s); words.push(s);
          });
          ch.replaceWith(frag);
        } else if (ch.nodeName === "CODE") { ch.classList.add("w"); words.push(ch); }
        else walk(ch);
      });
    };
    walk(cb);
    cb._words = words;
  });

  function contentToStage(x, y) {
    let el = content, ox = 0, oy = 0;
    while (el && el !== stage) { ox += el.offsetLeft; oy += el.offsetTop; el = el.offsetParent; }
    return [ox + x, oy + y];
  }
  const rowTop = a => (byA[a] ? byA[a].offsetTop : 0);

  // ---- ink ----
  const strokes = DATA.strokes.map((s, i) => {
    const el = document.createElementNS("http://www.w3.org/2000/svg", s.text ? "g" : "path");
    if (!s.text) el.setAttribute("fill", s.color);
    else el.setAttribute("fill", s.color);
    (s.tool === "highlighter" ? hlSvg : inkSvg).appendChild(el);
    return Object.assign({}, s, { el, i, len: Ink.length(s.pts) });
  });
  function hlRects(s) {
    const span = document.getElementById(s.text);
    if (!span) return [];
    const sc = currentScale, cr = content.getBoundingClientRect();
    return Array.from(span.getClientRects()).map(r => ({ l: (r.left - cr.left) / sc, t: (r.top - cr.top) / sc, w: r.width / sc, h: r.height / sc }));
  }
  function drawInk(t) {
    let pen = null;
    const fade = 1 - seg(t, T.archive, 0.55, EIO);
    inkSvg.style.opacity = hlSvg.style.opacity = fade;
    for (const s of strokes) {
      const f = clamp((t - s.t0) / Math.max(0.001, s.t1 - s.t0));
      if (f <= 0) { s.el.setAttribute(s.text ? "data-x" : "d", ""); if (s.text) s.el.innerHTML = ""; continue; }
      const top = rowTop(s.row);
      if (s.text) {
        const rs = hlRects(s), total = rs.reduce((a, r) => a + r.w, 0) || 1;
        let left = total * f, html = "";
        for (const r of rs) {
          const w = Math.min(r.w + 4, Math.max(0, left));
          left -= r.w;
          if (w <= 0) break;
          html += `<rect x="${(r.l - 2).toFixed(1)}" y="${(r.t + 3).toFixed(1)}" width="${w.toFixed(1)}" height="${(r.h - 5).toFixed(1)}" rx="3" fill-opacity="${DATA.hlAlpha}"/>`;
        }
        s.el.innerHTML = html;
        if (f < 1 && rs.length) { const last = rs[rs.length - 1]; pen = [Math.min(rs[0].l + total * f, last.l + last.w), last.t + last.h * 0.55]; }
        continue;
      }
      const pts = s.pts.map(p => [p[0], p[1] + top, p[2]]);
      s.el.setAttribute("d", Ink.ribbon(pts, s.size, f, DATA.ribbon));
      if (f < 1) { const c = Ink.cut(pts, f); pen = c[c.length - 1]; }
    }
    if (pen) { nib.style.left = pen[0] + "px"; nib.style.top = pen[1] + "px"; }
    nib.style.opacity = pen ? 1 : 0;
    return pen;
  }

  // ---- rows: insert, delete, change, tick ----
  function layoutRows(t) {
    for (const r of rows) {
      const d = r.dataset;
      let k = 1, op = 1;
      if (d.ins !== undefined) { const ti = +d.ins; k *= seg(t, ti, 0.45, EO); op *= seg(t, ti + 0.1, 0.3, EO); }
      if (d.del !== undefined) { const td = +d.del; k *= 1 - seg(t, td, 0.5, EIO); op *= 1 - seg(t, td, 0.22, EO); }
      if (d.add !== undefined) { const ta = +d.add; k *= seg(t, ta, 0.4, EO); op *= seg(t, ta + 0.08, 0.3, EO); }
      const flagged = d.ins !== undefined || d.del !== undefined || d.add !== undefined;
      r.style.height = flagged ? (r._h * k).toFixed(2) + "px" : "auto";
      r.style.opacity = flagged ? op.toFixed(3) : "";
      if (d.ins !== undefined) {
        const inner = r.firstElementChild;
        if (inner) inner.style.transform = `translateY(${((1 - seg(t, +d.ins + 0.05, 0.4, EO)) * -6).toFixed(2)}px)`;
        $$(".cb2", r).forEach(cb => {
          const ws = cb._words, t0 = +d.ins + 0.32, per = Math.min(0.055, 1.1 / Math.max(1, ws.length));
          ws.forEach((w, i) => { w.style.opacity = seg(t, t0 + i * per, 0.16, EO).toFixed(3); });
        });
      }
      if (d.chg !== undefined) {
        const tc = +d.chg, s = seg(t, tc, 0.38, EO);
        const o = $(".old", r), n = $(".new", r);
        o.style.opacity = (1 - s).toFixed(3); n.style.opacity = s.toFixed(3);
        o.style.filter = s > 0 && s < 1 ? `blur(${(s * 2).toFixed(2)}px)` : "";
        n.style.filter = s > 0 && s < 1 ? `blur(${((1 - s) * 2).toFixed(2)}px)` : "";
        const glow = seg(t, tc, 0.3, EO) * (1 - seg(t, tc + 0.9, 0.8, EO));
        r.style.background = glow > 0 ? `rgba(0,158,115,${(0.11 * glow).toFixed(3)})` : "";
      }
      if (d.tick !== undefined) {
        const tt = +d.tick;
        $(".cb .fill", r).style.opacity = seg(t, tt + 0.04, 0.16, EO).toFixed(3);
        const tx = $(".tt", r), sw = tx.scrollWidth;
        $(".strike", r).style.width = (sw * seg(t, tt + 0.12, 0.32, EO)).toFixed(1) + "px";
        tx.style.color = t >= tt + 0.12 ? `rgba(34,34,34,${(1 - 0.45 * seg(t, tt + 0.12, 0.3)).toFixed(3)})` : "";
      }
    }
  }

  // ---- properties, sync pill, notices, palette, tap ----
  const propEls = {};
  $$(".prow .v").forEach(v => { propEls[v.dataset.key] = v; });
  function props(t) {
    const cur = {};
    for (const [tt, key, val] of DATA.props) if (t >= tt) cur[key] = [val, tt];
    for (const key in propEls) {
      const v = propEls[key], c = cur[key];
      if (!c) continue;
      $(".val", v).textContent = c[1] < 0 ? c[0] : c[0];
      const fl = c[1] > 0 ? seg(t, c[1], 0.12, EO) * (1 - seg(t, c[1] + 0.5, 0.6, EO)) : 0;
      $(".flash", v).style.opacity = fl.toFixed(3);
    }
  }
  function sync(t) {
    const spinning = t >= T.sync && t < T.synced;
    const ic = $("#sync-ic"), tx = $("#sync-tx");
    ic.innerHTML = spinning ? DATA.icons.refresh : DATA.icons.check;
    const svg = $("svg", ic);
    if (spinning && svg) svg.style.transform = `rotate(${((t - T.sync) * 400) % 360}deg)`;
    tx.textContent = spinning ? "Syncing" : "Synced";
    $("#syncpill").style.color = spinning ? "#3b3b3b" : "";
  }
  function notice(id, tin, tout, t) {
    const el = $(id);
    if (!el) return;
    const a = seg(t, tin, 0.32, EO), b = tout == null ? 0 : seg(t, tout, 0.25, EO);
    el.style.opacity = (a * (1 - b)).toFixed(3);
    el.style.transform = `translateY(${((1 - a) * -10 + b * -6).toFixed(2)}px) scale(${(0.97 + 0.03 * a).toFixed(4)})`;
    const svg = $("svg", el);
    if (id === "#n-sync" && svg) svg.style.transform = t < T.synced ? `rotate(${((t - tin) * 360) % 360}deg)` : "";
  }
  function palette(t) {
    let tool = "pen";
    for (const [tt, name] of DATA.tools) if (t >= tt) tool = name;
    let prevT = 0;
    let prevTool = "pen";
    for (const [tt, name] of DATA.tools) if (t >= tt) { prevT = tt; }
    for (let i = 0; i < DATA.tools.length; i++) if (DATA.tools[i][0] === prevT) prevTool = i > 0 ? DATA.tools[i - 1][1] : "pen";
    const k = prevT > 0 ? seg(t, prevT, 0.22, EO) : 1;
    for (const [name, sel] of [["pen", "#tool-pen"], ["highlighter", "#tool-hl"], ["eraser", "#tool-er"], ["lasso", "#tool-lasso"]]) {
      const lift = name === tool ? k : (name === prevTool && prevT > 0 ? 1 - k : 0);
      $(`${sel} svg`).style.transform = `translateY(${(-12 * lift).toFixed(2)}px)`;
    }
    const out = seg(t, T.paletteOut ?? 1e9, 0.35, EIO) * (1 - seg(t, T.paletteIn ?? 1e9, 0.45, EO));
    const pal = $("#palette");
    pal.style.transform = `translateX(-50%) translateY(${(out * 110).toFixed(2)}px)`;
    pal.style.opacity = (1 - out * 0.9).toFixed(3);
    $$(".sw").forEach(sw => sw.classList.toggle("sel", sw.dataset.c === (tool === "highlighter" ? DATA.hlColor : DATA.penColor)));
  }
  function tapAt(t) {
    const p = DATA.tapRow != null ? byA[DATA.tapRow] : null;
    if (!p) return;
    const cr = content.getBoundingClientRect(), r = $(".cb", p).getBoundingClientRect(), sc = currentScale;
    const a = clamp((t - T.tap) / 0.45);
    tap.style.left = ((r.left + r.width / 2 - cr.left) / sc).toFixed(1) + "px";
    tap.style.top = ((r.top + r.height / 2 - cr.top) / sc).toFixed(1) + "px";
    tap.style.opacity = a > 0 && a < 1 ? (0.9 * (1 - a)).toFixed(3) : 0;
    tap.style.transform = `scale(${(0.35 + 0.9 * EO(a)).toFixed(3)})`;
  }

  // ---- camera ----
  let currentScale = 1;
  function focusOf(k) {
    if (k.at) { const r = byA[k.at[0]]; return contentToStage(k.at[1], (r ? r.offsetTop : 0) + k.at[2]); }
    return [k.fx, k.fy];
  }
  function camera(t, mode) {
    let s = 1, fx = 960, fy = 600;
    if (mode !== "full") {
      const K = DATA.camera.map(k => ({ t: k.t, s: k.s, f: k._f }));
      let i = 0;
      while (i < K.length - 1 && t >= K[i + 1].t) i++;
      const a = K[i], b = K[Math.min(i + 1, K.length - 1)];
      const u = b.t > a.t ? CAM(clamp((t - a.t) / (b.t - a.t))) : 0;
      s = Math.exp(Math.log(a.s) + (Math.log(b.s) - Math.log(a.s)) * u);
      fx = a.f[0] + (b.f[0] - a.f[0]) * u; fy = a.f[1] + (b.f[1] - a.f[1]) * u;
      const hw = 960 / s, hh = 600 / s;
      fx = clamp(fx, hw, 1920 - hw); fy = clamp(fy, hh, 1200 - hh);
    }
    currentScale = s;
    stage.style.transform = `translate(${(960 - fx * s).toFixed(2)}px, ${(600 - fy * s).toFixed(2)}px) scale(${s.toFixed(4)})`;
  }
  // camera focus points come from the layout at the moment each keyframe holds
  function resolveCamera() {
    for (const k of DATA.camera) {
      layoutRows(k.layoutAt ?? k.t);
      scrollAt(k.layoutAt ?? k.t);
      k._f = focusOf(k);
    }
  }

  function scrollAt(t) {
    let y = 0;
    for (const [t0, d, v0, v1] of DATA.scroll) if (t >= t0) y = v0 + (v1 - v0) * seg(t, t0, d, EIO);
    content.style.top = (DATA.contentTop - y).toFixed(2) + "px";
  }

  function seek(t, opts = {}) {
    layoutRows(t);
    scrollAt(t);
    camera(t, opts.camera);
    drawInk(t);
    props(t); sync(t); palette(t); tapAt(t);
    notice("#n-sync", T.notice, T.noticeOut, t);
    notice("#n-ok", T.ok, null, t);
  }

  // measurements for --make-ink (state A, camera full)
  function inkMeasure() {
    seek(0, { camera: "full" });
    const cr = content.getBoundingClientRect();
    const rel = r => ({ l: r.left - cr.left, t: r.top - cr.top, r: r.right - cr.left, b: r.bottom - cr.top });
    const out = {};
    for (const a in byA) {
      const row = byA[a];
      const codes = $$("code", row).map(c => rel(c.getBoundingClientRect()));
      const rects = [];
      const tw = document.createTreeWalker(row.querySelector(".old") || row, NodeFilter.SHOW_TEXT);
      for (let n = tw.nextNode(); n; n = tw.nextNode()) {
        if (!n.textContent.trim()) continue;
        const range = document.createRange();
        range.selectNodeContents(n);
        Array.from(range.getClientRects()).filter(r => r.width > 0).forEach(r => rects.push(rel(r)));
      }
      const spans = $$(".hlr", row).map(s => Array.from(s.getClientRects()).map(rel));
      out[a] = { top: row.offsetTop, h: row._h, codes, rects, spans };
    }
    return out;
  }

  document.fonts.ready.then(() => {
    measureRows();
    resolveCamera();
    seek(0);
    window.seek = seek;
    window.inkMeasure = inkMeasure;
    window.demoReady = true;
  });
})();

"""Single-line handwriting strokes for demo fixtures: Hershey glyph centerlines, made human.

Each glyph is jittered (size, baseline, slant, rotation), its corners softened and given a slow wobble, and every
point gets a pressure that rises on downstrokes and tapers at both ends. The output is a list of strokes, each a
list of (x, y, pressure) in px with y pointing down, ready for a Pencil Layer sidecar.

Needs `pip install Hershey-Fonts` (only to regenerate fixtures; the fixtures themselves are checked in).
"""

from __future__ import annotations

import math
import random

Point = tuple[float, float, float]


def _chaikin(pts: list[tuple[float, float]], rounds: int = 2) -> list[tuple[float, float]]:
    for _ in range(rounds):
        if len(pts) < 3:
            return pts
        out = [pts[0]]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
            out.append((0.75 * x0 + 0.25 * x1, 0.75 * y0 + 0.25 * y1))
            out.append((0.25 * x0 + 0.75 * x1, 0.25 * y0 + 0.75 * y1))
        out.append(pts[-1])
        pts = out
    return pts


def _resample(pts: list[tuple[float, float]], step: float) -> list[tuple[float, float]]:
    if len(pts) < 2:
        return pts
    out = [pts[0]]
    carry = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg == 0:
            continue
        d = step - carry
        while d <= seg:
            t = d / seg
            out.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
            d += step
        carry = seg - (d - step)
    if out[-1] != pts[-1]:
        out.append(pts[-1])
    return out


def write(text: str, size: float = 18.0, seed: int = 7, font: str = "futural", slant: float = 0.16,
          spacing: float = 1.0, mess: float = 0.85) -> list[list[Point]]:
    """Strokes for `text` with its baseline at y=0 and its left edge at x=0; cap height is about `size` px."""
    from HersheyFonts import HersheyFonts  # type: ignore[import-not-found]

    rng = random.Random(seed)
    hf = HersheyFonts()
    hf.load_default_font(font)
    hf.normalize_rendering(size)
    strokes: list[list[Point]] = []
    pen_x = 0.0
    for ch in text:
        if ch == " ":
            pen_x += size * 0.42 * spacing
            continue
        glyph = list(hf.strokes_for_text(ch))
        xs = [x for s in glyph for x, _ in s] or [0.0]
        x_min, width = min(xs), max(max(xs) - min(xs), size * 0.3)
        k = 1 + rng.uniform(-0.08, 0.08) * mess
        kx = rng.uniform(0.88, 0.98)
        base = rng.uniform(-1.2, 1.2) * mess
        rot = rng.uniform(-0.07, 0.07) * mess
        for s in glyph:
            if ch in "ft" and len(s) == 2 and s[0][1] == s[1][1]:  # Hershey crossbars are stubby; hands cross wider
                cx, half = (s[0][0] + s[1][0]) / 2, abs(s[1][0] - s[0][0]) * 0.85
                s = [(cx - half, s[0][1]), (cx + half, s[1][1])]
            if ch == "a" and len(s) == 2 and s[0][0] == s[1][0]:  # stand the stem off the bowl so it never reads as "o"
                (x0, y0), (_, y1) = s
                lo, hi = min(y0, y1), max(y0, y1)
                s = [(x0 + size * 0.1, hi + size * 0.08), (x0 + size * 0.11, lo - size * 0.02)]
            pts = []
            for x, y in s:
                jx, jy = rng.gauss(0, size * 0.02 * mess), rng.gauss(0, size * 0.02 * mess)
                gx, gy = (x - x_min) * k * kx + jx, -y * k + jy  # flip: y down
                gx, gy = gx * math.cos(rot) - gy * math.sin(rot), gx * math.sin(rot) + gy * math.cos(rot)
                pts.append((pen_x + gx - gy * slant, gy + base))
            pts = _resample(_chaikin(pts), 1.2)
            ph, amp, f = rng.uniform(0, 6.28), size * 0.02 * mess, rng.uniform(0.05, 0.11)
            wob = [(x + amp * math.sin(f * i + ph), y + amp * math.cos(0.8 * f * i + ph)) for i, (x, y) in enumerate(pts)]
            out: list[Point] = []
            n = len(wob)
            for i, (x, y) in enumerate(wob):
                if i + 1 < n:
                    dy = wob[i + 1][1] - y
                    dx = wob[i + 1][0] - x
                else:
                    dx, dy = 0.0, 0.0
                down = dy / (math.hypot(dx, dy) or 1)
                p = 0.52 + 0.22 * down
                ends = min(1.0, (i + 1) / 4, (n - i) / 3)
                out.append((round(x, 2), round(y, 2), round(max(0.25, min(1.0, p * (0.68 + 0.32 * ends))), 3)))
            if len(out) >= 2:
                strokes.append(out)
        pen_x += (width * k * kx + size * rng.uniform(0.13, 0.2) + (size * 0.1 if ch == "a" else 0)) * spacing
    return strokes


def bbox(strokes: list[list[Point]]) -> tuple[float, float, float, float]:
    xs = [p[0] for s in strokes for p in s]
    ys = [p[1] for s in strokes for p in s]
    return min(xs), min(ys), max(xs), max(ys)


def ellipse(cx: float, cy: float, rx: float, ry: float, seed: int = 3, turns: float = 1.12) -> list[Point]:
    """A hand-drawn loop: starts top-right, overshoots its start, radius drifts a little."""
    rng = random.Random(seed)
    a0 = -0.9 + rng.uniform(-0.2, 0.2)
    n = 90
    drift = rng.uniform(0.04, 0.08)
    pts: list[Point] = []
    for i in range(n + 1):
        t = i / n
        a = a0 - t * turns * 2 * math.pi
        r = 1 + drift * math.sin(t * math.pi * 1.6 + 0.4) + rng.uniform(-0.006, 0.006)
        x = cx + rx * r * math.cos(a) + (t * 4.0)
        y = cy + ry * r * math.sin(a) + (t * 2.0 * (1 if seed % 2 else -1))
        p = 0.45 + 0.25 * math.sin(t * math.pi) * (1 if math.sin(a) > -0.2 else 0.8)
        ends = min(1.0, (i + 1) / 6, (n - i + 1) / 6)
        pts.append((round(x, 2), round(y, 2), round(p * (0.5 + 0.5 * ends), 3)))
    return pts


def line(x0: float, y0: float, x1: float, y1: float, seed: int = 5, bow: float = 1.2) -> list[Point]:
    """A quick hand stroke: slight bow, faster (thinner) in the middle."""
    rng = random.Random(seed)
    n = max(8, int(math.hypot(x1 - x0, y1 - y0) / 3))
    ph = rng.uniform(0, 3)
    pts: list[Point] = []
    for i in range(n + 1):
        t = i / n
        nx, ny = -(y1 - y0), (x1 - x0)
        ln = math.hypot(nx, ny) or 1
        b = bow * math.sin(math.pi * t) + 0.35 * math.sin(7 * t + ph)
        x = x0 + (x1 - x0) * t + nx / ln * b
        y = y0 + (y1 - y0) * t + ny / ln * b
        p = 0.62 - 0.18 * math.sin(math.pi * t)
        ends = min(1.0, (i + 1) / 3, (n - i + 1) / 3)
        pts.append((round(x, 2), round(y, 2), round(p * (0.55 + 0.45 * ends), 3)))
    return pts

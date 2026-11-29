"""Read Apple Pencil ink that the Pencil Layer Obsidian plugin stores beside a note.

The sidecar format, path rule and anchoring follow standw7/pencil-layer (commit 849a182, see docs/SCHEMA.md):
`<inkFolder>/<note vault path>.json`, default inkFolder `Attachments/Ink`, version 2 delta-encoded points, line
anchors `{line, hash}` with an FNV-1a line hash. Rendering uses a Chromium headless shell (Playwright cache, Google
Chrome or $INKBACK_CHROME), stdlib only otherwise.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import html
import itertools
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard

# ---------------------------------------------------------------------------------------------
# Constants mirrored from the plugin (file:line in SCHEMA.md)
# ---------------------------------------------------------------------------------------------

DEFAULT_INK_FOLDER = "Attachments/Ink"  # src/settings.ts:183
PLUGIN_ID = "pencil-layer"  # manifest.json:2
XY_SCALE = 10  # src/model.ts:204
P_SCALE = 100  # src/model.ts:206
DEFAULT_PRESSURE = 0.5  # src/model.ts:208
ANCHOR_SEARCH_RADIUS = 200  # src/model.ts:211
DEFAULT_PEN_SIZE = 1.6  # src/model.ts:214
DEFAULT_HIGHLIGHTER_SIZE = 12.0  # src/model.ts:215
PEN_STYLES = ("ball", "dashed", "dotted", "notes")  # src/model.ts:16
SHAPE_KINDS = (
    "line", "arrow", "rectangle", "triangle", "polygon", "ellipse",
    "circle", "polyline", "arc", "parabola", "curve",
)  # src/model.ts:36-48
SPACE_MIN_HEIGHT = 48  # src/model.ts:176
SPACE_INK_PAD = 8  # src/model.ts:178
SPACE_MAX_HEIGHT = 50000  # src/model.ts:180
HIGHLIGHTER_ALPHA = 0.35  # src/inkRender.ts:26
PAPER_INK = "#1a1a1a"  # src/inkColor.ts:18
DASH_LENGTH, DASH_GAP, DASH_BASE_WIDTH = 7.0, 5.0, 1.6  # src/geometry.ts:56-58
DASH_MIN_DISTANCE = 1.5  # src/smoothing.ts:58

# Page geometry of the render (CSS px; PNGs are written at SCALE x).
SCALE = 2
DEFAULT_CONTENT_WIDTH = 700
PAGE_MAX_H = 1300
HEADER_H = 30
PAD_TOP = 36
PAD_BOTTOM = 36
MIN_LEFT = 76  # room for line numbers
MIN_RIGHT = 56

HOME = Path.home()


def vault_root() -> Path:
    return Path(os.environ.get("INKBACK_VAULT") or os.getcwd()).expanduser()


def state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME") or str(HOME / ".local/state")
    return Path(os.environ.get("INKBACK_STATE") or str(Path(xdg) / "inkback")).expanduser()


class ReviewError(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# Line hashing and anchors (src/model.ts:227-299)
# ---------------------------------------------------------------------------------------------

_JS_WS = "\t\n\v\f\r                  　﻿"


def js_trim(s: str) -> str:
    return s.strip(_JS_WS)


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return "".join(reversed(out))


def hash_line(text: str) -> str:
    """FNV-1a 32-bit over the UTF-16 code units of the trimmed line, base 36 (src/model.ts:231-239)."""
    data = js_trim(text).encode("utf-16-le", "surrogatepass")
    h = 0x811C9DC5
    for i in range(0, len(data), 2):
        h ^= data[i] | (data[i + 1] << 8)
        h = (h * 0x01000193) & 0xFFFFFFFF
    return _base36(h)


BLANK_HASH = hash_line("")


def split_lines(text: str) -> list[str]:
    """CodeMirror 6 line split (\\r\\n, \\r or \\n); a trailing newline gives a last empty line."""
    return re.split(r"\r\n?|\n", text)


def resolve_anchor(lines: list[str], line: Any, h: str, radius: int = ANCHOR_SEARCH_RADIUS) -> tuple[int, str]:
    """Return (0-based line, status) with status exact | moved | clamped. Mirrors resolveAnchor."""
    n = len(lines)
    if n <= 0:
        return 0, "clamped"
    ln = math.floor(line) if isinstance(line, (int, float)) and math.isfinite(line) else 0
    clamped = min(max(ln, 0), n - 1)
    if 0 <= ln < n and hash_line(lines[ln]) == h:
        return ln, "exact"
    if h == BLANK_HASH:
        return clamped, "clamped"

    def matches(i: int) -> bool:
        t = lines[i]
        return js_trim(t) != "" and hash_line(t) == h

    for d in range(1, radius + 1):
        below, above = ln + d, ln - d
        if below >= n and above < 0:
            break
        if 0 <= below < n and matches(below):
            return below, "moved"
        if 0 <= above < n and matches(above):
            return above, "moved"
    return clamped, "clamped"


# ---------------------------------------------------------------------------------------------
# Sidecar parsing (src/model.ts:305-525)
# ---------------------------------------------------------------------------------------------


def _is_num(v: Any) -> TypeGuard[float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_index(v: Any) -> TypeGuard[int]:
    return _is_num(v) and v >= 0 and math.floor(v) == v


def _clamp01(v: float) -> float:
    return min(max(v, 0.0), 1.0)


def _js_round(v: float) -> int:
    return math.floor(v + 0.5)


def decode_xy(xy: list, pr: Any) -> list[tuple[float, float, float]]:
    ps = pr if isinstance(pr, list) else None
    out: list[tuple[float, float, float]] = []
    x = y = p = 0
    p_ok = ps is not None
    for i in range(0, len(xy) - 1, 2):
        dx, dy = xy[i], xy[i + 1]
        if not _is_num(dx) or not _is_num(dy):
            break
        x += _js_round(dx)
        y += _js_round(dy)
        k = i // 2
        if p_ok and ps is not None and k < len(ps) and _is_num(ps[k]):
            p += _js_round(ps[k])
        else:
            p_ok = False
        out.append((x / XY_SCALE, y / XY_SCALE, _clamp01(p / P_SCALE) if p_ok else DEFAULT_PRESSURE))
    return out


@dataclass
class Stroke:
    id: str
    tool: str
    color: str
    size: float
    anchor_line: int
    anchor_hash: str
    points: list[tuple[float, float, float]]
    style: str | None = None
    shape: str | None = None
    text: dict | None = None  # {ch, endLine, endCh}
    char: dict | None = None  # {line, ch, dx, dy}
    space: str | None = None


@dataclass
class Space:
    id: str
    after: tuple[int, str] | None  # None means "end"
    height: int


@dataclass
class InkFile:
    version: int = 2
    content_width: float = 0.0
    strokes: list[Stroke] = field(default_factory=list)
    spaces: list[Space] = field(default_factory=list)
    malformed: bool = False
    dropped: int = 0


def _parse_point(raw: Any) -> tuple[float, float, float] | None:
    if not isinstance(raw, list) or len(raw) < 2:
        return None
    x, y = raw[0], raw[1]
    if not _is_num(x) or not _is_num(y):
        return None
    p = raw[2] if len(raw) > 2 else None
    return (float(x), float(y), _clamp01(p) if _is_num(p) else DEFAULT_PRESSURE)


def parse_stroke(raw: Any, idx: int = 0) -> Stroke | None:
    if not isinstance(raw, dict):
        return None
    points: list[tuple[float, float, float]] = []
    if isinstance(raw.get("xy"), list):
        points = decode_xy(raw["xy"], raw.get("p"))
    elif isinstance(raw.get("points"), list):
        points = [pt for pt in (_parse_point(p) for p in raw["points"]) if pt]
    if not points:
        return None
    tool = "highlighter" if raw.get("tool") == "highlighter" else "pen"
    a: dict[str, Any] = raw["anchor"] if isinstance(raw.get("anchor"), dict) else {}
    line = math.floor(a["line"]) if _is_num(a.get("line")) and a["line"] >= 0 else 0
    h_raw = a.get("hash")
    h = h_raw if isinstance(h_raw, str) else ""
    size = raw.get("size")
    s = Stroke(
        id=raw["id"] if isinstance(raw.get("id"), str) and raw["id"] else f"stroke-{idx}",
        tool=tool,
        color=raw["color"] if isinstance(raw.get("color"), str) and raw["color"] else "ink",
        size=float(size) if _is_num(size) and size > 0 else (DEFAULT_HIGHLIGHTER_SIZE if tool == "highlighter" else DEFAULT_PEN_SIZE),
        anchor_line=line,
        anchor_hash=h,
        points=points,
    )
    if tool == "pen":
        s.style = raw.get("style") if raw.get("style") in PEN_STYLES else "ball"
    if raw.get("shape") in SHAPE_KINDS:
        s.shape = raw["shape"]
    t = raw.get("text")
    text_ok = tool == "highlighter" and isinstance(t, dict) and all(_is_index(t.get(k)) for k in ("ch", "endLine", "endCh"))
    if text_ok and isinstance(t, dict) and not (t["endLine"] < line or (t["endLine"] == line and t["endCh"] < t["ch"])):
        s.text = {"ch": int(t["ch"]), "endLine": int(t["endLine"]), "endCh": int(t["endCh"])}
    c = raw.get("char")
    if s.text is None and isinstance(c, dict) and _is_index(c.get("line")) and _is_index(c.get("ch")) and _is_num(c.get("dx")) and _is_num(c.get("dy")):
        s.char = {"line": int(c["line"]), "ch": int(c["ch"]), "dx": round(c["dx"], 1), "dy": round(c["dy"], 1)}
    if isinstance(raw.get("space"), str) and raw["space"]:
        s.space = raw["space"]
    return s


def _parse_anchor(raw: Any) -> tuple[int, str] | None:
    if not isinstance(raw, dict) or not _is_index(raw.get("line")) or not isinstance(raw.get("hash"), str):
        return None
    return int(raw["line"]), raw["hash"]


def legacy_page_height(content_width: float) -> int:
    col = content_width if content_width > 50 else 700
    margin = 37.8
    scale = (816 - 2 * margin) / (col + 64)
    return _js_round((1056 - 2 * margin) / scale)


def parse_ink(text: str | None) -> InkFile:
    """Never raises. Mirrors parseInkFile: malformed JSON gives an empty file flagged malformed."""
    ink = InkFile()
    if not text:
        return ink
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        ink.malformed = True
        return ink
    if not isinstance(raw, dict):
        ink.malformed = True
        return ink
    if _is_num(raw.get("version")):
        ink.version = int(raw["version"])
    if _is_num(raw.get("contentWidth")) and raw["contentWidth"] > 0:
        ink.content_width = float(raw["contentWidth"])
    if not isinstance(raw.get("strokes"), list):
        ink.malformed = True
        return ink
    ids: set[str] = set()
    for sp in raw["spaces"] if isinstance(raw.get("spaces"), list) else []:
        if not isinstance(sp, dict) or not isinstance(sp.get("id"), str) or not sp["id"] or not _is_num(sp.get("height")):
            continue
        if sp["id"] in ids:
            continue
        height = int(min(SPACE_MAX_HEIGHT, max(SPACE_MIN_HEIGHT, math.ceil(sp["height"]))))
        after = None if sp.get("after") == "end" else _parse_anchor(sp.get("after"))
        if after is None and sp.get("after") != "end":
            continue
        ids.add(sp["id"])
        ink.spaces.append(Space(sp["id"], after, height))
    page_to_space: dict[str, str] = {}
    if isinstance(raw.get("pages"), list):
        h = legacy_page_height(ink.content_width)
        for pg in raw["pages"]:
            if not isinstance(pg, dict) or not isinstance(pg.get("id"), str) or not pg["id"] or pg["id"] in page_to_space:
                continue
            after = None if pg.get("after") == "end" else _parse_anchor(pg.get("after"))
            if after is None and pg.get("after") != "end":
                continue
            sid = pg["id"]
            while sid in ids:
                sid += "_"
            ids.add(sid)
            page_to_space[pg["id"]] = sid
            ink.spaces.append(Space(sid, after, h))
    seen: set[str] = set()
    for i, r in enumerate(raw["strokes"]):
        s = parse_stroke(r, i)
        if s is None:
            ink.dropped += 1
            continue
        page = r.get("page") if isinstance(r, dict) else None
        if s.space is None and isinstance(page, str) and page in page_to_space:
            s.space = page_to_space[page]
        while s.id in seen:
            s.id += "_"
        seen.add(s.id)
        ink.strokes.append(s)
    # fitSpacesToInk (src/model.ts:706-714)
    bottoms: dict[str, float] = {}
    for s in ink.strokes:
        if s.space:
            b = max(p[1] for p in s.points) + s.size / 2
            bottoms[s.space] = max(bottoms.get(s.space, -math.inf), b)
    for sp in ink.spaces:
        if sp.id in bottoms:
            need = min(SPACE_MAX_HEIGHT, max(SPACE_MIN_HEIGHT, math.ceil(bottoms[sp.id] + SPACE_INK_PAD)))
            sp.height = max(sp.height, need)
    return ink


# ---------------------------------------------------------------------------------------------
# Blocks and spaces (src/spaces.ts:44-155)
# ---------------------------------------------------------------------------------------------

LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])(?:\s|$)")
HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s|$)")
FENCE = re.compile(r"^\s*(```+|~~~+)")
HR = re.compile(r"^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$")
QUOTE = re.compile(r"^\s*>")
TABLE = re.compile(r"^\s*\|")


def _blank(s: str) -> bool:
    return js_trim(s) == ""


def _starts_block(t: str) -> bool:
    return bool(HEADING.match(t) or FENCE.match(t) or QUOTE.match(t) or TABLE.match(t) or HR.match(t) or LIST_ITEM.match(t)) or js_trim(t).startswith("$$")


def block_ends(lines: list[str]) -> list[int]:
    n = len(lines)
    end = [0] * n
    i = 0
    if n > 0 and js_trim(lines[0]) == "---":
        j = 1
        while j < n and not re.fullmatch(r"---|\.\.\.", js_trim(lines[j])):
            j += 1
        if j < n:
            for k in range(j + 1):
                end[k] = j
            i = j + 1
    while i < n:
        t = lines[i]
        tr = js_trim(t)
        j = i
        if _blank(t):
            end[i] = i
            i += 1
            continue
        f = FENCE.match(t)
        if f:
            mark = f.group(1)
            j = i + 1
            while j < n and not js_trim(lines[j]).startswith(mark):
                j += 1
            j = min(j, n - 1)
        elif tr.startswith("$$") and not (len(tr) > 2 and tr.endswith("$$")):
            j = i + 1
            while j < n and not js_trim(lines[j]).endswith("$$"):
                j += 1
            j = min(j, n - 1)
        elif HEADING.match(t) or HR.match(t) or tr.startswith("$$"):
            j = i
        elif QUOTE.match(t):
            while j + 1 < n and QUOTE.match(lines[j + 1]):
                j += 1
        elif TABLE.match(t):
            while j + 1 < n and TABLE.match(lines[j + 1]):
                j += 1
        else:
            while j + 1 < n:
                nx = lines[j + 1]
                if _blank(nx) or _starts_block(nx):
                    break
                j += 1
        for k in range(i, j + 1):
            end[k] = j
        i = j + 1
    return end


def space_slots(lines: list[str], spaces: list[Space]) -> list[tuple[Space, int]]:
    """(space, display line) in document order; line-anchored before "end" at the same line."""
    ends = block_ends(lines)
    n = len(lines)
    out = []
    for i, sp in enumerate(spaces):
        if n == 0:
            disp = 0
        elif sp.after is None:
            disp = n - 1
        else:
            anchored, _ = resolve_anchor(lines, sp.after[0], sp.after[1])
            disp = ends[min(max(0, anchored), n - 1)]
        out.append((sp, disp, sp.after is None, i))
    out.sort(key=lambda t: (t[1], t[2], t[3]))
    return [(t[0], t[1]) for t in out]


# ---------------------------------------------------------------------------------------------
# Markdown line rendering (one div per source line, so ink anchors map 1:1)
# ---------------------------------------------------------------------------------------------

INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<wiki>\[\[[^\]\n]+\]\])"
    r"|(?P<link>\[[^\]\n]+\]\([^)\n]+\))"
    r"|(?P<bold>\*\*[^*\n]+\*\*|__[^_\n]+__)"
    r"|(?P<strike>~~[^~\n]+~~)"
    r"|(?P<mark>==[^=\n]+==)"
    r"|(?P<em>(?<![\w*])\*(?![\s*])[^*\n]+?(?<!\s)\*(?![\w*])|(?<![\w_])_(?![\s_])[^_\n]+?(?<!\s)_(?![\w_]))"
)


def _seg(s: int, e: int, text: str, cls: str = "", replaced: bool = False) -> str:
    c = f' class="{cls}"' if cls else ""
    r = ' data-r="1"' if replaced else ""
    return f'<span data-s="{s}" data-e="{e}"{r}{c}>{html.escape(text)}</span>'


def _inline(raw: str, base: int, start: int, end: int, cls: str = "") -> str:
    """Spans for raw[start:end]; markup characters are hidden, visible text keeps its raw offsets."""
    out: list[str] = []
    pos = start
    for m in INLINE.finditer(raw, start, end):
        if m.start() > pos:
            out.append(_seg(base + pos, base + m.start(), raw[pos:m.start()], cls))
        kind = m.lastgroup
        s, e = m.start(), m.end()
        k = (cls + " " if cls else "")
        if kind == "code":
            out.append(_seg(base + s + 1, base + e - 1, raw[s + 1:e - 1], k + "code"))
        elif kind == "wiki":
            inner = raw[s + 2:e - 2]
            if "|" in inner:
                off = s + 2 + inner.index("|") + 1
                out.append(_seg(base + off, base + e - 2, raw[off:e - 2], k + "link"))
            else:
                out.append(_seg(base + s + 2, base + e - 2, inner, k + "link"))
        elif kind == "link":
            close = raw.index("](", s)
            out.append(_seg(base + s + 1, base + close, raw[s + 1:close], k + "link"))
        elif kind in ("bold", "strike", "mark"):
            out.append(_seg(base + s + 2, base + e - 2, raw[s + 2:e - 2], k + {"bold": "b", "strike": "s", "mark": "hl"}[kind or "bold"]))
        elif kind == "em":
            out.append(_seg(base + s + 1, base + e - 1, raw[s + 1:e - 1], k + "i"))
        pos = e
    if pos < end:
        out.append(_seg(base + pos, base + end, raw[pos:end], cls))
    return "".join(out)


def render_line_html(i: int, raw: str, kind: str) -> str:
    """kind: text | fm | code | fence. Returns the inner HTML and wraps it in a line div."""
    cls = ["ln"]
    inner = ""
    if kind in ("fm", "code", "fence"):
        cls.append(kind)
        inner = _seg(0, len(raw), raw) if raw else ""
    elif _blank(raw):
        cls.append("blank")
    elif HR.match(raw):
        cls.append("hr")
    elif HEADING.match(raw):
        m = re.match(r"^(\s{0,3})(#{1,6})(\s+|$)", raw)
        assert m
        cls.append(f"h{len(m.group(2))}")
        inner = _inline(raw, 0, m.end(), len(raw))
    else:
        pos = 0
        parts = []
        q = re.match(r"^(\s*>\s?)+", raw)
        if q:
            cls.append("quote")
            pos = q.end()
        li = re.match(r"(\s*)([-*+]|\d+[.)])(\s+)(\[( |x|X|/|-)\]\s+)?", raw[pos:])
        if li:
            depth = len(li.group(1).replace("\t", "    ")) // 2
            cls.append("li")
            parts.append(f'<span class="ind" style="width:{depth * 22}px"></span>')
            ms, me = pos + li.start(2), pos + li.end(3)
            marker = "• " if li.group(2) in "-*+" else li.group(2) + " "
            if li.group(4):
                checked = li.group(5) in ("x", "X")
                marker = ("☑ " if checked else "☐ ")
                me = pos + li.end(4)
                if checked:
                    cls.append("done")
            parts.append(_seg(ms, me, marker, "mkr", replaced=True))
            pos = me
        parts.append(_inline(raw, 0, pos, len(raw)))
        inner = "".join(parts)
    return f'<div class="{" ".join(cls)}" data-i="{i}"><span class="no">{i + 1}</span>{inner}</div>'


def line_kinds(lines: list[str]) -> list[str]:
    kinds = ["text"] * len(lines)
    i = 0
    n = len(lines)
    if n and js_trim(lines[0]) == "---":
        j = 1
        while j < n and not re.fullmatch(r"---|\.\.\.", js_trim(lines[j])):
            j += 1
        if j < n:
            for k in range(j + 1):
                kinds[k] = "fm"
            i = j + 1
    while i < n:
        f = FENCE.match(lines[i])
        if f:
            mark = f.group(1)
            kinds[i] = "fence"
            j = i + 1
            while j < n and not js_trim(lines[j]).startswith(mark):
                kinds[j] = "code"
                j += 1
            if j < n:
                kinds[j] = "fence"
            i = j + 1
            continue
        i += 1
    return kinds


# ---------------------------------------------------------------------------------------------
# Document model, measuring, geometry
# ---------------------------------------------------------------------------------------------


@dataclass
class Placed:
    stroke: Stroke
    base: str  # line | space | char | text
    line: int  # resolved anchor line (0-based)
    status: str  # exact | moved | clamped
    char_key: str | None = None
    range_keys: list[str] = field(default_factory=list)


@dataclass
class Doc:
    note_lines: list[str]
    ink: InkFile
    content_width: int
    slots: list[tuple[Space, int]]
    placed: list[Placed]
    char_reqs: list[dict]
    range_reqs: list[dict]


def build_doc(note_lines: list[str], ink: InkFile) -> Doc:
    cw = round(ink.content_width) if ink.content_width > 50 else DEFAULT_CONTENT_WIDTH
    slots = space_slots(note_lines, ink.spaces)
    space_ids = {sp.id for sp, _ in slots}
    n = len(note_lines)
    placed: list[Placed] = []
    char_reqs: list[dict] = []
    range_reqs: list[dict] = []
    for s in ink.strokes:
        line, status = resolve_anchor(note_lines, s.anchor_line, s.anchor_hash)
        if s.space and s.space in space_ids:
            placed.append(Placed(s, "space", line, status))
            continue
        if s.tool == "highlighter" and s.text is not None and n:
            end_line = min(max(line + s.text["endLine"] - s.anchor_line, line), n - 1)
            keys = []
            for ln in range(line, end_line + 1):
                frm = s.text["ch"] if ln == line else 0
                to = s.text["endCh"] if ln == end_line else len(note_lines[ln])
                frm = min(frm, len(note_lines[ln]))
                to = min(max(to, frm), len(note_lines[ln]))
                key = f"r{len(range_reqs)}"
                range_reqs.append({"key": key, "line": ln, "from": frm, "to": to})
                keys.append(key)
            placed.append(Placed(s, "text", line, status, range_keys=keys))
            continue
        if s.char is not None and n:
            cl = min(max(line + s.char["line"] - s.anchor_line, 0), n - 1)
            key = f"c{len(char_reqs)}"
            char_reqs.append({"key": key, "line": cl, "ch": min(s.char["ch"], len(note_lines[cl]))})
            placed.append(Placed(s, "char", line, status, char_key=key))
            continue
        placed.append(Placed(s, "line", line, status))
    return Doc(note_lines, ink, cw, slots, placed, char_reqs, range_reqs)


@dataclass
class Layout:
    lines: dict[int, tuple[float, float]]  # line -> (top, height)
    spaces: dict[str, float]  # space id -> top
    chars: dict[str, tuple[float, float]]  # key -> (x, y) of the character rect top-left
    ranges: dict[str, list[tuple[float, float, float, float]]]  # key -> [(x, y, w, h)]
    words: dict[int, list[tuple[str, int, float, float, float, float]]]  # line -> [(word, ch, x, y, w, h)]
    height: float


CSS = """
:root { --ink:#1f1f1f; --muted:#8a8a8a; --rule:#d9d9d9; }
* { box-sizing: border-box; }
html, body { margin:0; padding:0; background:#ffffff; }
body { font-family: "DejaVu Sans", "Helvetica Neue", Arial, sans-serif; font-size:16px; line-height:1.5; color:var(--ink);
  -webkit-font-smoothing: antialiased; }
#page { position:absolute; left:0; top:0; background:#ffffff; }
#col { position:relative; }
.ln { position:relative; min-height:24px; white-space:pre-wrap; overflow-wrap:anywhere; }
.no { position:absolute; left:calc(-1 * var(--gut, 62px)); width:34px; text-align:right; top:0; font:11px/24px "DejaVu Sans Mono", monospace; color:var(--muted);
  white-space:nowrap; user-select:none; }
.h1 { font-size:26px; line-height:36px; font-weight:700; } .h1 .no { line-height:36px; }
.h2 { font-size:22px; line-height:32px; font-weight:700; } .h2 .no { line-height:32px; }
.h3 { font-size:19px; line-height:28px; font-weight:700; } .h3 .no { line-height:28px; }
.h4, .h5, .h6 { font-weight:700; }
.fm, .code, .fence { font:13.5px/22px "DejaVu Sans Mono", monospace; }
.fm { color:#6b6b6b; background:#f6f6f6; } .fm .no, .code .no, .fence .no { line-height:22px; }
.code { background:#f4f4f4; } .fence { background:#f4f4f4; color:#9a9a9a; }
.quote { border-left:3px solid #c8c8c8; padding-left:12px; color:#444; }
.hr::after { content:""; position:absolute; left:0; right:0; top:11px; border-top:1px solid var(--rule); }
.ind { display:inline-block; }
.mkr { color:#555; }
.done > span[data-s]:not(.mkr) { color:#8a8a8a; text-decoration:line-through; }
.b { font-weight:700; } .i { font-style:italic; } .s { text-decoration:line-through; }
.hl { background:#fff3a3; } .link { color:#2a5db0; }
.code, span.code { font-family:"DejaVu Sans Mono", monospace; }
span.code { font-size:14px; background:#f1f1f1; border-radius:3px; }
.space { position:relative; border:1px dashed #c9c9c9; border-radius:4px; background:#fcfcfc; }
.space .tag { position:absolute; right:6px; top:3px; font:10px/14px "DejaVu Sans Mono", monospace; color:#a0a0a0; }
#hdr { position:fixed; left:0; top:0; height:30px; width:100%; background:#f3f3f3; border-bottom:1px solid #dddddd;
  font:12px/30px "DejaVu Sans Mono", monospace; color:#555; padding:0 14px; white-space:nowrap; overflow:hidden; z-index:5; }
#ink { position:absolute; left:0; top:0; overflow:visible; pointer-events:none; }
"""

MEASURE_JS = r"""
(function(){
  const col = document.getElementById('col');
  const req = JSON.parse(document.getElementById('pl-req').textContent);
  const c0 = col.getBoundingClientRect();
  const rel = (r) => [r.left - c0.left, r.top - c0.top, r.width, r.height];
  const lineDiv = (i) => col.querySelector('.ln[data-i="' + i + '"]');
  function where(div, ch) {
    const spans = Array.from(div.querySelectorAll('span[data-s]'));
    for (const sp of spans) {
      const s = +sp.dataset.s, e = +sp.dataset.e, t = sp.firstChild;
      if (!t) continue;
      if (sp.dataset.r) { if (ch < e) return [t, ch < s ? 0 : 0]; continue; }
      if (ch < s) return [t, 0];
      if (ch < e) return [t, ch - s];
    }
    for (let k = spans.length - 1; k >= 0; k--) { const t = spans[k].firstChild; if (t) return [t, t.length]; }
    return null;
  }
  const out = { lines:{}, spaces:{}, chars:{}, ranges:{}, words:{}, height: col.getBoundingClientRect().height };
  for (const d of col.querySelectorAll('.ln')) {
    const r = rel(d.getBoundingClientRect());
    out.lines[d.dataset.i] = [r[1], r[3]];
    const ws = [];
    for (const sp of d.querySelectorAll('span[data-s]')) {
      const t = sp.firstChild; if (!t) continue;
      const s = +sp.dataset.s, re = /\S+/g; let m;
      while ((m = re.exec(t.data))) {
        const rg = document.createRange(); rg.setStart(t, m.index); rg.setEnd(t, m.index + m[0].length);
        const b = rel(rg.getBoundingClientRect());
        ws.push([m[0], sp.dataset.r ? s : s + m.index, b[0], b[1], b[2], b[3]]);
      }
    }
    out.words[d.dataset.i] = ws;
  }
  for (const d of col.querySelectorAll('.space')) out.spaces[d.dataset.id] = rel(d.getBoundingClientRect())[1];
  for (const c of req.chars) {
    const d = lineDiv(c.line); if (!d) continue;
    const w = where(d, c.ch);
    if (!w) { const r = rel(d.getBoundingClientRect()); out.chars[c.key] = [0, r[1]]; continue; }
    const rg = document.createRange(); rg.setStart(w[0], w[1]); rg.setEnd(w[0], Math.min(w[1] + 1, w[0].length));
    const rects = rg.getClientRects();
    const b = rel(rects.length ? rects[0] : rg.getBoundingClientRect());
    out.chars[c.key] = [b[0], b[1]];
  }
  for (const q of req.ranges) {
    const d = lineDiv(q.line); if (!d) continue;
    const a = where(d, q.from), z = where(d, q.to);
    if (!a || !z) { out.ranges[q.key] = []; continue; }
    const rg = document.createRange(); rg.setStart(a[0], a[1]); rg.setEnd(z[0], z[1]);
    out.ranges[q.key] = Array.from(rg.getClientRects()).filter(r => r.width > 0.5).map(rel);
  }
  const pre = document.createElement('pre'); pre.id = 'pl-layout'; pre.style.display = 'none';
  pre.textContent = JSON.stringify(out); document.body.appendChild(pre);
})();
"""

SHIFT_JS = r"""
(function(){
  const m = /y=([0-9.]+)/.exec(location.hash);
  const y = m ? parseFloat(m[1]) : 0;
  const crop = /c=1/.test(location.hash);
  if (crop) document.getElementById('hdr').style.display = 'none';
  document.getElementById('page').style.top = ((crop ? 0 : HDR) - y) + 'px';
  const h = /p=([0-9]+)/.exec(location.hash);
  if (h && window.PAGES) document.getElementById('hdr').textContent = window.PAGES[+h[1]];
})();
"""


def doc_body_html(doc: Doc, left: float, top: float) -> str:
    kinds = line_kinds(doc.note_lines)
    after: dict[int, list[Space]] = {}
    for sp, disp in doc.slots:
        after.setdefault(disp, []).append(sp)
    parts = []
    for i, raw in enumerate(doc.note_lines):
        parts.append(render_line_html(i, raw, kinds[i]))
        for sp in after.get(i, []):
            parts.append(
                f'<div class="space" data-id="{html.escape(sp.id)}" style="height:{sp.height}px">'
                f'<span class="tag">drawing space</span></div>'
            )
    if not doc.note_lines:
        for sp, _ in doc.slots:
            parts.append(f'<div class="space" data-id="{html.escape(sp.id)}" style="height:{sp.height}px"></div>')
    return (
        f'<div id="page" style="padding:{top}px 0 0 {left}px">'
        f'<div id="col" style="width:{doc.content_width}px; --gut:{max(left - 8, 46)}px">{"".join(parts)}<!--INK--></div></div>'
    )


MAC_APPS = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium")


def find_chrome() -> str | None:
    env = os.environ.get("INKBACK_CHROME")
    if env:
        return env
    cands: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    caches = [HOME / ".cache/ms-playwright", HOME / "Library/Caches/ms-playwright"]
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "0") != "0":
        caches.insert(0, Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).expanduser())
    if local:
        caches.append(Path(local) / "ms-playwright")
    for cache in caches:
        if cache.is_dir():
            cands += sorted(cache.glob("chromium_headless_shell-*/*/chrome-headless-shell"), reverse=True)
            cands += sorted(cache.glob("chromium_headless_shell-*/*/chrome-headless-shell.exe"), reverse=True)
            cands += sorted(cache.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
            cands += sorted(cache.glob("chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"), reverse=True)
            cands += sorted(cache.glob("chromium-*/chrome-win*/chrome.exe"), reverse=True)
    cands += [Path(p) for p in MAC_APPS]
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), local):
        if base:
            cands += [Path(base) / "Google/Chrome/Application/chrome.exe",
                      Path(base) / "Microsoft/Edge/Application/msedge.exe"]
    for c in cands:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome", "msedge"):
        w = shutil.which(name)
        if w:
            return w
    return None


def _chrome_base(chrome: str) -> list[str]:
    args = [chrome, "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--mute-audio", "--allow-file-access-from-files"]
    if "headless-shell" not in chrome:
        args.insert(1, "--headless=new")
    return args


def chrome_timeout_s() -> float:
    """Seconds one Chromium call may run ($INKBACK_CHROME_TIMEOUT_S, default 120)."""
    try:
        return max(1.0, float(os.environ.get("INKBACK_CHROME_TIMEOUT_S", "120")))
    except ValueError:
        return 120.0


def _run_chrome(chrome: str, extra: list[str], workdir: Path, what: str,
                done: Callable[[subprocess.CompletedProcess], bool] | None = None) -> subprocess.CompletedProcess:
    """One headless Chromium call with its own throwaway profile under workdir, in its own process group (POSIX) so
    no helper outlives it. A call past the timeout is killed with its helpers; if
    `done` says its output is already there (Chrome wrote it, then stalled on exit), the result is kept, else it is
    a ReviewError."""
    profile = Path(tempfile.mkdtemp(prefix="chrome-profile-", dir=workdir))  # own profile: no singleton handoff
    args = _chrome_base(chrome) + [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                                   "--disable-extensions", "--use-mock-keychain", "--password-store=basic",
                                   "--disable-background-networking", "--disable-component-update", "--disable-sync"] + extra
    limit = chrome_timeout_s()
    posix = os.name == "posix"
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         start_new_session=posix)  # own process group, so helpers die with it
    try:
        out, err = p.communicate(timeout=limit)
        return subprocess.CompletedProcess(args, p.returncode, out, err)
    except subprocess.TimeoutExpired as e:
        _kill_chrome(p, posix)
        try:
            out, err = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = e.stdout, e.stderr
        dec = lambda b: b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or "")
        r = subprocess.CompletedProcess(args, -9, dec(out), dec(err))
        if done is not None and done(r):
            return r
        tail = r.stderr.strip()[-400:]
        raise ReviewError(f"Chromium {what} did not finish in {limit:g} s ({chrome}); set INKBACK_CHROME_TIMEOUT_S, "
                          "point INKBACK_CHROME at chromium-headless-shell, or render with --layout estimate"
                          + (f"; Chromium stderr: {tail}" if tail else "")) from e
    finally:
        if posix:  # helpers left behind after a normal exit
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)


def _kill_chrome(p: subprocess.Popen, posix: bool) -> None:
    """Kill a Chromium call and every helper it started."""
    if posix:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, check=False, timeout=10)
    with contextlib.suppress(OSError):
        p.kill()


def chrome_measure(html_doc: str, workdir: Path) -> dict:
    chrome = find_chrome()
    if not chrome:
        raise ReviewError("no Chromium found (set INKBACK_CHROME, or install Playwright's chromium-headless-shell)")
    p = workdir / "measure.html"
    p.write_text(html_doc, encoding="utf-8")
    r = _run_chrome(chrome, ["--window-size=1600,1200", "--virtual-time-budget=3000", "--dump-dom", p.as_uri()],
                    workdir, "measure pass", done=lambda r: "</pre>" in r.stdout and 'id="pl-layout"' in r.stdout)
    m = re.search(r'<pre id="pl-layout"[^>]*>(.*?)</pre>', r.stdout, re.DOTALL)
    if not m:
        raise ReviewError(f"Chromium measure pass returned no layout (exit {r.returncode}): {r.stderr.strip()[-400:]}")
    return json.loads(html.unescape(m.group(1)))


def layout_from_raw(raw: dict) -> Layout:
    return Layout(
        lines={int(k): (float(v[0]), float(v[1])) for k, v in raw["lines"].items()},
        spaces={k: float(v) for k, v in raw["spaces"].items()},
        chars={k: (float(v[0]), float(v[1])) for k, v in raw["chars"].items()},
        ranges={k: [(float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in v] for k, v in raw["ranges"].items()},
        words={int(k): [(w[0], int(w[1]), float(w[2]), float(w[3]), float(w[4]), float(w[5])) for w in v] for k, v in raw["words"].items()},
        height=float(raw["height"]),
    )


def measure_html(doc: Doc) -> str:
    req = json.dumps({"chars": doc.char_reqs, "ranges": doc.range_reqs}).replace("</", "<\\/")
    body = doc_body_html(doc, 0, 0)
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><style>{CSS}</style></head><body>{body}"
        f"<script id='pl-req' type='application/json'>{req}</script>"
        f"<script>{MEASURE_JS}</script></body></html>"
    )


@dataclass
class Item:
    placed: Placed
    abs_points: list[tuple[float, float, float]]  # content coords, empty for text highlights
    rects: list[tuple[float, float, float, float]]  # text highlight rects
    bbox: tuple[float, float, float, float]  # x0, y0, x1, y1


def place_items(doc: Doc, lay: Layout) -> list[Item]:
    items = []
    n = len(doc.note_lines)
    for pl in doc.placed:
        s = pl.stroke
        rects: list[tuple[float, float, float, float]] = []
        ox, oy = 0.0, 0.0
        if pl.base == "space":
            oy = lay.spaces.get(s.space or "", 0.0)
        elif pl.base == "char":
            ox, oy = lay.chars.get(pl.char_key or "", (0.0, lay.lines.get(pl.line, (0.0, 0.0))[0]))
            ox += s.char["dx"] if s.char else 0
            oy += s.char["dy"] if s.char else 0
        elif pl.base == "text":
            for k in pl.range_keys:
                rects += lay.ranges.get(k, [])
        else:
            oy = lay.lines.get(min(pl.line, max(n - 1, 0)), (0.0, 0.0))[0]
        pts = [] if pl.base == "text" and rects else [(x + ox, y + oy, p) for x, y, p in s.points]
        if pl.base == "text" and not rects:  # empty range (its text deleted) or unmeasured: draw freehand
            top = lay.lines.get(pl.line, (0.0, 0.0))[0]
            pts = [(x, y + top, p) for x, y, p in s.points]
        half = s.size / 2
        if pts:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            bbox = (min(xs) - half, min(ys) - half, max(xs) + half, max(ys) + half)
        else:
            bbox = (min(r[0] for r in rects), min(r[1] for r in rects), max(r[0] + r[2] for r in rects), max(r[1] + r[3] for r in rects))
        items.append(Item(pl, pts, rects, bbox))
    return items


# ---------------------------------------------------------------------------------------------
# SVG paths (src/smoothing.ts:333-423, src/geometry.ts:55-87)
# ---------------------------------------------------------------------------------------------


def _fmt(n: float) -> str:
    v = math.floor(n * 100 + 0.5) / 100  # JS Math.round, as the plugin's fmt
    return str(int(v)) if v == int(v) else repr(v)


def thin_points(pts: list, min_dist: float) -> list:
    if len(pts) <= 2 or min_dist <= 0:
        return list(pts)
    out = [pts[0]]
    md = min_dist * min_dist
    for p in pts[1:-1]:
        q = out[-1]
        if (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 >= md:
            out.append(p)
    last, q = pts[-1], out[-1]
    if last[0] != q[0] or last[1] != q[1]:
        out.append(last)
    return out


def polyline_path(pts: list) -> str:
    if not pts:
        return ""
    xy = lambda p: f"{_fmt(p[0])} {_fmt(p[1])}"
    d = f"M{xy(pts[0])}"
    if len(pts) == 1:
        return d + f" L{xy(pts[0])}"
    return d + "".join(f" L{xy(p)}" for p in pts[1:])


def curve_path(pts: list) -> str:
    """Quadratic midpoint curve, same string as the plugin's curvePath."""
    if not pts:
        return ""
    xy = lambda x, y: f"{_fmt(x)} {_fmt(y)}"
    d = f"M{xy(pts[0][0], pts[0][1])}"
    for k in range(1, len(pts)):
        p = pts[k]
        if k == 1:
            a = pts[0]
            d += f" L{xy((a[0] + p[0]) / 2, (a[1] + p[1]) / 2)}"
        else:
            c = pts[k - 1]
            d += f" Q{xy(c[0], c[1])} {xy((c[0] + p[0]) / 2, (c[1] + p[1]) / 2)}"
    last = pts[-1]
    return d + f" L{xy(last[0], last[1])}"


def dash_array(s: Stroke) -> str | None:
    if s.tool != "pen" or s.style not in ("dashed", "dotted"):
        return None
    k = max(1.0, s.size / DASH_BASE_WIDTH)
    return f"{_fmt(max(0.5, DASH_LENGTH * k - s.size))} {_fmt(DASH_GAP * k + s.size)}"


def paper_color(color: str, tool: str) -> str:
    """Ink on white paper: "ink", near-black and near-white pen colors print dark (src/inkColor.ts)."""
    if color == "ink":
        return PAPER_INK
    if tool == "highlighter":
        return color
    m = re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", color.strip())
    if m:
        hx = m.group(1)
        if len(hx) == 3:
            hx = "".join(c * 2 for c in hx)
        r, g, b = (int(hx[i:i + 2], 16) for i in (0, 2, 4))
        lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255
        if lum < 0.12 or lum > 0.9:
            return PAPER_INK
    return color


def stroke_svg(it: Item) -> str:
    s = it.placed.stroke
    color = html.escape(paper_color(s.color, s.tool))
    sid = html.escape(s.id)
    if it.rects:
        return "".join(
            f'<rect data-id="{sid}" x="{_fmt(x - 1)}" y="{_fmt(y)}" width="{_fmt(w + 2)}" height="{_fmt(h)}" rx="3" fill="{color}" opacity="{HIGHLIGHTER_ALPHA}"/>'
            for x, y, w, h in it.rects
        )
    pts = it.abs_points
    if s.tool == "pen" and s.style == "notes" and not s.shape and len(pts) > 1 and any(abs(p[2] - DEFAULT_PRESSURE) > 0.005 for p in pts):
        segs = []
        for a, b in itertools.pairwise(pts):
            w = s.size * min(1.5, max(0.3, 0.5 + (a[2] + b[2]) / 2))
            segs.append(
                f'<line x1="{_fmt(a[0])}" y1="{_fmt(a[1])}" x2="{_fmt(b[0])}" y2="{_fmt(b[1])}" stroke-width="{_fmt(w)}"/>'
            )
        return f'<g data-id="{sid}" stroke="{color}" stroke-linecap="round" fill="none">{"".join(segs)}</g>'
    dashed = dash_array(s)
    src = thin_points(pts, DASH_MIN_DISTANCE) if dashed else pts
    d = polyline_path(src) if (s.shape or len(src) == 1) else curve_path(src)
    extra = f' stroke-dasharray="{dashed}"' if dashed else ""
    op = f' opacity="{HIGHLIGHTER_ALPHA}"' if s.tool == "highlighter" else ""
    return (
        f'<path data-id="{sid}" d="{d}" fill="none" stroke="{color}" stroke-width="{_fmt(s.size)}" '
        f'stroke-linecap="round" stroke-linejoin="round"{extra}{op}/>'
    )


def ink_groups(items: list[Item], prior: frozenset[str] | None = None) -> str:
    """Highlighters under pens, as the plugin draws them. Strokes whose ids are in `prior` (ink from earlier rounds)
    are drawn at PRIOR_OPACITY so this round's ink stands out."""
    def layer(sel: list[Item]) -> str:
        hl = "".join(stroke_svg(i) for i in sel if i.placed.stroke.tool == "highlighter")
        pen = "".join(stroke_svg(i) for i in sel if i.placed.stroke.tool != "highlighter")
        return f'<g style="mix-blend-mode:multiply">{hl}</g><g>{pen}</g>'
    if not prior:
        return layer(items)
    old = [i for i in items if i.placed.stroke.id in prior]
    new = [i for i in items if i.placed.stroke.id not in prior]
    return f'<g class="prior" opacity="{PRIOR_OPACITY}">{layer(old)}</g><g class="new">{layer(new)}</g>'


def ink_svg(items: list[Item], width: float, height: float, prior: frozenset[str] | None = None) -> str:
    return (
        f'<svg id="ink" xmlns="http://www.w3.org/2000/svg" width="{_fmt(width)}" height="{_fmt(height)}">'
        f'{ink_groups(items, prior)}</svg>'
    )


# ---------------------------------------------------------------------------------------------
# Text-model layout and SVG pages (no browser)
# ---------------------------------------------------------------------------------------------

SANS = "'DejaVu Sans', 'Helvetica Neue', Arial, sans-serif"
MONO = "'DejaVu Sans Mono', monospace"
SANS_ADVANCE = 0.56  # mean advance of DejaVu Sans, in em
MONO_ADVANCE = 0.602  # DejaVu Sans Mono advance, in em
CROP_PAD = 28.0  # px of context above and below a cluster in its close-up
PRIOR_OPACITY = 0.4  # ink from earlier rounds, when a render is told which strokes are old


@dataclass(frozen=True)
class LineStyle:
    size: float  # font size, px
    height: float  # one row, px
    bold: bool = False
    mono: bool = False
    fill: str = "#1f1f1f"
    background: str | None = None
    indent: float = 0.0
    quote: bool = False
    rule: bool = False


def line_style(raw: str, kind: str) -> LineStyle:
    """The CSS above, reduced to what the estimator and the SVG writer need for one line."""
    if kind == "fm":
        return LineStyle(13.5, 22, mono=True, fill="#6b6b6b", background="#f6f6f6")
    if kind in ("code", "fence"):
        return LineStyle(13.5, 22, mono=True, fill="#9a9a9a" if kind == "fence" else "#1f1f1f", background="#f4f4f4")
    if HR.match(raw):
        return LineStyle(16, 24, rule=True)
    m = re.match(r"^\s{0,3}(#{1,6})(\s+|$)", raw)
    if m and HEADING.match(raw):
        lvl = len(m.group(1))
        size, height = {1: (26, 36), 2: (22, 32), 3: (19, 28)}.get(lvl, (16, 24))
        return LineStyle(size, height, bold=True)
    q = re.match(r"^(\s*>\s?)+", raw)
    if q:
        return LineStyle(16, 24, fill="#444444", indent=15, quote=True)
    return LineStyle(16, 24)


def _hidden_prefix(raw: str, kind: str) -> int:
    """Characters the HTML view does not show at the start of a line: heading hashes and quote markers."""
    if kind != "text":
        return 0
    m = re.match(r"^\s{0,3}#{1,6}(\s+|$)", raw)
    if m and HEADING.match(raw):
        return m.end()
    q = re.match(r"^(\s*>\s?)+", raw)
    return q.end() if q else 0


def _shown_word(tok: str, first: bool, raw: str) -> str:
    """A word as the HTML view shows it: list markers as bullets and boxes, inline markup stripped."""
    if tok.isspace():
        return ""
    if first and tok in ("-", "*", "+") and re.match(r"^\s*[-*+]\s", raw):
        return "\u2022"
    if tok in ("[x]", "[X]"):
        return "\u2611"
    if tok in ("[", "[/]", "[-]") and re.match(r"^\s*[-*+]\s+\[[ /-]\]", raw):
        return "\u2610"
    if tok == "]" and re.match(r"^\s*[-*+]\s+\[ \]", raw):
        return ""
    return tok.strip("`*") or tok


def estimate_layout(doc: Doc) -> dict:
    """A layout in the measurer's raw shape, computed from the text alone: fixed per-style advances and greedy word
    wrap at the column width. Anchors, clusters and line numbers come from the text model either way; only pixel
    positions are approximate, and ink is placed on this same layout, so marks stay on their words."""
    kinds = line_kinds(doc.note_lines)
    after: dict[int, list[Space]] = {}
    for sp, d in doc.slots:
        after.setdefault(d, []).append(sp)
    width = float(doc.content_width)
    y = 0.0
    lines: dict[str, list[float]] = {}
    spaces: dict[str, float] = {}
    words: dict[str, list[list[Any]]] = {}
    pos: dict[int, list[tuple[float, float]]] = {}  # line -> per char (x, y), plus one past the end
    for i, raw in enumerate(doc.note_lines):
        st = line_style(raw, kinds[i])
        adv = st.size * (MONO_ADVANCE if st.mono else SANS_ADVANCE)
        x, row = st.indent, 0
        cps: list[tuple[float, float]] = []
        ws: list[list[Any]] = []
        hide = _hidden_prefix(raw, kinds[i])
        for _ in range(hide):
            cps.append((x, y))
        for m in re.finditer(r"\S+|\s+", raw[hide:]):
            tok = m.group(0)
            w = len(tok) * adv
            if not tok.isspace() and x > st.indent and x + w > width:
                x, row = st.indent, row + 1
            start = (x, row)
            for _ in tok:
                if x + adv > width + 0.01 and x > st.indent and not tok.isspace():
                    x, row = st.indent, row + 1
                cps.append((x, y + row * st.height))
                x += adv
            shown = _shown_word(tok, m.start() == 0 and hide == 0 and kinds[i] == "text", raw)
            if shown:
                ws.append([shown, hide + m.start(), start[0], y + start[1] * st.height + 2, min(w, width - start[0]),
                           st.height - 4])
        cps.append((x, y + row * st.height))
        pos[i] = cps
        h = (row + 1) * st.height
        lines[str(i)] = [y, h]
        words[str(i)] = ws
        y += h
        for sp in after.get(i, []):
            spaces[sp.id] = y
            y += sp.height
    if not doc.note_lines:
        for sp, _ in doc.slots:
            spaces[sp.id] = y
            y += sp.height

    def at(line: int, ch: int) -> tuple[float, float]:
        cps = pos.get(line) or [(0.0, lines.get(str(line), [0.0])[0])]
        return cps[max(0, min(ch, len(cps) - 1))]

    chars = {c["key"]: [at(c["line"], c["ch"])[0], at(c["line"], c["ch"])[1] + 2] for c in doc.char_reqs}
    ranges: dict[str, list[list[float]]] = {}
    for q in doc.range_reqs:
        rects: list[list[float]] = []
        rh = line_style(doc.note_lines[q["line"]], kinds[q["line"]]).height if q["line"] < len(kinds) else 24
        for ch in range(q["from"], q["to"]):
            (x0, y0), (x1, y1) = at(q["line"], ch), at(q["line"], ch + 1)
            right = x1 if y1 == y0 else x0 + (x1 - x0 if x1 > x0 else 8)
            if rects and rects[-1][1] == y0 + 2:
                rects[-1][2] = right - rects[-1][0]
            else:
                rects.append([x0, y0 + 2, right - x0, rh - 4])
        ranges[q["key"]] = [r for r in rects if r[2] > 0.5]
    return {"lines": lines, "spaces": spaces, "chars": chars, "ranges": ranges, "words": words, "height": y}


def _attr(v: str) -> str:
    return html.escape(v, quote=True)


def svg_content(doc: Doc, lay: Layout, items: list[Item], left: float, top: float,
                prior: frozenset[str] | None = None) -> str:
    """Note text and ink as SVG, in page coordinates. Each word sits on its measured box (textLength), so the text
    lines up with the ink whether the layout came from Chromium or from estimate_layout."""
    kinds = line_kinds(doc.note_lines)
    cw = doc.content_width
    out: list[str] = []
    for i, raw in enumerate(doc.note_lines):
        t, h = lay.lines.get(i, (0.0, 0.0))
        st = line_style(raw, kinds[i])
        y = top + t
        if st.background:
            out.append(f'<rect x="{_fmt(left)}" y="{_fmt(y)}" width="{cw}" height="{_fmt(h)}" fill="{st.background}"/>')
        if st.quote:
            out.append(f'<rect x="{_fmt(left)}" y="{_fmt(y)}" width="3" height="{_fmt(h)}" fill="#c8c8c8"/>')
        if st.rule:
            out.append(f'<line x1="{_fmt(left)}" y1="{_fmt(y + 11.5)}" x2="{_fmt(left + cw)}" y2="{_fmt(y + 11.5)}" '
                       f'stroke="#d9d9d9"/>')
        base = st.height * 0.5 + st.size * 0.36
        out.append(f'<text x="{_fmt(left - 28)}" y="{_fmt(y + st.height * 0.5 + 4)}" text-anchor="end" font-size="11" '
                   f'font-family="{MONO}" fill="#8a8a8a">{i + 1}</text>')
        fam = MONO if st.mono else SANS
        weight = ' font-weight="700"' if st.bold else ""
        for w, _ch, x, wy, ww, wh in lay.words.get(i, []):
            row_top = wy - 2 if wh < st.height else wy
            fit = f' textLength="{_fmt(ww)}" lengthAdjust="spacingAndGlyphs"' if ww > 0.5 else ""
            out.append(f'<text x="{_fmt(left + x)}" y="{_fmt(top + row_top + base)}" font-size="{_fmt(st.size)}" '
                       f'font-family="{fam}"{weight} fill="{st.fill}"{fit}>{html.escape(w)}</text>')
    for sp, _ in doc.slots:
        sy = lay.spaces.get(sp.id)
        if sy is not None:
            out.append(f'<rect x="{_fmt(left + 0.5)}" y="{_fmt(top + sy + 0.5)}" width="{cw - 1}" height="{sp.height - 1}" '
                       f'rx="4" fill="#fcfcfc" stroke="#c9c9c9" stroke-dasharray="4 3"/>')
    out.append(f'<g transform="translate({_fmt(left)},{_fmt(top)})">{ink_groups(items, prior)}</g>')
    return "".join(out)


def svg_page(content: str, page_w: float, y0: float, y1: float, total_h: float, header: str | None) -> str:
    """One page: a viewBox over the band [y0, y1) of the full drawing, under a header bar when header is given."""
    hh = HEADER_H if header is not None else 0
    vb_y = y0 - hh
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{_fmt(page_w)}" height="{_fmt(hh + y1 - y0)}" '
             f'viewBox="0 {_fmt(vb_y)} {_fmt(page_w)} {_fmt(hh + y1 - y0)}">',
             f'<rect x="0" y="{_fmt(min(0.0, vb_y))}" width="{_fmt(page_w)}" height="{_fmt(total_h + hh)}" fill="#ffffff"/>',
             content]
    if header is not None:
        parts.append(f'<rect x="0" y="{_fmt(vb_y)}" width="{_fmt(page_w)}" height="{HEADER_H}" fill="#f3f3f3"/>'
                     f'<line x1="0" y1="{_fmt(y0 - 0.5)}" x2="{_fmt(page_w)}" y2="{_fmt(y0 - 0.5)}" stroke="#dddddd"/>'
                     f'<text x="14" y="{_fmt(vb_y + 19)}" font-size="12" font-family="{MONO}" '
                     f'fill="#555555">{html.escape(header)}</text>')
    parts.append("</svg>\n")
    return "".join(parts)


# ---------------------------------------------------------------------------------------------
# Clusters, line mapping, pages
# ---------------------------------------------------------------------------------------------

CLUSTER_PAD = 10.0


def _overlap(a: tuple, b: tuple, pad: float = 0.0) -> bool:
    return a[0] - pad <= b[2] and b[0] - pad <= a[2] and a[1] - pad <= b[3] and b[1] - pad <= a[3]


def stroke_hint(it: Item, content_width: float) -> str:
    s = it.placed.stroke
    if it.rects:
        return "text highlight"
    if s.tool == "highlighter":
        return "highlight"
    if s.shape:
        return s.shape
    x0, y0, x1, y1 = it.bbox
    if x1 < 0 or x0 > content_width:
        return "margin ink"
    w, h = x1 - x0, y1 - y0
    if len(it.abs_points) > 2:
        a, b = it.abs_points[0], it.abs_points[-1]
        closed = math.hypot(a[0] - b[0], a[1] - b[1]) < 0.25 * max(w, h) and w > 14 and h > 10
        if closed:
            return "closed loop (circle-like)"
    if w > 24 and h < 0.45 * w and h < 16:
        return "horizontal line"
    return "freehand"


def cluster_items(items: list[Item]) -> list[list[int]]:
    """Union strokes whose padded boxes touch, within the same space (or both outside spaces)."""
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            si, sj = items[i].placed, items[j].placed
            same_area = (si.base == "space") == (sj.base == "space") and (si.base != "space" or si.stroke.space == sj.stroke.space)
            if same_area and _overlap(items[i].bbox, items[j].bbox, CLUSTER_PAD):
                parent[find(i)] = find(j)
    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)
    return sorted(groups.values(), key=lambda g: (min(items[i].bbox[1] for i in g), min(items[i].bbox[0] for i in g)))


def lines_in_band(lay: Layout, y0: float, y1: float) -> list[int]:
    return sorted(i for i, (t, h) in lay.lines.items() if t < y1 and t + h > y0)


def words_under(lay: Layout, bbox: tuple[float, float, float, float]) -> list[dict]:
    """Words the ink marks: half the word's height inside the box and its centre inside it horizontally.

    A thin mark (underline, strike-through) also claims the words just above it, so an underline
    drawn below a line names that line's words.
    """
    x0, y0, x1, y1 = bbox
    thin = (y1 - y0) < 16
    top, bot = (y0 - 22, y1 + 4) if thin else (y0 - 4, y1 + 4)
    out = []
    for ln in sorted(lay.words):
        for w, ch, wx, wy, ww, wh in lay.words[ln]:
            if wh <= 0 or not (x0 - 4 <= wx + ww / 2 <= x1 + 4):
                continue
            ov = min(bot, wy + wh) - max(top, wy)
            if ov >= 0.5 * wh:
                out.append({"line": ln + 1, "ch": ch, "word": w})
    return out


def paginate(total_h: float, boundaries: list[float], avoid: list[tuple[float, float]], page_h: float = PAGE_MAX_H) -> list[tuple[float, float]]:
    """Split [0, total_h) into slices no taller than page_h, cutting at boundaries outside `avoid` bands when possible."""
    pages = []
    start = 0.0
    bs = sorted({b for b in boundaries if 0 < b < total_h})
    while total_h - start > page_h:
        limit = start + page_h
        ok = [b for b in bs if start + page_h * 0.4 < b <= limit and not any(a0 < b < a1 for a0, a1 in avoid)]
        anyb = [b for b in bs if start < b <= limit]
        cut = ok[-1] if ok else (anyb[-1] if anyb else limit)
        if total_h - cut < page_h * 0.15:
            # avoid a sliver last page (padding only): cut earlier so the tail keeps its last lines
            earlier = [b for b in ok if b < cut and total_h - b <= page_h]
            roomy = [b for b in earlier if total_h - b >= page_h * 0.15]
            if roomy or earlier:
                cut = (roomy or earlier)[-1]
        pages.append((start, cut))
        start = cut
    pages.append((start, total_h))
    return pages


def snippet(text: str, n: int = 160) -> str:
    t = js_trim(text)
    return t if len(t) <= n else t[: n - 1] + "…"


# ---------------------------------------------------------------------------------------------
# Vault paths
# ---------------------------------------------------------------------------------------------


def sanitize_folder(v: Any, fallback: str) -> str:
    if not isinstance(v, str):
        return fallback
    parts = [s.strip() for s in v.replace("\\", "/").split("/")]
    parts = [s for s in parts if s not in ("", ".")]
    if not parts or any(s.startswith(".") for s in parts) or ".." in parts:
        return fallback
    return "/".join(parts)


def ink_folder(vault: Path) -> str:
    """The plugin's inkFolder setting from its synced data.json, else the default."""
    cfg = vault / ".obsidian" / "plugins" / PLUGIN_ID / "data.json"
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_INK_FOLDER
    return sanitize_folder(data.get("inkFolder") if isinstance(data, dict) else None, DEFAULT_INK_FOLDER)


def note_vault_path(note: str | Path, vault: Path) -> str:
    """Vault-relative POSIX path of a note given as absolute, cwd-relative or vault-relative."""
    p = Path(note).expanduser()
    cands = [p] if p.is_absolute() else [Path.cwd() / p, vault / p]
    vr = vault.resolve()
    for c in cands:
        try:
            rel = c.resolve().relative_to(vr) if c.exists() else None
        except ValueError:
            rel = None
        if rel is not None:
            return rel.as_posix()
        # keep the path unresolved too, for a symlinked vault
        try:
            if c.exists():
                return c.absolute().relative_to(vault.absolute()).as_posix()
        except ValueError:
            pass
    if p.is_absolute():
        raise ReviewError(f"{note} is not inside the vault {vault}")
    raise ReviewError(f"note not found: {note} (looked in {Path.cwd()} and {vault})")


def sidecar_rel(note_rel: str, folder: str) -> str:
    return f"{folder}/{note_rel}.json"  # src/store.ts:200-203


def default_editor(vault: Path) -> Any:
    """The editor adapter the vault's config names (Pencil Layer when nothing is configured)."""
    from . import config as _config
    from .adapters.registry import get_editor

    cfg = _config.load(vault=vault)
    return get_editor(vault, cfg.editor, cfg.editor_options)


def _rel_to(p: Path, root: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def _from_ctx(ctx: Any, vault: Path | None, editor: Any) -> tuple[Path | None, Any]:
    """Vault and editor from an inkback.Context when the caller did not pass them."""
    if ctx is None:
        return vault, editor
    return vault or ctx.vault, editor or ctx.editor


def resolve(note: str | Path, vault: Path | None = None, editor: Any = None, ctx: Any = None) -> dict:
    vault, editor = _from_ctx(ctx, vault, editor)
    vault = vault or vault_root()
    editor = editor or default_editor(vault)
    rel = note_vault_path(note, vault)
    path = editor.resolve_sidecar(rel)
    folder = getattr(editor, "folder", None) or _rel_to(path.parent, vault)
    return {"vault": str(vault), "note": rel, "editor": editor.name, "ink_folder": folder, "sidecar": _rel_to(path, vault),
            "sidecar_path": str(path), "exists": path.is_file()}


def slugify(rel: str) -> str:
    stem = Path(rel).stem
    s = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    return s or "note"


def note_key(rel: str) -> str:
    """slugify(rel) plus a short hash of the full vault-relative path: unique per note, stable across runs."""
    return f"{slugify(rel)}-{hashlib.sha1(rel.encode('utf-8')).hexdigest()[:6]}"


def _render_slug(rel: str, out: Path) -> str:
    """File prefix in `out`: the plain slug, unless an earlier render of another note with the same stem holds it."""
    slug = slugify(rel)
    prev = out / f"{slug}.anchored.json"
    if prev.is_file():
        try:
            other = json.loads(prev.read_text(encoding="utf-8")).get("note")
        except (OSError, ValueError, AttributeError):
            other = None
        if other is not None and other != rel:
            return note_key(rel)
    return slug


# ---------------------------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------------------------


def render(
    note: str | Path,
    out_dir: Path | None = None,
    vault: Path | None = None,
    measurer: Callable[[str, Path], dict] | None = None,
    screenshot: bool = True,
    page_h: float = PAGE_MAX_H,
    editor: Any = None,
    fmt: str = "auto",
    crops: bool = False,
    prior_strokes: Iterable[str] | None = None,
    layout: str = "auto",
    ctx: Any = None,
) -> dict:
    """Render a note and its ink to pages plus anchored.json.

    fmt: "png" (Chromium measure + screenshots), "svg" (vector pages; Chromium measures when present, else
    estimate_layout), "both", or "auto" (PNG when Chromium is found and screenshot is on, else SVG).
    crops: also write one close-up per ink cluster ({slug}.cN.png or .svg).
    prior_strokes: stroke ids from earlier rounds; those strokes are drawn faded and clusters say which ink is new.
    layout: "chromium", "estimate" (text model, no browser) or "auto" (Chromium when found and it answers, else the estimate). PNG needs Chromium.
    ctx: an inkback.Context; supplies the vault and editor when they are not given.
    """
    if fmt not in ("auto", "png", "svg", "both"):
        raise ReviewError(f"render format must be auto, png, svg or both, got {fmt!r}")
    if layout not in ("auto", "chromium", "estimate"):
        raise ReviewError(f"render layout must be auto, chromium or estimate, got {layout!r}")
    vault, editor = _from_ctx(ctx, vault, editor)
    vault = vault or vault_root()
    editor = editor or default_editor(vault)
    info = resolve(note, vault, editor)
    note_text = editor.read_document(info["note"])
    lines = split_lines(note_text)
    side_text = editor.read_ink(info["note"])
    ink = parse_ink(side_text)
    out = Path(out_dir) if out_dir else state_dir() / "renders" / note_key(info["note"])
    out.mkdir(parents=True, exist_ok=True)
    slug = _render_slug(info["note"], out)
    for pat in (f"{slug}.p*.png", f"{slug}.p*.svg", f"{slug}.c*.png", f"{slug}.c*.svg"):
        for old in out.glob(pat):
            old.unlink()
    chrome = None if layout == "estimate" and fmt in ("auto", "svg") else find_chrome()
    if layout == "chromium" and chrome is None:
        raise ReviewError("layout chromium asked for, but no Chromium found (set INKBACK_CHROME)")
    want_png = fmt in ("png", "both") or (fmt == "auto" and screenshot and chrome is not None)
    want_svg = fmt in ("svg", "both") or (fmt == "auto" and not want_png)
    if want_png and not screenshot:
        want_png = False
        want_svg = True
    if want_png and chrome is None:
        raise ReviewError("no Chromium found for PNG pages (set INKBACK_CHROME, install Playwright's "
                          "chromium-headless-shell, or render with --format svg)")
    prior = frozenset(str(x) for x in prior_strokes) if prior_strokes is not None else None

    doc = build_doc(lines, ink)
    with tempfile.TemporaryDirectory(prefix="inkback-") as td:
        work = Path(td)
        if measurer is not None:
            engine, raw = "custom", measurer(measure_html(doc), work)
        elif chrome is not None and layout != "estimate":
            try:
                engine, raw = "chromium", chrome_measure(measure_html(doc), work)
            except ReviewError:
                if layout == "chromium" or want_png:
                    raise
                engine, raw = "estimate", estimate_layout(doc)
        else:
            engine, raw = "estimate", estimate_layout(doc)
        lay = layout_from_raw(raw)
        items = place_items(doc, lay)

        # page frame: room for ink outside the column
        xs0 = min([0.0] + [i.bbox[0] for i in items])
        xs1 = max([float(doc.content_width)] + [i.bbox[2] for i in items])
        left = max(MIN_LEFT, -xs0 + 60)
        right = max(MIN_RIGHT, xs1 - doc.content_width + 24)
        page_w = math.ceil(left + doc.content_width + right)
        ys0 = min([0.0] + [i.bbox[1] for i in items])
        top = max(PAD_TOP, -ys0 + 16)
        content_h = max([lay.height] + [i.bbox[3] for i in items])
        total_h = math.ceil(top + content_h + PAD_BOTTOM)

        groups = cluster_items(items)
        bounds = [top + t + h for t, h in lay.lines.values()] + [top + t for t, _ in lay.lines.values()]
        bounds += [top + t for t in lay.spaces.values()]
        avoid = [(top + min(items[i].bbox[1] for i in g), top + max(items[i].bbox[3] for i in g)) for g in groups]
        pages = paginate(total_h, bounds, avoid, page_h)

        def page_of(y: float) -> int:
            for k, (a, b) in enumerate(pages):
                if a <= top + y < b:
                    return k + 1
            return len(pages)

        page_meta: list[dict[str, Any]] = []
        px_scale = SCALE if want_png else 1  # PNG pages are 2x; an SVG page is sized in CSS pixels
        for k, (a, b) in enumerate(pages):
            ls = lines_in_band(lay, a - top, b - top)
            page_meta.append({
                "index": k + 1,
                "png": f"{slug}.p{k + 1}.png" if want_png else None,
                "svg": f"{slug}.p{k + 1}.svg" if want_svg else None,
                "lines": [ls[0] + 1, ls[-1] + 1] if ls else [],
                "y": [round(a, 1), round(b, 1)],
                "width_px": page_w * px_scale,
                "height_px": math.ceil(HEADER_H + (b - a)) * px_scale,
            })

        # anchored index
        line_text = lambda i: lines[i] if 0 <= i < len(lines) else ""
        clusters = []
        bands: list[tuple[float, float]] = []
        for ci, g in enumerate(groups):
            its = [items[i] for i in g]
            x0 = min(i.bbox[0] for i in its)
            y0 = min(i.bbox[1] for i in its)
            x1 = max(i.bbox[2] for i in its)
            y1 = max(i.bbox[3] for i in its)
            in_space = its[0].placed.base == "space"
            touched = lines_in_band(lay, y0, y1)
            words = [] if in_space else words_under(lay, (x0, y0, x1, y1))
            covered = sorted({w["line"] - 1 for w in words}) or touched
            hl_text = []
            for it in its:
                st = it.placed.stroke
                if it.rects and st.text:
                    for k in it.placed.range_keys:
                        rq = next(r for r in doc.range_reqs if r["key"] == k)
                        hl_text.append(lines[rq["line"]][rq["from"]:rq["to"]])
            anchor_lines = sorted({it.placed.line + 1 for it in its})
            entry: dict[str, Any] = {
                "id": f"c{ci + 1}",
                "page": page_of(y0),
                "lines": [n + 1 for n in covered] if not in_space else [],
                "touches_lines": [n + 1 for n in touched] if not in_space else [],
                "anchor_lines": anchor_lines,
                "anchor_status": sorted({it.placed.status for it in its}),
                "in_space": its[0].placed.stroke.space if in_space else None,
                "position": "margin" if (x1 < 0 or x0 > doc.content_width) else ("drawing space" if in_space else "over text"),
                "hints": [stroke_hint(it, doc.content_width) for it in its],
                "tools": sorted({it.placed.stroke.tool for it in its}),
                "colors": sorted({it.placed.stroke.color for it in its}),
                "stroke_ids": [it.placed.stroke.id for it in its],
                "new_strokes": sum(1 for it in its if prior is None or it.placed.stroke.id not in prior),
                "bbox": [round(x0, 1), round(y0, 1), round(x1 - x0, 1), round(y1 - y0, 1)],
                "words_under": words[:40],
                "highlighted_text": hl_text,
                "text": {str(n + 1): snippet(line_text(n)) for n in (covered if not in_space else [a - 1 for a in anchor_lines])},
            }
            if in_space:
                disp = next((d for sp, d in doc.slots if sp.id == entry["in_space"]), None)
                entry["after_line"] = disp + 1 if disp is not None else None
                if disp is not None:
                    entry["text"] = {str(disp + 1): snippet(line_text(disp))}
            entry["new"] = entry["new_strokes"] > 0
            band = (round(max(0.0, top + y0 - CROP_PAD), 1), round(min(float(total_h), top + y1 + CROP_PAD), 1))
            bands.append(band)
            entry["crop"] = {"y": list(band),
                             "png": f"{slug}.c{ci + 1}.png" if crops and want_png else None,
                             "svg": f"{slug}.c{ci + 1}.svg" if crops and want_svg else None}
            clusters.append(entry)

        anchored = {
            "tool": "inkback",
            "note": info["note"],
            "sidecar": info["sidecar"],
            "sidecar_exists": side_text is not None,
            "sidecar_sha256": hashlib.sha256(side_text.encode("utf-8")).hexdigest() if side_text is not None else None,
            "sidecar_malformed": ink.malformed,
            "strokes_dropped": ink.dropped,
            "ink_version": ink.version,
            "layout_engine": engine,
            "formats": [f for f, on in (("png", want_png), ("svg", want_svg)) if on],
            "prior_strokes": len(prior) if prior is not None else None,
            "content_width": doc.content_width,
            "rendered_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "line_numbers": "1-based, as in the PNG gutter and in Obsidian",
            "strokes": len(ink.strokes),
            "spaces": [
                {"id": sp.id, "after_line": d + 1, "end": sp.after is None, "height": sp.height,
                 "strokes": sum(1 for p in doc.placed if p.base == "space" and p.stroke.space == sp.id)}
                for sp, d in doc.slots
            ],
            "pages": page_meta,
            "clusters": clusters,
        }

        # final html + screenshots
        svg = ink_svg(items, doc.content_width, content_h, prior)
        body = doc_body_html(doc, left, top).replace("<!--INK-->", svg)
        n_pages = len(pages)
        headers = []
        for pm in page_meta:
            lr = f"lines {pm['lines'][0]}-{pm['lines'][1]}" if pm["lines"] else "no text lines"
            headers.append(f"{info['note']}  |  page {pm['index']}/{n_pages}  |  {lr}  |  {len(ink.strokes)} strokes")
        final = (
            f"<!doctype html><html><head><meta charset='utf-8'><style>{CSS}</style></head><body>"
            f"<div id='hdr'></div>{body}<script>const HDR={HEADER_H}; window.PAGES={json.dumps(headers)};"
            f"{SHIFT_JS}</script></body></html>"
        )
        (out / f"{slug}.render.html").write_text(final, encoding="utf-8")
        pngs: list[str] = []
        svgs: list[str] = []
        crop_files: list[str] = []
        if want_svg:
            content = svg_content(doc, lay, items, left, top, prior)
            for k, (a, b) in enumerate(pages):
                p = out / page_meta[k]["svg"]
                p.write_text(svg_page(content, page_w, a, b, total_h, headers[k]), encoding="utf-8")
                svgs.append(str(p))
            if crops:
                for ci, (a, b) in enumerate(bands):
                    p = out / f"{slug}.c{ci + 1}.svg"
                    p.write_text(svg_page(content, page_w, a, b, total_h, None), encoding="utf-8")
                    if not want_png:
                        crop_files.append(str(p))
        if want_png:
            assert chrome is not None
            src = work / "render.html"
            src.write_text(final, encoding="utf-8")
            for k, (a, b) in enumerate(pages):
                png = out / page_meta[k]["png"]
                h = math.ceil(HEADER_H + (b - a))
                url = src.as_uri() + f"#y={a}&p={k}"
                r = _run_chrome(chrome, [f"--force-device-scale-factor={SCALE}", f"--window-size={page_w},{h}",
                                         "--virtual-time-budget=2000", f"--screenshot={png}", url],
                                work, f"screenshot of page {k + 1}", done=lambda r, png=png: png.is_file())
                if not png.is_file():
                    raise ReviewError(f"screenshot failed for page {k + 1}: {r.stderr.strip()[-400:]}")
                pngs.append(str(png))
            for ci, (a, b) in enumerate(bands if crops else []):
                png = out / f"{slug}.c{ci + 1}.png"
                url = src.as_uri() + f"#y={a}&c=1"
                r = _run_chrome(chrome, [f"--force-device-scale-factor={SCALE}", f"--window-size={page_w},{math.ceil(b - a)}",
                                         "--virtual-time-budget=2000", f"--screenshot={png}", url],
                                work, f"screenshot of cluster c{ci + 1}", done=lambda r, png=png: png.is_file())
                if not png.is_file():
                    raise ReviewError(f"crop screenshot failed for cluster c{ci + 1}: {r.stderr.strip()[-400:]}")
                crop_files.append(str(png))
        aj = out / f"{slug}.anchored.json"
        atomic_write(aj, json.dumps(anchored, indent=2, ensure_ascii=False) + "\n")
    return {"anchored": str(aj), "pngs": pngs, "svgs": svgs, "crops": crop_files, "pages": len(pages),
            "clusters": len(clusters), "new_clusters": sum(1 for c in clusters if c["new"]), "strokes": len(ink.strokes),
            "layout_engine": engine, "sidecar_exists": side_text is not None, "malformed": ink.malformed, "out": str(out)}


# ---------------------------------------------------------------------------------------------
# pending
# ---------------------------------------------------------------------------------------------


def _seen_path() -> Path:
    return state_dir() / "seen.json"


def load_seen() -> dict:
    try:
        d = json.loads(_seen_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_seen(d: dict) -> None:
    p = _seen_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(p)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scan(vault: Path | None = None, editor: Any = None, ctx: Any = None) -> list[dict]:
    vault, editor = _from_ctx(ctx, vault, editor)
    vault = vault or vault_root()
    from .loop import read_ink_text

    editor = editor or default_editor(vault)
    seen = load_seen()
    rows = []
    for cand in editor.list_ink_candidates():
        p, side, note = cand.sidecar, cand.key, cand.note
        sha = _sha(p)
        prev = seen.get(side)
        status = "new" if prev is None else ("modified" if prev.get("sha256") != sha else "seen")
        ink = parse_ink(read_ink_text(editor, note, p))
        rows.append({
            "note": note,
            "sidecar": side,
            "status": status,
            "note_exists": (vault / note).is_file(),
            "strokes": len(ink.strokes),
            "spaces": len(ink.spaces),
            "malformed": ink.malformed,
            "mtime": _dt.datetime.fromtimestamp(p.stat().st_mtime).astimezone().isoformat(timespec="seconds"),
            "sha256": sha,
        })
    return rows


pending_rows = scan


def mark_seen(notes: list[str], vault: Path | None = None, editor: Any = None) -> list[str]:
    vault = vault or vault_root()
    editor = editor or default_editor(vault)
    seen = load_seen()
    done = []
    for n in notes:
        info = resolve(n, vault, editor)
        p = Path(info["sidecar_path"])
        if not p.is_file():
            raise ReviewError(f"no ink sidecar for {info['note']} (expected {info['sidecar']})")
        seen[info["sidecar"]] = {"sha256": _sha(p), "seen_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")}
        done.append(info["sidecar"])
    save_seen(seen)
    return done


# ---------------------------------------------------------------------------------------------
# queue
# ---------------------------------------------------------------------------------------------

REVIEW_DIR = "Review"
def atomic_write(path: Path, text: str) -> None:
    """Temp file beside the target (dot-prefixed, so Obsidian Sync never picks it up), then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}-{threading.get_ident()}.inkback-tmp"  # unique per writer
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = None
    with tmp.open("w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if mode is not None:
        os.chmod(tmp, mode)
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


QUEUE_NOTE = "Review-Queue.md"
QUEUE_HEADER = """---
tags: [review-queue]
---
# Review queue

Plans waiting for Apple Pencil review. Open one, mark it up with Pencil Layer, and the agent answers under your ink.

## Waiting
"""


def link_target(rel: str) -> str:
    """The wikilink target for a vault-relative note: `.md` drops its extension, any other file keeps it."""
    return rel[:-3] if rel.endswith(".md") else rel


def queue(note: str | Path, title: str | None = None, vault: Path | None = None, now: _dt.datetime | None = None,
          owner: str | None = None, fmap: Any = None, note_exts: tuple[str, ...] = (".md",), editor: Any = None) -> dict:
    """Stamp review frontmatter on a note and list it on the review queue. Pass the configured `editor` so an
    already-inked note keeps its anchors through the stamp."""
    vault = vault or vault_root()
    src = Path(note).expanduser()
    review = vault / REVIEW_DIR
    review.mkdir(parents=True, exist_ok=True)
    try:
        rel = note_vault_path(note, vault)
        copied = False
    except ReviewError:
        if not src.is_file():
            raise
        dest = review / src.name
        if dest.exists() and _without_review_keys(dest.read_text(encoding="utf-8"), fmap) != src.read_text(encoding="utf-8"):
            stamp = (now or _dt.datetime.now()).strftime("%Y%m%d-%H%M")
            dest = review / f"{src.stem} {stamp}{src.suffix}"
        if not dest.exists():
            shutil.copyfile(src, dest)
        rel = dest.relative_to(vault).as_posix()
        copied = True
    if not rel.endswith(tuple(note_exts)):
        raise ReviewError(f"{rel} is not a note ({', '.join(note_exts)})")
    stamp_review_frontmatter(vault, rel, owner, fmap, editor)
    qp = review / QUEUE_NOTE
    text = qp.read_text(encoding="utf-8") if qp.is_file() else QUEUE_HEADER
    target = link_target(rel)
    label = title or Path(rel).stem
    if f"[[{target}|" in text or f"[[{target}]]" in text:
        return {"note": rel, "queue": qp.relative_to(vault).as_posix(), "copied": copied, "added": False}
    stamp = (now or _dt.datetime.now()).strftime("%Y-%m-%d %H:%M")
    entry = f"- [ ] [[{target}|{label}]] (queued {stamp})\n"
    marker = "## Waiting\n"
    if marker not in text:
        text = text.rstrip("\n") + "\n\n" + marker
    i = text.index(marker) + len(marker)
    text = text[:i] + entry + text[i:]
    atomic_write(qp, text)
    return {"note": rel, "queue": qp.relative_to(vault).as_posix(), "copied": copied, "added": True}


def _without_review_keys(text: str, fmap: Any = None) -> str:
    """The note as it was before stamp_review_frontmatter (review keys out, an emptied frontmatter dropped)."""
    from . import loop as rl

    lines, nl, trailing = rl.split_note(text)
    fm = rl.frontmatter_range(lines)
    if not fm:
        return text
    canon = rl.to_canonical(lines, fmap)
    keep = [t for t, c in zip(lines[fm[0] + 1: fm[1]], canon[fm[0] + 1: fm[1]])
            if not re.match(r"^review_(owner|status|round):", c)]
    body = lines[fm[1] + 1:]
    out = (["---", *keep, lines[fm[1]]] if keep else []) + body
    return rl.join_note(out, nl, trailing)


def stamp_review_frontmatter(vault: Path, rel: str, owner: str | None, fmap: Any = None, editor: Any = None) -> dict:
    """review_status / review_round / review_owner; an existing round and a live status are kept."""
    from . import loop as rl

    def fn(lines: list[str]) -> list[str]:
        fm = rl.fm_get(lines)
        status = fm.get("review_status")
        upd: dict[str, Any] = {"review_owner": owner}
        if status in (None, "", "approved"):
            upd["review_status"] = "waiting_for_ink"
        if "review_round" not in fm:
            upd["review_round"] = 0
        return rl.fm_set(lines, upd)

    return rl.edit_note(vault, rel, fn, wait_s=0, fmap=fmap, editor=editor)

#!/usr/bin/env python3
"""Render the inkback demo: one review round on an ML training spec, as an iPad Obsidian screen recording.

Everything on screen comes from the repo: the note and its Pencil Layer sidecar in examples/vault, the agent's
callouts written by `inkback.loop.reply`, and the approved note written by `inkback.loop.approve`, all run here
against a scratch copy of the vault. The page (scripts/demo/obsidian-ipad.html) is captured frame by frame in
headless Chrome and encoded with ffmpeg.

    python3 scripts/render_demo.py                 # docs/demo.mp4, docs/demo.gif, docs/01-04 stills
    python3 scripts/render_demo.py --stills        # stills only
    python3 scripts/render_demo.py --html out.html # just write the page (open it and call seek(t))
    python3 scripts/render_demo.py --make-ink      # regenerate the fixture sidecar from handwriting (needs Hershey-Fonts)

Needs `pip install -e ".[demo]"` (playwright + imageio-ffmpeg) and a Chromium: `python3 -m playwright install
chromium-headless-shell`, or set INKBACK_CHROME to any Chrome/Chromium binary.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "scripts" / "demo"
VAULT = ROOT / "examples" / "vault"
NOTE = "specs/qwen3-8b-sft-r4.md"
SIDECAR = VAULT / "Attachments" / "Ink" / f"{NOTE}.json"
NOW = dt.datetime(2026, 11, 28, 9, 41)
W, H = 1920, 1200
FPS = 60

PEN = "#0072B2"  # Okabe-Ito blue: reads as ballpoint ink and stays distinct from black text for colour-blind viewers
HIGHLIGHT = "#F0E442"  # Okabe-Ito yellow
SWATCHES = ["#1a1a1a", PEN, "#D55E00", "#009E73", HIGHLIGHT, "#CC79A7"]
HL_TEXT = "not been deduped against MATH-500"

# What the agent writes back, one callout under each inked line (anchor line prefix, kind, body).
REPLIES = [
    ("- `lr: 2e-5`", "proposal", "Yes: `lr: 1e-5` once this is full FT. 2e-5 overshoots on an 8B base."),
    ("- `LoRA r=32`", "proposal", "Full FT with ZeRO-3 fits on 8xH100: ~7.5h, ~$240."),
    ("Synthetic-CoT-v1 has not", "answer",
     "Ran a 13-gram dry run: 19 of 4,750 Synthetic-CoT-v1 prompts overlap MATH-500 (0.4%). Drop them before train?"),
]
# The spec after the human approves: the proposals applied, the callouts gone.
EDITS = {
    "- `lr: 2e-5` cosine, 3% warmup": "- `lr: 1e-5` cosine, 3% warmup",
    "- `LoRA r=32` on q/k/v/o": "- Full fine-tune with `ZeRO-3`",
    "- Budget: 8xH100, ~6h, ~$190": "- Budget: 8xH100, ~7.5h, ~$240",
    "Synthetic-CoT-v1 has not been deduped against MATH-500 test prompts.":
        "13-gram filtered: 0 MATH-500 hits (19 prompts dropped).",
}

ICONS = {  # lucide (ISC), 24x24 stroke icons
    "panel-left": '<rect width="18" height="18" x="3" y="3" rx="2"/><path d="M9 3v18"/>',
    "folder-closed": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/><path d="M2 10h20"/>',
    "search": '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    "bookmark": '<path d="m19 21-7-4-7 4V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v16z"/>',
    "square-pen": '<path d="M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.375 2.625a1 1 0 0 1 3 3l-9.013 9.014a2 2 0 0 1-.853.505l-2.873.84a.5.5 0 0 1-.62-.62l.84-2.873a2 2 0 0 1 .506-.852z"/>',
    "folder-plus": '<path d="M12 10v6"/><path d="M9 13h6"/><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
    "sort": '<path d="m3 8 4-4 4 4"/><path d="M7 4v16"/><path d="M11 12h4"/><path d="M11 16h7"/><path d="M11 20h10"/>',
    "collapse": '<path d="m7 20 5-5 5 5"/><path d="m7 4 5 5 5-5"/>',
    "help": '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>',
    "settings": '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
    "chevron-left": '<path d="m15 18-6-6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "book-open": '<path d="M12 7v14"/><path d="M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z"/>',
    "more": '<circle cx="12" cy="12" r="1"/><circle cx="12" cy="5" r="1"/><circle cx="12" cy="19" r="1"/>',
    "circle-check": '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
    "refresh": '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
    "archive": '<rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/>',
    "rocket": '<path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z"/><path d="m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/>',
    "undo": '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11"/>',
    "redo": '<path d="m15 14 5-5-5-5"/><path d="M20 9H9.5A5.5 5.5 0 0 0 4 14.5A5.5 5.5 0 0 0 9.5 20H13"/>',
    "pencil": '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/><path d="m15 5 4 4"/>',
    "flame": '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>',
    "text": '<path d="M17 6.1H3"/><path d="M21 12.1H3"/><path d="M15.1 18H3"/>',
    "hash": '<path d="M4 9h16"/><path d="M4 15h16"/><path d="M10 3 8 21"/><path d="M16 3l-2 18"/>',
    "user": '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
}
CALLOUT_ICON = {"tip": "flame", "note": "pencil", "info": "pencil", "question": "help"}


def icon(name: str, cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return f'<svg{c} viewBox="0 0 24 24">{ICONS[name]}</svg>'


# ---------------------------------------------------------------------------------------------
# the three states of the note, written by inkback itself
# ---------------------------------------------------------------------------------------------


def build_states(work: Path) -> dict:
    """A = the fixture, B = after the agent replies, C = after the human approves. Runs the real loop code."""
    os.environ["INKBACK_STATE"] = str(work / "state")
    sys.path.insert(0, str(ROOT / "src"))
    from inkback import loop

    vault = work / "vault"
    shutil.copytree(VAULT, vault)
    note = vault / NOTE
    a = note.read_text(encoding="utf-8").splitlines()
    for prefix, kind, body in REPLIES:
        cur = note.read_text(encoding="utf-8").splitlines()
        at = next(i for i, ln in enumerate(cur) if ln.startswith(prefix)) + 1
        loop.reply(NOTE, body, after_line=at, kind=kind, rnd=1, vault=vault, now=NOW, debounce_s=0, wait_s=0)
    b = note.read_text(encoding="utf-8").splitlines()

    # the human applies the proposals and clears the callouts, then ticks Approve (the agent's approve call)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    keep = set(range(len(b)))
    for op, _i1, _i2, j1, j2 in sm.get_opcodes():
        if op == "insert":
            for j in range(j1, j2):
                if not b[j].startswith("- Round "):
                    keep.discard(j)
    c_pre = [EDITS.get(ln, ln) for j, ln in enumerate(b) if j in keep]
    note.write_text("\n".join(c_pre) + "\n", encoding="utf-8")
    res = loop.approve(NOTE, archive_ink=True, by="you", vault=vault, now=NOW, debounce_s=0, wait_s=0)
    c = note.read_text(encoding="utf-8").splitlines()
    return {"a": a, "b": b, "c": c, "fm": {k: loop.fm_get(v) for k, v in (("a", a), ("b", b), ("c", c))},
            "archived": res.get("archived")}


# ---------------------------------------------------------------------------------------------
# Markdown lines -> Obsidian live-preview rows
# ---------------------------------------------------------------------------------------------

CODE = re.compile(r"`([^`]+)`")
CALLOUT_HEAD = re.compile(r"^\s*>\s*\[!(\w+)\]\s*(.*)$")


def inline(text: str, wraps: list[tuple[str, str]] | None = None) -> str:
    """Escape, then backticks -> <code>; `wraps` puts (substring, span id) around plain text runs."""
    out, last = [], 0
    for m in CODE.finditer(text):
        out.append(("t", text[last:m.start()]))
        out.append(("c", m.group(1)))
        last = m.end()
    out.append(("t", text[last:]))
    parts = []
    for kind, s in out:
        if kind == "c":
            parts.append(f"<code>{html.escape(s)}</code>")
            continue
        esc = html.escape(s)
        for sub, sid in wraps or []:
            e = html.escape(sub)
            if e in esc:
                esc = esc.replace(e, f'<span class="hlr" id="{sid}">{e}</span>', 1)
        parts.append(esc)
    return "".join(parts)


def line_html(text: str, wraps: list[tuple[str, str]] | None = None) -> tuple[str, str]:
    """(row kind, inner html) for one Markdown body line."""
    t = text
    if not t.strip():
        return "blank", '<div class="cm-line"></div>'
    if t.startswith("# "):
        return "h1", f'<div class="cm-line h1">{inline(t[2:], wraps)}</div>'
    if t.startswith("## "):
        return "h2", f'<div class="cm-line h2">{inline(t[3:], wraps)}</div>'
    m = re.match(r"^\s*- \[( |x|X)\] (.*)$", t)
    if m:
        done = m.group(1) != " "
        tick = '<svg viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>'
        return "task", (f'<div class="cm-line task"><span class="cb"><span class="fill" style="opacity:{1 if done else 0}">'
                        f'{tick}</span></span><span class="tt">{inline(m.group(2), wraps)}<span class="strike"'
                        f'{" style=width:100%" if done else ""}></span></span></div>')
    if t.startswith("- "):
        return "li", f'<div class="cm-line li">{inline(t[2:], wraps)}</div>'
    return "p", f'<div class="cm-line">{inline(t, wraps)}</div>'


def callout_html(lines: list[str]) -> str:
    m = CALLOUT_HEAD.match(lines[0])
    ctype, title = (m.group(1).lower(), m.group(2)) if m else ("note", "")
    nested = lines[0].startswith(" ")
    body = " ".join(re.sub(r"^\s*>\s?", "", ln) for ln in lines[1:]).strip()
    cls = {"info": "note"}.get(ctype, ctype)
    return (f'<div class="{"nest" if nested else ""}"><div class="callout {cls}"><div class="ct">'
            f'{icon(CALLOUT_ICON.get(ctype, "pencil"))}<span>{html.escape(title)}</span></div>'
            f'<div class="cb2">{inline(body)}</div></div></div>')


def body_start(lines: list[str]) -> int:
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return i + 1
    return 0


def build_rows(st: dict, times: dict, wraps_by_a: dict[int, list[tuple[str, str]]]) -> tuple[str, int | None]:
    """One .row per rendered unit across states A, B and C, with the time each one appears, changes or leaves."""
    a, b, c = st["a"], st["b"], st["c"]
    a_of_b: dict[int, int] = {}
    ins_group: dict[int, int] = {}
    g = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            for k in range(i2 - i1):
                a_of_b[j1 + k] = i1 + k
        elif op == "insert":
            for j in range(j1, j2):
                ins_group[j] = g
            g += 1
    # units over B (+ lines only in C): (b index or None, c index or None, flags)
    units: list[dict] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b, c, autojunk=False).get_opcodes():
        if op == "equal":
            units += [{"b": i1 + k, "c": j1 + k} for k in range(i2 - i1)]
        elif op == "delete":
            units += [{"b": i, "c": None, "del": True} for i in range(i1, i2)]
        elif op == "insert":
            units += [{"b": None, "c": j, "add": True} for j in range(j1, j2)]
        else:  # replace: pair line by line, extras become delete/add
            n = max(i2 - i1, j2 - j1)
            for k in range(n):
                bi = i1 + k if i1 + k < i2 else None
                cj = j1 + k if j1 + k < j2 else None
                u: dict = {"b": bi, "c": cj}
                if bi is None:
                    u["add"] = True
                elif cj is None:
                    u["del"] = True
                else:
                    u["chg"] = True
                units.append(u)
    start_b = body_start(b)
    start_c = body_start(c)
    units = [u for u in units if (u["b"] is not None and u["b"] >= start_b) or (u["b"] is None and u["c"] >= start_c)]

    out, tap_row, k = [], None, 0
    callout_slot = 0
    while k < len(units):
        u = units[k]
        bi = u["b"]
        text_b = b[bi] if bi is not None else None
        attrs: dict[str, str] = {}
        if bi is not None and bi in a_of_b:
            attrs["data-a"] = str(a_of_b[bi])
        if bi is not None and bi in ins_group:
            attrs["data-ins"] = f"{times['ins'][min(ins_group[bi], len(times['ins']) - 1)]:.3f}"
        if u.get("del"):
            attrs["data-del"] = f"{times['del']:.3f}"
        if u.get("add"):
            attrs["data-add"] = f"{times['add']:.3f}"
        wraps = wraps_by_a.get(a_of_b.get(bi, -1), []) if bi is not None else []
        if text_b is not None and CALLOUT_HEAD.match(text_b):  # whole callout block is one widget
            j = k + 1
            while j < len(units) and units[j]["b"] is not None and re.match(r"^\s*>", b[units[j]["b"]]):
                j += 1
            inner = callout_html([b[units[x]["b"]] for x in range(k, j)])
            callout_slot += 1
            out.append(_row(attrs, "callout", inner))
            k = j
            continue
        if u.get("chg"):
            kb, hb = line_html(text_b or "", wraps)
            kc, hc = line_html(c[u["c"]])
            if kb == "task" and kc == "task":
                attrs["data-tick"] = f"{times['tap']:.3f}"
                tap_row = int(attrs["data-a"]) if "data-a" in attrs else None
                out.append(_row(attrs, "task", hb))
            else:
                attrs["data-chg"] = f"{times['chg']:.3f}"
                out.append(_row(attrs, kb, f'<div class="chg"><div class="old">{hb}</div><div class="new">{hc}</div></div>'))
            k += 1
            continue
        text = text_b if text_b is not None else c[u["c"]]
        kind, inner = line_html(text, wraps)
        out.append(_row(attrs, kind, inner))
        k += 1
    return "\n".join(out), tap_row


def _row(attrs: dict[str, str], kind: str, inner: str) -> str:
    a = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f'<div class="row k-{kind}"{a}>{inner}</div>'


# ---------------------------------------------------------------------------------------------
# page chrome
# ---------------------------------------------------------------------------------------------


def tree_html() -> str:
    chev_r, chev_d = icon("chevron-right", "ic chev"), icon("chevron-down", "ic chev")
    items = [
        ("dir", 0, "Attachments", True), ("dir", 1, "Ink", False),
        ("dir", 0, "configs", True), ("file", 1, "deepspeed-z3", "YAML"),
        ("dir", 0, "evals", True), ("file", 1, "contamination-audit", None), ("file", 1, "math500-ablation", None),
        ("dir", 0, "ml-runs", False),
        ("dir", 0, "specs", True), ("file", 1, "qwen3-8b-sft-r3", None), ("file", 1, "qwen3-8b-sft-r4", "active"),
        ("file", 0, "README", None),
    ]
    out = []
    for kind, depth, name, extra in items:
        guide = '<span class="guide" style="left:18px"></span>' if depth else ""
        if kind == "dir":
            out.append(f'<div class="ti" style="--d:{depth}">{guide}{chev_d if extra else chev_r}{name}</div>')
        else:
            cls = " active" if extra == "active" else ""
            badge = f'<span class="badge">{extra}</span>' if extra and extra != "active" else ""
            out.append(f'<div class="ti file{cls}" style="--d:{depth}">{guide}{name}{badge}</div>')
    return "".join(out)


def props_html(fm: dict) -> str:
    rows = [("review_status", "text", fm.get("review_status", "")), ("review_owner", "user", fm.get("review_owner", "")),
            ("review_round", "hash", fm.get("review_round", ""))]
    out = [f'<div class="props"><div class="ph">{icon("chevron-down")}Properties</div>']
    for k, ic, v in rows:
        out.append(f'<div class="prow"><div class="k">{icon(ic)}{k}</div><div class="v" data-key="{k}">'
                   f'<span class="flash"></span><span class="val">{html.escape(str(v))}</span></div></div>')
    out.append('<div class="pend"></div></div>')
    return "".join(out)


def tool_svg(kind: str, color: str) -> str:
    """Side view of a PencilKit-style tool, tip up, 34x68."""
    body = (f'<defs><linearGradient id="gb{kind}" x1="0" x2="1"><stop offset="0" stop-color="#e9e9ec"/><stop offset=".45" '
            'stop-color="#ffffff"/><stop offset="1" stop-color="#d4d4d9"/></linearGradient></defs>')
    body += f'<rect x="6" y="24" width="22" height="48" rx="3" fill="url(#gb{kind})" stroke="rgba(0,0,0,.12)" stroke-width=".6"/>'
    if kind == "pen":
        body += '<path d="M6 25 L15.2 5.5 Q17 2.6 18.8 5.5 L28 25 Z" fill="url(#gbpen)" stroke="rgba(0,0,0,.12)" stroke-width=".6"/>'
        body += f'<path d="M14.4 7.2 Q17 1.8 19.6 7.2 Z" fill="{color}"/><rect x="6" y="40" width="22" height="5" fill="{color}" opacity=".9"/>'
    elif kind == "highlighter":
        body += '<path d="M8 25 L10 12 L24 12 L26 25 Z" fill="url(#gbhighlighter)" stroke="rgba(0,0,0,.12)" stroke-width=".6"/>'
        body += f'<path d="M11.5 12 L12.5 4.5 L22.5 7 L22.5 12 Z" fill="{color}" stroke="rgba(0,0,0,.18)" stroke-width=".5"/>'
        body += f'<rect x="6" y="40" width="22" height="5" fill="{color}"/>'
    elif kind == "eraser":
        body += '<rect x="7.5" y="9" width="19" height="16" rx="4" fill="#f4d6d2" stroke="rgba(0,0,0,.12)" stroke-width=".6"/>'
    else:
        body += '<path d="M6 25 L15.2 7 Q17 4.6 18.8 7 L28 25 Z" fill="url(#gblasso)" stroke="rgba(0,0,0,.12)" stroke-width=".6"/>'
        body += ('<ellipse cx="17" cy="38" rx="7" ry="5" fill="none" stroke="#6e6e73" stroke-width="1.3" '
                 'stroke-dasharray="2.2 2"/>')
    return f'<svg viewBox="0 0 34 68">{body}</svg>'


def font_face(family: str, file: str, weights: str) -> str:
    """Fonts ride inside the page as data URIs, so the capture never depends on what the machine has installed."""
    import base64

    b64 = base64.b64encode((DEMO / "fonts" / file).read_bytes()).decode()
    return (f'@font-face {{ font-family: "{family}"; src: url("data:font/woff2;base64,{b64}") format("woff2"); '
            f"font-weight: {weights}; }}")


def page_html(st: dict, ink: list[dict], times: dict, camera: list[dict], wraps_by_a: dict, props: list) -> str:
    tpl = (DEMO / "obsidian-ipad.html").read_text(encoding="utf-8")
    rows, tap_row = build_rows(st, times, wraps_by_a)
    data = {
        "times": times, "strokes": ink, "camera": camera, "props": props, "tapRow": tap_row,
        "tools": times.get("tools", []), "penColor": PEN, "hlColor": HIGHLIGHT, "hlAlpha": 0.5,
        "ribbon": {"thin": 0.5, "gain": 1.0}, "contentTop": 26, "scroll": times.get("scroll", []),
        "icons": {"refresh": icon("refresh"), "check": icon("circle-check")},
    }
    rep = {
        "__FONTS__": font_face("InterDemo", "Inter-latin.woff2", "100 900") + "\n"
                      + font_face("MonoDemo", "JetBrainsMono-latin.woff2", "100 800"),
        "__TREE__": tree_html(),
        "__PROPS__": props_html(st["fm"]["a"]),
        "__ROWS__": rows,
        "__SWATCHES__": "".join(f'<div class="sw" data-c="{c}" style="background:{c}"></div>' for c in SWATCHES),
        "__INKJS__": (DEMO / "ink.js").read_text(encoding="utf-8"),
        "__TIMELINEJS__": (DEMO / "timeline.js").read_text(encoding="utf-8"),
    }
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    tpl = tpl.replace("__DATA__", json.dumps(data))
    tpl = re.sub(r"__I:([\w-]+)__", lambda m: icon(m.group(1)), tpl)
    tpl = re.sub(r"__N:([\w-]+)__", lambda m: icon(m.group(1)), tpl)
    tpl = re.sub(r"__P:([\w-]+)__", lambda m: icon(m.group(1)), tpl)
    tpl = re.sub(r"__TOOL:([\w-]+)__", lambda m: tool_svg(m.group(1), HIGHLIGHT if m.group(1) == "highlighter" else PEN), tpl)
    return tpl


# ---------------------------------------------------------------------------------------------
# ink: sidecar -> timed strokes
# ---------------------------------------------------------------------------------------------


def load_ink(lines_a: list[str]) -> tuple[list[dict], dict[int, list[tuple[str, str]]]]:
    sys.path.insert(0, str(ROOT / "src"))
    from inkback import core

    ink = core.parse_ink(SIDECAR.read_text(encoding="utf-8"))
    out, wraps = [], {}
    for k, s in enumerate(ink.strokes):
        line, _how = core.resolve_anchor(lines_a, s.anchor_line, s.anchor_hash)
        d = {"row": line, "tool": s.tool, "color": s.color if s.color != "ink" else "#1a1a1a",
             "size": s.size, "pts": [list(p) for p in s.points]}
        if s.tool == "highlighter" and s.text:
            sid = f"hl-{k}"
            raw = lines_a[line][s.text["ch"]:s.text["endCh"]]
            wraps.setdefault(line, []).append((raw, sid))
            d["text"] = sid
        out.append(d)
    return out, wraps


def schedule(strokes: list[dict], start: float) -> tuple[float, list]:
    """Pencil timing: speed by arc length, short lifts inside a word, longer pauses between marks, a beat to switch tools."""
    t = start
    tools: list = []
    prev_end, prev_tool = None, "pen"
    for s in strokes:
        pts = s["pts"]
        if s["tool"] != prev_tool:
            t += 0.12
            tools.append([round(t, 3), s["tool"]])
            t += 0.38
        elif prev_end is not None:
            gap = ((pts[0][0] - prev_end[0]) ** 2 + (pts[0][1] - prev_end[1]) ** 2) ** 0.5
            t += 0.028 if gap < 30 else 0.26
        length = sum(((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in zip(pts, pts[1:]))
        if s.get("text"):
            dur = 0.5
        else:
            speed = 1100 if length > 160 else 720  # loops and lines are fast, letters a little slower
            dur = max(0.045, length / speed)
        s["t0"], s["t1"] = round(t, 3), round(t + dur, 3)
        t += dur
        prev_end = pts[-1] if not s.get("text") else [9e9, 9e9]
        prev_tool = s["tool"]
    return t, tools


def build_timeline(st: dict, ink: list[dict]) -> tuple[dict, list[dict], list]:
    ink_end, tools = schedule(ink, 2.1)
    sync = ink_end + 0.45
    reply0 = sync + 1.9
    tap = reply0 + 5.0
    times = {
        "tools": tools, "inkEnd": ink_end, "sync": sync, "synced": sync + 1.5, "notice": sync + 0.55,
        "noticeOut": reply0 + 1.1, "ins": [reply0, reply0 + 1.3, reply0 + 2.6, reply0 + 3.7],
        "tap": tap, "archive": tap + 0.35, "del": tap + 0.85, "chg": tap + 1.2, "add": tap + 1.0, "ok": tap + 1.45,
    }
    times["end"] = tap + 3.4
    times["paletteOut"], times["paletteIn"] = sync + 0.2, tap + 2.2
    times["scroll"] = [[reply0 + 2.1, 0.7, 0, 150], [tap + 0.9, 0.7, 150, 0]]
    fa, fb, fc = st["fm"]["a"], st["fm"]["b"], st["fm"]["c"]
    props = [
        [-1, "review_status", fa.get("review_status")], [-1, "review_round", fa.get("review_round")],
        [sync + 0.6, "review_status", "routed"], [sync + 0.6, "review_round", "1"],  # what `inkback watch` stamps
        [reply0 + 3.8, "review_status", fb.get("review_status")], [reply0 + 3.8, "review_round", fb.get("review_round")],
        [tap + 1.0, "review_status", fc.get("review_status")],
    ]
    # camera: (time, scale, focus). Focus "at" = (A line, x in content px, y offset from that line's top).
    lines_a = st["a"]
    def ln(prefix: str) -> int:
        return next(i for i, s in enumerate(lines_a) if s.startswith(prefix))
    cfg, risk, foot = ln("## Config"), ln("Synthetic-CoT-v1"), ln("- [ ] Approve")
    full = {"fx": 960, "fy": 600}
    camera = [
        {"t": 0, "s": 1, **full}, {"t": 1.5, "s": 1, **full},
        {"t": 2.25, "s": 1.62, "at": [cfg, 420, 150], "layoutAt": 0},
        {"t": ink_end - 0.2, "s": 1.62, "at": [cfg, 430, 175], "layoutAt": 0},
        {"t": sync + 0.4, "s": 1.22, "fx": 1110, "fy": 560, "layoutAt": sync},
        {"t": reply0 - 0.15, "s": 1.22, "fx": 1110, "fy": 560, "layoutAt": sync},
        {"t": reply0 + 0.5, "s": 1.44, "at": [cfg, 400, 250], "layoutAt": reply0 + 3.0},
        {"t": reply0 + 2.4, "s": 1.44, "at": [risk, 400, -60], "layoutAt": reply0 + 3.0},
        {"t": tap - 0.55, "s": 1.44, "at": [foot, 380, -150], "layoutAt": tap - 0.5},
        {"t": tap + 0.6, "s": 1.44, "at": [foot, 380, -150], "layoutAt": tap - 0.5},
        {"t": tap + 2.0, "s": 1, **full}, {"t": times["end"] + 1, "s": 1, **full},
    ]
    return times, camera, props


# ---------------------------------------------------------------------------------------------
# --make-ink: write the fixture sidecar from handwriting, placed on the measured page
# ---------------------------------------------------------------------------------------------


def make_ink(st: dict, page_measure: dict) -> dict:
    sys.path.insert(0, str(DEMO))
    sys.path.insert(0, str(ROOT / "src"))
    import handwriting as hw

    from inkback import core

    a = st["a"]
    ln = {p: next(i for i, s in enumerate(a) if s.startswith(p)) for p in ("- `lr", "- `LoRA", "## Risk", "Synthetic-CoT")}
    m = {int(k): v for k, v in page_measure.items()}
    strokes: list[dict] = []

    def add(line: int, pts: list, tool: str = "pen", text: dict | None = None, size: float = 2.5) -> None:
        top = m[line]["top"]
        strokes.append({"line": line, "tool": tool, "pts": [(x, y - top, p) for x, y, p in pts], "text": text, "size": size})

    def words(line: int, text: str, x: float, base: float, size: float = 19.0, seed: int = 1) -> float:
        ss = hw.write(text, size=size, seed=seed, mess=0.55)
        for s in ss:
            add(line, [(x + px, base + py, p) for px, py, p in s])
        return x + hw.bbox(ss)[2]

    # 1. circle `lr: 2e-5`, write 1e-5?
    r = m[ln["- `lr"]]
    c = r["codes"][0]
    add(ln["- `lr"], hw.ellipse((c["l"] + c["r"]) / 2, (c["t"] + c["b"]) / 2 + 0.5, (c["r"] - c["l"]) / 2 + 10, (c["b"] - c["t"]) / 2 + 3.5, seed=4))
    end = max(q["r"] for q in r["rects"])
    words(ln["- `lr"], "1e-5?", end + 24, r["top"] + 21, seed=11)
    # 2. strike `LoRA r=32`, write full FT
    r = m[ln["- `LoRA"]]
    c = r["codes"][0]
    mid = (c["t"] + c["b"]) / 2 + 0.5
    add(ln["- `LoRA"], hw.line(c["l"] - 7, mid + 1.5, c["r"] + 8, mid - 1.0, seed=6, bow=0.9))
    end = max(q["r"] for q in r["rects"])
    words(ln["- `LoRA"], "full FT", end + 24, r["top"] + 21, seed=5)
    # 3. highlight the risk, arrow up to a margin note beside the heading
    risk = ln["Synthetic-CoT"]
    r = m[risk]
    raw = a[risk]
    ch = raw.index(HL_TEXT)
    rects = r["spans"][0]
    pts = []
    for q in rects:
        y = (q["t"] + q["b"]) / 2
        pts += [(q["l"], y, 0.5), (q["r"], y, 0.5)]
    add(risk, pts, tool="highlighter", text={"ch": ch, "endLine": risk, "endCh": ch + len(HL_TEXT)}, size=core.DEFAULT_HIGHLIGHTER_SIZE)
    head = m[ln["## Risk"]]
    hx = rects[-1]["r"]
    note_x = hx + 78
    base1 = head["top"] + head["h"] - 30
    x0, y0 = hx - 4, rects[-1]["t"] - 2
    x1, y1 = note_x - 10, base1 - 4
    arrow = hw.line(x0, y0, x1, y1, seed=9, bow=-6.0)
    add(risk, arrow)
    ang = __import__("math").atan2(y1 - y0, x1 - x0)
    import math
    for da in (2.55, -2.55):
        hx2, hy2 = x1 + 9 * math.cos(ang + da), y1 + 9 * math.sin(ang + da)
        add(risk, hw.line(x1, y1, hx2, hy2, seed=10, bow=0.2))
    words(ln["## Risk"], "run 13-gram", note_x, base1, seed=21)
    words(ln["## Risk"], "check first?", note_x + 8, base1 + 25, seed=22)
    return {"strokes": strokes, "lines": a}


def serialize_sidecar(spec: dict, content_width: int = 700) -> str:
    """Pencil Layer v2 sidecar, same key order and encoding as the plugin's serializeInkFile."""
    sys.path.insert(0, str(ROOT / "src"))
    from inkback import core

    def q(v: float, s: int) -> int:
        return core._js_round(v * s)

    out = []
    for k, s in enumerate(spec["strokes"]):
        xs = [(q(x, core.XY_SCALE), q(y, core.XY_SCALE)) for x, y, _ in s["pts"]]
        xy: list[int] = []
        px = py = 0
        for x, y in xs:
            xy += [x - px, y - py]
            px, py = x, y
        d: dict = {"id": f"s{k + 1:02d}", "tool": s["tool"], "color": PEN if s["tool"] == "pen" else HIGHLIGHT, "size": s["size"]}
        if s["tool"] == "pen":
            d["style"] = "notes"
        line = s["line"]
        d["anchor"] = {"line": line, "hash": core.hash_line(spec["lines"][line])}
        d["xy"] = xy
        if s["tool"] == "pen":
            ps, prev = [], 0
            for _, _, p in s["pts"]:
                v = q(p, core.P_SCALE)
                ps.append(v - prev)
                prev = v
            d["p"] = ps
        if s.get("text"):
            d["text"] = s["text"]
        out.append(d)
    return json.dumps({"version": 2, "contentWidth": content_width, "strokes": out})


# ---------------------------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------------------------


def chrome_path() -> str | None:
    env = os.environ.get("INKBACK_CHROME")
    if env:
        return env
    sys.path.insert(0, str(ROOT / "src"))
    from inkback import core

    return core.find_chrome()


def ffmpeg_path() -> str:
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        exe = shutil.which("ffmpeg")
        if not exe:
            raise SystemExit("needs ffmpeg: pip install imageio-ffmpeg, or put ffmpeg on PATH") from None
        return exe


class Page:
    def __init__(self, html_path: Path, scale: float = 1.0):
        from playwright.sync_api import sync_playwright

        self.pw = sync_playwright().start()
        exe = chrome_path()
        self.browser = self.pw.chromium.launch(executable_path=exe) if exe else self.pw.chromium.launch()
        self.page = self.browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=scale)
        self.page.goto(html_path.as_uri())
        self.page.wait_for_function("window.demoReady === true && document.fonts.status === 'loaded'")

    def seek(self, t: float, camera: str | None = None) -> None:
        self.page.evaluate("([t, c]) => seek(t, {camera: c})", [t, camera])

    def png(self) -> bytes:
        return self.page.screenshot(type="png")

    def close(self) -> None:
        self.browser.close()
        self.pw.stop()


STILLS = [("01-spec.png", "start"), ("02-inked.png", "inked"), ("03-replied.png", "replied"), ("04-approved.png", "approved")]


def still_times(times: dict) -> dict[str, float]:
    return {"start": 1.2, "inked": times["inkEnd"] + 0.3, "replied": times["tap"] - 0.6, "approved": times["end"] - 0.2}


def render(args: argparse.Namespace) -> None:
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="inkback-demo-") as tmp:
        work = Path(tmp)
        st = build_states(work)
        if args.make_ink:
            page_file = work / "measure.html"
            times = {"ins": [999] * 4, "del": 999, "add": 999, "chg": 999, "tap": 999, "archive": 999, "sync": 999,
                     "synced": 999, "notice": 999, "noticeOut": 999, "ok": 999, "inkEnd": 0, "end": 1}
            risk = next(i for i, s in enumerate(st["a"]) if s.startswith("Synthetic-CoT"))
            page_file.write_text(page_html(st, [], times, [{"t": 0, "s": 1, "fx": 960, "fy": 600}], {risk: [(HL_TEXT, "hl-m")]}, []),
                                 encoding="utf-8")
            pg = Page(page_file)
            meas = pg.page.evaluate("inkMeasure()")
            pg.close()
            SIDECAR.parent.mkdir(parents=True, exist_ok=True)
            SIDECAR.write_text(serialize_sidecar(make_ink(st, meas)) + "\n", encoding="utf-8")
            print(f"wrote {SIDECAR.relative_to(ROOT)}")
            return
        ink, wraps = load_ink(st["a"])
        times, camera, props = build_timeline(st, ink)
        page = page_html(st, ink, times, camera, wraps, props)
        page_file = work / "demo.html"
        page_file.write_text(page, encoding="utf-8")
        if args.html:
            Path(args.html).write_text(page, encoding="utf-8")
            print(f"wrote {args.html}")
            return
        st_t = still_times(times)
        pg = Page(page_file, scale=2.0)
        for name, key in STILLS:
            pg.seek(st_t[key], "full" if not args.zoomed_stills else None)
            (out / name).write_bytes(pg.png())
            print(f"wrote {out / name}")
        pg.close()
        if args.stills:
            return
        encode(page_file, times, out, args)


def encode(page_file: Path, times: dict, out: Path, args: argparse.Namespace) -> None:
    ff = ffmpeg_path()
    dur = times["end"]
    n = int(round(dur * FPS))
    master = out.parent / ".demo-master.mkv" if args.keep_master else Path(tempfile.mkdtemp()) / "master.mkv"
    proc = subprocess.Popen([ff, "-y", "-loglevel", "error", "-f", "image2pipe", "-framerate", str(FPS), "-c:v", "png", "-i", "-",
                             "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-pix_fmt", "yuv444p", str(master)],
                            stdin=subprocess.PIPE)
    assert proc.stdin
    pg = Page(page_file, scale=1.0)
    for i in range(n):
        pg.seek(i / FPS)
        proc.stdin.write(pg.png())
        if i % 120 == 0:
            print(f"frame {i}/{n}", flush=True)
    pg.close()
    proc.stdin.close()
    if proc.wait() != 0:
        raise SystemExit("ffmpeg master encode failed")
    # seamless loop: the last half second crossfades into the first
    xf = 0.5
    loop_filter = (f"[0:v]split[a][b];[a]trim=start={xf},setpts=PTS-STARTPTS[main];[b]trim=0:{xf},setpts=PTS-STARTPTS[head];"
                   f"[main][head]xfade=transition=fade:duration={xf}:offset={dur - 2 * xf:.3f},format=yuv420p[v]")
    mp4 = out / "demo.mp4"
    subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(master), "-filter_complex", loop_filter, "-map", "[v]",
                    "-c:v", "libx264", "-preset", "slow", "-crf", "17", "-profile:v", "high", "-level", "4.2",
                    "-r", str(FPS), "-movflags", "+faststart", str(mp4)], check=True)
    print(f"wrote {mp4}")
    gif = out / "demo.gif"
    subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(mp4), "-filter_complex",
                    "fps=12,scale=800:-1:flags=lanczos,split[x][y];[x]palettegen=max_colors=96:stats_mode=diff[p];"
                    "[y][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle", str(gif)], check=True)
    print(f"wrote {gif}")
    if not args.keep_master:
        shutil.rmtree(master.parent, ignore_errors=True)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--out", default=str(ROOT / "docs"), help="output folder (default docs/)")
    ap.add_argument("--stills", action="store_true", help="render the four stills only")
    ap.add_argument("--zoomed-stills", action="store_true", help="stills use the video's camera instead of the full frame")
    ap.add_argument("--html", help="write the playable page to this path and stop")
    ap.add_argument("--make-ink", action="store_true", help="regenerate the fixture sidecar from handwriting")
    ap.add_argument("--keep-master", action="store_true", help="keep the lossless master next to the output folder")
    render(ap.parse_args(argv))


if __name__ == "__main__":
    main()

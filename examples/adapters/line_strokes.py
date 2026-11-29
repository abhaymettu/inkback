"""A complete editor adapter for an ink format that is not Pencil Layer's.

The imaginary editor keeps `<note stem>.strokes.json` beside each Markdown note:

    {"width": 700, "strokes": [{"line": 8, "color": "#0072B2", "width": 2.5, "highlight": false,
                                "points": [[93.5, 1.5], [90.1, 0.9]]}]}

`line` is 0-based; points are px, x from the text's left edge, y from the top of that line. The editor stores no
line hash, so `read_ink` computes one from the current note text, and `write_ink` drops it again. Everything else
(rounds, rendering, replies that keep each stroke on its words, approval) comes from the engine unchanged.

Use it with `editor = "line_strokes:LineStrokesAdapter"` and this folder on PYTHONPATH, or publish it as an
`inkback.editors` entry point. docs/CUSTOM-ADAPTERS.md explains each part.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from inkback.adapters import FileSidecarAdapter
from inkback.adapters.base import strip_suffix
from inkback.core import hash_line

SUFFIX = ".strokes.json"


def _encode(points: list[list[float]]) -> list[int]:
    """Pencil Layer v2 `xy`: tenths of a px, first point absolute, then deltas."""
    out: list[int] = []
    px = py = 0
    for i, (x, y) in enumerate(points):
        ix, iy = round(x * 10), round(y * 10)
        out += [ix, iy] if i == 0 else [ix - px, iy - py]
        px, py = ix, iy
    return out


def _decode(xy: list[int]) -> list[list[float]]:
    pts, x, y = [], 0, 0
    for i in range(0, len(xy) - 1, 2):
        x, y = (xy[i], xy[i + 1]) if i == 0 else (x + xy[i], y + xy[i + 1])
        pts.append([x / 10, y / 10])
    return pts


class LineStrokesAdapter(FileSidecarAdapter):
    name = "line-strokes"
    sidecar_globs = (f"**/*{SUFFIX}",)

    # where the ink lives
    def resolve_sidecar(self, note: str) -> Path:
        return self.vault / (note.removesuffix(".md") + SUFFIX)

    def note_for_sidecar(self, sidecar: Path) -> str | None:
        stem = strip_suffix(sidecar.relative_to(self.vault).as_posix(), (SUFFIX,))
        return None if stem is None else stem + ".md"

    # format conversion: the engine only ever sees Pencil Layer v2
    def read_ink(self, note: str) -> str | None:
        raw = super().read_ink(note)
        if raw is None:
            return None
        src = json.loads(raw)
        lines = self.read_document(note).split("\n")
        strokes = []
        for i, s in enumerate(src.get("strokes", [])):
            line = int(s["line"])
            text = lines[line] if 0 <= line < len(lines) else ""
            strokes.append({
                "id": s.get("id") or f"s{i}",
                "tool": "highlighter" if s.get("highlight") else "pen",
                "color": s.get("color", "ink"),
                "size": float(s.get("width", 12 if s.get("highlight") else 1.6)),
                "anchor": {"line": line, "hash": hash_line(text)},
                "xy": _encode(s["points"]),
            })
        return json.dumps({"version": 2, "contentWidth": src.get("width", 700), "strokes": strokes})

    def write_ink(self, note: str, text: str) -> None:
        data: dict[str, Any] = json.loads(text)
        out = {"width": data.get("contentWidth", 700), "strokes": [
            {"id": s["id"], "line": s["anchor"]["line"], "color": s.get("color", "ink"), "width": s.get("size"),
             "highlight": s.get("tool") == "highlighter", "points": _decode(s.get("xy", []))}
            for s in data.get("strokes", [])
        ]}
        super().write_ink(note, json.dumps(out, indent=1) + "\n")

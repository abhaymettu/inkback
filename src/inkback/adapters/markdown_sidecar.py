"""Plain Markdown with an ink file beside each note: `plans/week-3.md` keeps its ink in `plans/week-3.ink.json`.

This is the reference adapter for any editor that is not Obsidian: a web canvas, a tablet app with an export step,
a custom tool. Write Pencil Layer v2 JSON (docs/SCHEMA.md) to `<note stem>.ink.json` next to the note and the whole
loop works: rounds, rendering, replies that keep every stroke on its words, approval.

To adapt an editor with its own ink format (Excalidraw scenes, a Notion export, GoodNotes pages), subclass this and
convert in `read_ink` / `write_ink`; the engine only ever sees the schema. docs/CUSTOM-ADAPTERS.md walks through one.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import FileSidecarAdapter, strip_suffix

SUFFIX = ".ink.json"


class MarkdownSidecarAdapter(FileSidecarAdapter):
    name = "markdown-sidecar"
    sidecar_globs = (f"**/*{SUFFIX}",)

    def __init__(self, vault: Path, suffix: str = SUFFIX, note_ext: str = ".md", **options: Any) -> None:
        super().__init__(vault, **options)
        self.suffix = suffix
        self.note_ext = note_ext
        self.sidecar_globs = (f"**/*{suffix}",)

    def resolve_sidecar(self, note: str) -> Path:
        stem = note[: -len(self.note_ext)] if note.endswith(self.note_ext) else note
        return self.vault / f"{stem}{self.suffix}"

    def note_for_sidecar(self, sidecar: Path) -> str | None:
        try:
            rel = sidecar.relative_to(self.vault).as_posix()
        except ValueError:
            return None
        stem = strip_suffix(rel, (self.suffix,))
        return None if stem is None else stem + self.note_ext

"""Obsidian with the Pencil Layer plugin: the default editor.

The plugin keeps each note's ink at `<inkFolder>/<note path>.json` (src/store.ts:200-203), where `inkFolder` comes
from the plugin's synced settings and defaults to `Attachments/Ink`. Everything else is the shared file-sidecar code.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import core
from .base import FileSidecarAdapter


class PencilLayerAdapter(FileSidecarAdapter):
    name = "pencil-layer"
    sidecar_globs = ("**/*.json",)

    def __init__(self, vault: Path, ink_folder: str | None = None, **options: Any) -> None:
        super().__init__(vault, **options)
        self._folder = core.sanitize_folder(ink_folder, "") or None

    @property
    def folder(self) -> str:
        """The ink folder: an explicit option, else the plugin's own setting, else `Attachments/Ink`."""
        return self._folder or core.ink_folder(self.vault)

    def ink_root(self) -> Path:
        return self.vault / self.folder

    def resolve_sidecar(self, note: str) -> Path:
        return self.vault / core.sidecar_rel(note, self.folder)

    def note_for_sidecar(self, sidecar: Path) -> str | None:
        try:
            rel = sidecar.relative_to(self.ink_root()).as_posix()
        except ValueError:
            return None
        return rel[: -len(".json")] if rel.endswith(".json") else None

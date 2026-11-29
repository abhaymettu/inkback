"""Finding editor adapters by name: the two built in, plus any package that declares an `inkback.editors` entry
point (`[project.entry-points."inkback.editors"] my-editor = "my_pkg.adapter:MyEditor"`)."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from .base import EditorAdapter
from .markdown_sidecar import MarkdownSidecarAdapter
from .pencil_layer import PencilLayerAdapter

BUILTIN: dict[str, type] = {
    PencilLayerAdapter.name: PencilLayerAdapter,
    MarkdownSidecarAdapter.name: MarkdownSidecarAdapter,
}


def editor_names() -> list[str]:
    return sorted(set(BUILTIN) | {ep.name for ep in entry_points(group="inkback.editors")})


def editor_class(name: str) -> Any:
    if name in BUILTIN:
        return BUILTIN[name]
    if ":" in name:
        import importlib

        mod, _, attr = name.partition(":")
        return getattr(importlib.import_module(mod), attr)
    for ep in entry_points(group="inkback.editors"):
        if ep.name == name:
            return ep.load()
    raise LookupError(f"unknown editor {name!r}; known: {', '.join(editor_names())}")


def get_editor(vault: Path, name: str = "pencil-layer", options: dict[str, Any] | None = None) -> EditorAdapter:
    """Build the editor adapter `name` for a vault. `name` may also be `package.module:Class`."""
    ed = editor_class(name)(Path(vault), **(options or {}))
    if not isinstance(ed, EditorAdapter):
        raise TypeError(f"{name} does not implement EditorAdapter")
    return ed

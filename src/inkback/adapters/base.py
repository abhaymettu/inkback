"""The two contracts the review engine talks through.

`EditorAdapter` is everything that touches the editor: where a note's ink lives, reading and writing the note and
its ink, and how a reply, an approval and an archive land. The engine (rounds, debounce, rendering, hooks, retries)
never reads a path on its own. Ink always crosses this boundary as text in the Pencil Layer v2 sidecar schema
(docs/SCHEMA.md), so an editor with its own format converts in `read_ink` and `write_ink` and gets rendering,
anchoring and the whole loop for free.

`DeliveryAdapter` (alias `Hook`) is one place an event goes: a shell command, a webhook, a folder, a Python function.

`FileSidecarAdapter` implements the editor contract for any editor that keeps the schema in a JSON file per note.
A new adapter of that kind only says where the file is (`resolve_sidecar`) and how to walk back from it
(`note_for_sidecar`, `sidecar_globs`). See adapters/markdown_sidecar.py for a complete one.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class InkCandidate:
    """A note that has (or had) ink. `key` is a stable vault-relative id the engine keys its state on."""

    note: str
    sidecar: Path
    key: str


@runtime_checkable
class EditorAdapter(Protocol):
    name: str
    vault: Path

    def resolve_sidecar(self, note: str) -> Path:
        """Where the ink for a vault-relative note lives (it may not exist yet)."""
        ...

    def note_for_sidecar(self, sidecar: Path) -> str | None:
        """The vault-relative note an ink file belongs to, or None when it is not an ink file of this editor."""
        ...

    def list_ink_candidates(self) -> list[InkCandidate]:
        """Every ink file this editor has written under the vault, in a stable order."""
        ...

    def read_document(self, note: str) -> str:
        """The note's text exactly as stored, line endings included (CRLF notes stay CRLF)."""
        ...

    def write_document(self, note: str, text: str) -> None: ...

    def read_ink(self, note: str) -> str | None:
        """The note's ink as Pencil Layer v2 JSON text, or None when there is none."""
        ...

    def write_ink(self, note: str, text: str) -> None: ...

    def insert_reply(self, lines: list[str], index: int, block: list[str]) -> tuple[list[str], int | None]:
        """Insert a reply block about 0-based line `index`. Returns the new lines and the 1-based first line of the
        block, or None when the same block is already there."""
        ...

    def reanchor_ink(self, old_lines: list[str], new_lines: list[str], data: dict) -> tuple[dict, list[int]]:
        """Re-point the ink through a text edit. Returns the new ink and the expected line of each anchor."""
        ...

    def approve_document(self, lines: list[str], entry: str, approve_text: str) -> list[str]: ...

    def archive_ink(self, note: str, dest_dir: Path, name: str) -> Path | None:
        """Move the note's ink out of the editor's reach; returns where it went, or None when there was none."""
        ...


@runtime_checkable
class DeliveryAdapter(Protocol):
    """One delivery target. `target` is a stable string id (it is stored in the retry outbox)."""

    target: str
    events: tuple[str, ...]

    def send(self, event: dict[str, Any]) -> bool:
        """Deliver the event; True when it arrived. False (or an exception) queues it for retry."""
        ...


Hook = DeliveryAdapter


class FileSidecarAdapter:
    """Shared implementation for editors that keep one Pencil Layer schema JSON file per note."""

    name = "file-sidecar"
    #: glob patterns, relative to `ink_root()`, that find this editor's ink files
    sidecar_globs: tuple[str, ...] = ("**/*.json",)

    def __init__(self, vault: Path, **options: Any) -> None:
        self.vault = Path(vault)
        self.options = options

    # where ink lives: subclasses override these three
    def ink_root(self) -> Path:
        return self.vault

    def resolve_sidecar(self, note: str) -> Path:
        raise NotImplementedError

    def note_for_sidecar(self, sidecar: Path) -> str | None:
        raise NotImplementedError

    # the rest works for any file-per-note editor
    def list_ink_candidates(self) -> list[InkCandidate]:
        root = self.ink_root()
        if not root.is_dir():
            return []
        found: dict[str, InkCandidate] = {}
        for pat in self.sidecar_globs:
            for p in root.glob(pat):
                if not p.is_file() or p.name.endswith(".bak") \
                        or any(part.startswith(".") for part in p.relative_to(root).parts):
                    continue  # dot files and dot folders (.trash, .obsidian, sync temp files) are never ink
                note = self.note_for_sidecar(p)
                if note is None:
                    continue
                key = _rel(p, self.vault)
                found.setdefault(key, InkCandidate(note, p, key))
        return [found[k] for k in sorted(found)]

    def read_document(self, note: str) -> str:
        # bytes, not read_text(): universal-newline decoding would turn a CRLF note into LF on the next write
        return (self.vault / note).read_bytes().decode("utf-8")

    def write_document(self, note: str, text: str) -> None:
        from ..loop import atomic_write

        atomic_write(self.vault / note, text)

    def read_ink(self, note: str) -> str | None:
        p = self.resolve_sidecar(note)
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else None

    def write_ink(self, note: str, text: str) -> None:
        from ..loop import atomic_write

        atomic_write(self.resolve_sidecar(note), text)

    def insert_reply(self, lines: list[str], index: int, block: list[str]) -> tuple[list[str], int | None]:
        from ..loop import contains_block, insertion_point

        at, prefix, lead, trail = insertion_point(lines, index)
        body = [prefix + b for b in block]
        if contains_block(lines, body):
            return list(lines), None
        ins = ([""] if lead else []) + body + ([""] if trail else [])
        return lines[:at] + ins + lines[at:], at + (1 if lead else 0) + 1

    def reanchor_ink(self, old_lines: list[str], new_lines: list[str], data: dict) -> tuple[dict, list[int]]:
        from ..loop import reanchor

        return reanchor(old_lines, new_lines, data)

    def approve_document(self, lines: list[str], entry: str, approve_text: str) -> list[str]:
        from ..loop import ensure_footer, fm_set

        return fm_set(ensure_footer(lines, entry, tick=True, approve_text=approve_text), {"review_status": "approved"})

    def archive_ink(self, note: str, dest_dir: Path, name: str) -> Path | None:
        side = self.resolve_sidecar(note)
        if not side.is_file():
            return None
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{name}.json"
        k = 1
        while dest.exists():
            k += 1
            dest = dest_dir / f"{name}-{k}.json"
        shutil.move(str(side), str(dest))
        return dest

    def __repr__(self) -> str:
        return f"{type(self).__name__}({str(self.vault)!r})"


def _rel(p: Path, root: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def strip_suffix(name: str, suffixes: Iterable[str]) -> str | None:
    for s in suffixes:
        if name.endswith(s) and len(name) > len(s):
            return name[: -len(s)]
    return None


__all__ = ["DeliveryAdapter", "EditorAdapter", "FileSidecarAdapter", "Hook", "InkCandidate", "strip_suffix"]

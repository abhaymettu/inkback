"""inkback: Apple Pencil review for Markdown plans, answered in place by your coding agent.

The public Python API, for agent frameworks and custom loops:

    import inkback

    ctx = inkback.Context(vault)                      # config + editor adapter for a vault
    inkback.watch_once(ctx=ctx)                       # one pass of the watcher
    inkback.render("plans/run.md", vault=vault)       # page images + anchored.json
    inkback.reply("plans/run.md", "Yes, 2e-5 is fine.", after_line=9, vault=vault)
    inkback.reply_many("plans/run.md", [{"after_line": 9, "body": "..."}], rnd=1, vault=vault)
    inkback.approve("plans/run.md", vault=vault)

Adapters live in `inkback.adapters` (EditorAdapter, DeliveryAdapter, the built-in editors and hooks).
"""

from __future__ import annotations

__version__ = "0.2.0"

from . import adapters, config
from .adapters import (
    DeliveryAdapter,
    EditorAdapter,
    FileDropHook,
    FileSidecarAdapter,
    Hook,
    HookSet,
    InkCandidate,
    MarkdownSidecarAdapter,
    PencilLayerAdapter,
    PythonHook,
    ShellHook,
    WebhookHook,
    get_editor,
)
from .config import Config, ConfigError, HookSpec, Route
from .core import ReviewError, hash_line, parse_ink, pending_rows, render, resolve, resolve_anchor
from .loop import Context, approve, edit_note, reanchor, reply, reply_many, status, watch_once

__all__ = [
    "Config", "ConfigError", "Context", "DeliveryAdapter", "EditorAdapter", "FileDropHook", "FileSidecarAdapter",
    "Hook", "HookSet", "HookSpec", "InkCandidate", "MarkdownSidecarAdapter", "PencilLayerAdapter", "PythonHook",
    "ReviewError", "Route", "ShellHook", "WebhookHook", "__version__", "adapters", "approve", "config", "edit_note",
    "get_editor", "hash_line", "parse_ink", "pending_rows", "reanchor", "render", "reply", "reply_many", "resolve",
    "resolve_anchor", "status", "watch_once",
]

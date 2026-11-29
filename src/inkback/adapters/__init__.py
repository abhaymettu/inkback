"""Adapter contracts and the built-in adapters. docs/CUSTOM-ADAPTERS.md shows how to add one."""

from .base import DeliveryAdapter, EditorAdapter, FileSidecarAdapter, Hook, InkCandidate
from .hooks import FileDropHook, HookSet, PythonHook, ShellHook, WebhookHook, make_hook, sign, verify
from .markdown_sidecar import MarkdownSidecarAdapter
from .pencil_layer import PencilLayerAdapter
from .registry import editor_names, get_editor

__all__ = [
    "DeliveryAdapter", "EditorAdapter", "FileDropHook", "FileSidecarAdapter", "Hook", "HookSet", "InkCandidate",
    "MarkdownSidecarAdapter", "PencilLayerAdapter", "PythonHook", "ShellHook", "WebhookHook", "editor_names",
    "get_editor", "make_hook", "sign", "verify",
]

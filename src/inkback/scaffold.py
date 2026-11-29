"""`inkback init`: a commented inkback.toml, plus the inkback MCP server registered with a coding harness.

Project-scoped harness files (Claude Code `.mcp.json`, Cursor `.cursor/mcp.json`, VS Code `.vscode/mcp.json`,
Gemini CLI `.gemini/settings.json`, OpenCode `opencode.json`) are merged in place: only the `inkback` server entry
is added or replaced, every other key is kept, and a file that is not valid JSON is left alone with an error.
User-level files (Codex, Windsurf, Zed) are never written; init prints the snippet and where it goes.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .core import ReviewError


@dataclass(frozen=True)
class Harness:
    path: str  # project-relative, or ~/... for a user-level file init only prints
    key: str  # the JSON object holding servers; for TOML, the table prefix
    entry: Callable[[list[str], str], dict[str, Any]]  # (command argv, vault) -> server entry
    fmt: str = "json"  # json | toml

    @property
    def user_level(self) -> bool:
        return self.path.startswith("~")


def _stdio(argv: list[str], vault: str) -> dict[str, Any]:
    return {"command": argv[0], "args": argv[1:], "env": {"INKBACK_VAULT": vault}}


HARNESSES: dict[str, Harness] = {
    "claude-code": Harness(".mcp.json", "mcpServers", lambda a, v: {"type": "stdio", **_stdio(a, v)}),
    "cursor": Harness(".cursor/mcp.json", "mcpServers", _stdio),
    "vscode": Harness(".vscode/mcp.json", "servers", lambda a, v: {"type": "stdio", **_stdio(a, v)}),
    "gemini": Harness(".gemini/settings.json", "mcpServers", _stdio),
    "opencode": Harness("opencode.json", "mcp", lambda a, v: {
        "type": "local", "command": a, "enabled": True, "environment": {"INKBACK_VAULT": v}}),
    "codex": Harness("~/.codex/config.toml", "mcp_servers", _stdio, fmt="toml"),
    "windsurf": Harness("~/.codeium/windsurf/mcp_config.json", "mcpServers", _stdio),
    "zed": Harness("~/.config/zed/settings.json", "context_servers", _stdio),
}


def mcp_argv() -> list[str]:
    """`inkback mcp` when inkback is on PATH, else this interpreter running the module."""
    return ["inkback", "mcp"] if shutil.which("inkback") else [sys.executable, "-m", "inkback", "mcp"]


def _toml_str(s: str) -> str:
    return json.dumps(s)  # a JSON string literal is a valid TOML basic string


def snippet(name: str, vault: Path, argv: list[str] | None = None) -> str:
    """The text that registers inkback with harness `name`."""
    h = HARNESSES[name]
    argv = argv or mcp_argv()
    entry = h.entry(argv, str(vault))
    if h.fmt == "toml":
        env = ", ".join(f"{k} = {_toml_str(v)}" for k, v in entry["env"].items())
        return (f"[{h.key}.inkback]\ncommand = {_toml_str(entry['command'])}\n"
                f"args = [{', '.join(_toml_str(a) for a in entry['args'])}]\nenv = {{ {env} }}\n")
    return json.dumps({h.key: {"inkback": entry}}, indent=2) + "\n"


def register(name: str, root: Path, vault: Path, argv: list[str] | None = None) -> dict[str, Any]:
    """Merge the inkback server into a project-scoped harness file under `root`. User-level harnesses are printed."""
    if name not in HARNESSES:
        raise ReviewError(f"unknown harness {name!r}; known: {', '.join(HARNESSES)}")
    h = HARNESSES[name]
    if h.user_level:
        return {"harness": name, "path": h.path, "written": False, "snippet": snippet(name, vault, argv)}
    path = root / h.path
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "{}")
        except ValueError as e:
            raise ReviewError(f"{path}: not valid JSON ({e}); add the inkback server by hand:\n"
                              f"{snippet(name, vault, argv)}") from e
        if not isinstance(data, dict):
            raise ReviewError(f"{path}: expected a JSON object")
    servers = data.get(h.key)
    if not isinstance(servers, dict):
        servers = {}
    existed = "inkback" in servers
    servers["inkback"] = h.entry(argv or mcp_argv(), str(vault))
    data[h.key] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"harness": name, "path": str(path), "written": True, "replaced": existed}


def config_text(vault: Path | str, editor: str = "pencil-layer", hooks: list[str] | None = None,
                webhooks: list[str] | None = None, render_format: str = "auto") -> str:
    """A starter inkback.toml: the given settings live, every other key shown commented with its default.
    `vault` may be relative; it is read from the file's folder."""
    hook_tables = "".join(f'\n[[hooks]]\ntype = "shell"\ncommand = {_toml_str(c)}\n' for c in hooks or [])
    hook_tables += "".join(f'\n[[hooks]]\ntype = "webhook"\nurl = {_toml_str(u)}\n'
                           '# secret_env = "INKBACK_WEBHOOK_SECRET"  # HMAC-SHA256 in X-Inkback-Signature-256\n'
                           for u in webhooks or [])
    if not hook_tables:
        hook_tables = ('\n# [[hooks]]                 # every settled round goes to each hook\n'
                       '# type = "shell"             # shell | webhook | file | python\n'
                       '# command = "claude -p \\"$INKBACK_PROMPT\\" --allowedTools \'Read,Bash(inkback:*)\'"\n'
                       '# events = ["ink", "approved"]\n')
    return f"""# inkback.toml: every key is optional. Reference: docs/CONFIGURATION.md
# Layers: defaults < ~/.config/inkback/inkback.toml < this file < INKBACK_* env < command-line flags.

vault = {_toml_str(str(vault))}
editor = {_toml_str(editor)}            # pencil-layer | markdown-sidecar | package.module:Class

[watch]
# debounce_s = 15            # ink must be quiet this long before a round starts
# interval_s = 15            # seconds between watch passes
# include = ["**/*.md"]      # globs, vault-relative; ** crosses folders
# exclude = ["Templates/**"]

[render]
format = {_toml_str(render_format)}            # auto | png | svg | both; auto = PNG with Chromium, else SVG
# layout = "auto"            # auto | chromium | estimate (no browser)
# crops = false              # one close-up per ink cluster

[reply]
# callout = "obsidian"       # obsidian | github | blockquote, or template = "callout.md"
# wait_s = 60                # wait this long for fresh ink to settle before editing

# [prompt]
# template = "prompt.md"     # string.Template: $default $note $round $images $anchored $lines $reply_cmd

# [approve]
# text = "Approve and go forward"
# archive_dir = "~/.local/state/inkback/archive"

# [frontmatter]              # key names for a vault with a fixed frontmatter schema
# status = "review_status"
# round = "review_round"
# owner = "review_owner"
# status_values = {{ approved = "done" }}
{hook_tables}
# [[routes]]                 # first matching glob wins; note frontmatter review_owner overrides owner
# glob = "research/**"
# owner = "research-agent"
# hooks = ["research"]       # names of [[hooks]] entries; omit for all
"""


def init(root: Path, vault: Path, editor: str = "pencil-layer", harnesses: list[str] | None = None,
         hooks: list[str] | None = None, webhooks: list[str] | None = None, render_format: str = "auto",
         force: bool = False, argv: list[str] | None = None) -> dict[str, Any]:
    """Write root/inkback.toml (kept unless force) and register each harness. Returns what was done."""
    for name in harnesses or []:
        if name not in HARNESSES:
            raise ReviewError(f"unknown harness {name!r}; known: {', '.join(HARNESSES)}")
    root.mkdir(parents=True, exist_ok=True)
    cfg = root / "inkback.toml"
    existed = cfg.exists()
    if not existed or force:
        rel = "." if vault.resolve() == root.resolve() else str(vault)
        cfg.write_text(config_text(rel, editor, hooks, webhooks, render_format), encoding="utf-8")
    return {
        "config": str(cfg),
        "config_written": not existed or force,
        "config_kept": existed and not force,
        "harnesses": [register(n, root, vault, argv) for n in harnesses or []],
    }

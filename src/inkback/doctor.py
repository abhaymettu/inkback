"""`inkback doctor`: check the install, config, vault, editor adapter, renderer and hooks, in that order.

Each check is one line: `ok`, `warn` (works, with a caveat) or `fail` (a round would not reach your agent).
Exit status 1 when any check fails, else 0. Nothing is written outside a temporary folder.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from . import __version__, core, loop
from .adapters import hooks as _hooks


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


SMOKE_NOTE = "# inkback doctor\n\nA line with ink on it.\n"
SMOKE_INK = ('{"version":1,"contentWidth":700,"strokes":[{"id":"d1","tool":"pen","color":"#0072B2","size":2,'
             '"style":"ball","anchor":{"line":2,"hash":"%s"},"xy":[0,12,120,12]}]}')


def _hook_check(i: int, spec: Any, env: dict[str, str]) -> Check:
    label = f"hook[{i}]" + (f" {spec.name}" if spec.name else "") + f" ({spec.type})"
    if spec.type == "shell":
        try:
            prog = shlex.split(spec.command or "")[:1]
        except ValueError as e:
            return Check(label, "fail", f"command does not parse: {e}")
        if prog and not shutil.which(prog[0]) and not Path(prog[0]).expanduser().exists():
            return Check(label, "warn", f"{prog[0]!r} is not on PATH here; the hook runs through the shell anyway")
        return Check(label, "ok", spec.command or "")
    if spec.type == "webhook":
        if spec.secret_env and not env.get(spec.secret_env):
            return Check(label, "fail", f"secret_env {spec.secret_env} is not set; requests would go unsigned")
        return Check(label, "ok", spec.url + (" (signed)" if spec.secret_env else ""))
    if spec.type == "file":
        d = Path(spec.dir or "").expanduser()
        parent = d if d.exists() else d.parent
        if not os.access(parent, os.W_OK):
            return Check(label, "fail", f"{d} is not writable")
        return Check(label, "ok", str(d))
    try:
        _hooks.load_callable(spec.entry or "")
    except (ImportError, AttributeError, LookupError, ValueError) as e:
        return Check(label, "fail", f"{spec.entry}: {type(e).__name__}: {e}")
    return Check(label, "ok", spec.entry or "")


def run(ctx: loop.Context, render: bool = True, env: dict[str, str] | None = None) -> list[Check]:
    env = dict(os.environ) if env is None else env
    cfg = ctx.config
    out: list[Check] = []
    v = sys.version_info
    out.append(Check("python", "ok" if v >= (3, 11) else "fail", f"{v.major}.{v.minor}.{v.micro}, inkback {__version__}"))
    out.append(Check("config", "warn" if cfg.warnings else "ok",
                     (", ".join(cfg.sources) or "defaults only (run `inkback init`)")
                     + (f"; {len(cfg.warnings)} warning(s): " + "; ".join(cfg.warnings) if cfg.warnings else "")))
    vault = ctx.vault
    if not vault.is_dir():
        out.append(Check("vault", "fail", f"{vault} is not a folder (set vault in inkback.toml or pass --vault)"))
        return out
    if not os.access(vault, os.W_OK):
        out.append(Check("vault", "fail", f"{vault} is not writable; replies could not be written"))
    else:
        kind = "Obsidian vault" if (vault / ".obsidian").is_dir() else "folder (no .obsidian/)"
        out.append(Check("vault", "ok", f"{vault} ({kind})"))
    ed = ctx.editor
    try:
        cands = list(ed.list_ink_candidates())
    except OSError as e:
        out.append(Check("editor", "fail", f"{ed.name}: listing ink failed: {e}"))
        cands = []
    else:
        out.append(Check("editor", "ok", f"{ed.name}: {len(cands)} ink file(s)"))
    if ed.name == "pencil-layer":
        plug = vault / ".obsidian" / "plugins" / core.PLUGIN_ID
        if plug.is_dir():
            out.append(Check("plugin", "ok", f"{core.PLUGIN_ID} installed; ink folder {core.ink_folder(vault)}"))
        else:
            out.append(Check("plugin", "warn", f"{plug} not found; ink is read from {core.ink_folder(vault)}/ "
                             "once the plugin syncs it"))
    try:
        rows = core.scan(vault, ed)
    except (OSError, core.ReviewError) as e:
        out.append(Check("sidecars", "fail", f"scan failed: {e}"))
    else:
        bad = [r["note"] for r in rows if r.get("malformed")]
        orphan = [r["note"] for r in rows if not r.get("note_exists")]
        status = "warn" if bad or orphan else "ok"
        detail = f"{len(rows)} read, {sum(1 for r in rows if r['status'] != 'seen')} new or changed"
        if bad:
            detail += f"; malformed: {', '.join(bad[:5])}"
        if orphan:
            detail += f"; note missing: {', '.join(orphan[:5])}"
        out.append(Check("sidecars", status, detail))
    chrome = core.find_chrome()
    if chrome:
        try:
            r = subprocess.run([chrome, "--version"], capture_output=True, text=True, timeout=20, check=False)
            ver = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else "version unknown"
            out.append(Check("chromium", "ok", f"{chrome} ({ver})"))
        except (OSError, subprocess.SubprocessError) as e:
            out.append(Check("chromium", "warn", f"{chrome} did not start ({e}); renders fall back to SVG"))
    else:
        out.append(Check("chromium", "warn", "not found: renders are SVG with the estimated layout. For PNG pages "
                         "install chromium-headless-shell (`playwright install chromium-headless-shell`) or set "
                         "INKBACK_CHROME"))
    if render:
        out.append(_render_check(cfg.render_format, cfg.render_layout))
    state = core.state_dir()
    try:
        state.mkdir(parents=True, exist_ok=True)
        ok = os.access(state, os.W_OK)
    except OSError:
        ok = False
    out.append(Check("state", "ok" if ok else "fail", f"{state}" + ("" if ok else " is not writable")))
    if loop.off_file().exists():
        out.append(Check("watcher", "warn", f"OFF switch present ({loop.off_file()}); watch does nothing until removed"))
    st = loop.status(vault)
    if st["outbox"]:
        out.append(Check("outbox", "warn", f"{st['outbox']} undelivered event(s); watch retries them each pass"))
    for i, spec in enumerate(cfg.hooks):
        out.append(_hook_check(i, spec, env))
    extra = [e for e in ("INKBACK_ON_INK", "INKBACK_WEBHOOK") if env.get(e, "").strip()]
    if not cfg.hooks and not extra:
        out.append(Check("hooks", "warn", "none configured: rounds are written to event.json only. Add [[hooks]] "
                         "to inkback.toml, pass `watch --on-ink CMD`, or use `inkback mcp`"))
    elif extra:
        out.append(Check("hooks", "ok", "from env: " + ", ".join(extra)))
    plugins = sorted(f"{g.split('.')[-1]}:{ep.name}" for g in ("inkback.editors", "inkback.hooks")
                     for ep in entry_points(group=g))
    if plugins:
        out.append(Check("plugins", "ok", ", ".join(plugins)))
    return out


def _render_check(fmt: str, layout: str) -> Check:
    with tempfile.TemporaryDirectory(prefix="inkback-doctor-") as td:
        v = Path(td) / "vault"
        (v / core.DEFAULT_INK_FOLDER).mkdir(parents=True)
        (v / "doctor.md").write_text(SMOKE_NOTE, encoding="utf-8")
        (v / core.DEFAULT_INK_FOLDER / "doctor.md.json").write_text(
            SMOKE_INK % core.hash_line("A line with ink on it."), encoding="utf-8")
        try:
            res = core.render("doctor.md", Path(td) / "out", v, fmt=fmt, layout=layout)
        except (core.ReviewError, OSError, subprocess.SubprocessError) as e:
            return Check("render", "fail", f"{type(e).__name__}: {e}")
        files = res["pngs"] + res["svgs"]
        if res["clusters"] != 1 or not files:
            return Check("render", "fail", f"smoke render produced {res['clusters']} clusters, {len(files)} pages")
        return Check("render", "ok", f"{res['layout_engine']} layout, {', '.join(sorted({Path(f).suffix[1:] for f in files}))} pages")


def failed(checks: list[Check]) -> bool:
    return any(c.status == "fail" for c in checks)

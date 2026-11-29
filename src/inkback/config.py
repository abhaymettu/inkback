"""Settings for inkback, layered: built-in defaults, then the user file, then the project file, then INKBACK_*
environment variables, then command-line flags.

Files (TOML, read with the stdlib `tomllib`):

- user:    `$XDG_CONFIG_HOME/inkback/inkback.toml` (else `~/.config/inkback/inkback.toml`)
- project: `$INKBACK_CONFIG` if set, else the first `inkback.toml` or `.inkback.toml` found walking up from the
           current directory, else one at the vault root

Every key is optional. `docs/CONFIGURATION.md` is the reference; `inkback init` writes a starter file.
"""

from __future__ import annotations

import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .core import ReviewError

CONFIG_NAMES = ("inkback.toml", ".inkback.toml")
CALLOUT_STYLES = ("obsidian", "github", "blockquote", "template")
RENDER_FORMATS = ("auto", "png", "svg", "both")
RENDER_LAYOUTS = ("auto", "chromium", "estimate")
HOOK_TYPES = ("shell", "webhook", "file", "python")
HOOK_EVENTS = ("ink", "approved")


class ConfigError(ReviewError):
    """A config file that cannot be used as written. The message names the file and the key."""


@dataclass(frozen=True)
class HookSpec:
    """One delivery target. `type` picks the adapter; the rest are that adapter's options."""

    type: str
    name: str | None = None
    command: str | None = None  # shell
    url: str | None = None  # webhook
    secret_env: str | None = None  # webhook: env var holding the HMAC secret (never the secret itself)
    headers: dict[str, str] = field(default_factory=dict)  # webhook
    dir: str | None = None  # file
    entry: str | None = None  # python: "package.module:function" or an `inkback.hooks` entry point name
    timeout_s: float | None = None
    events: tuple[str, ...] = HOOK_EVENTS
    source: str | None = field(default=None, compare=False)  # "<file>: hooks[i]", for error messages

    @property
    def target(self) -> str:
        """The string the hook is keyed, routed and retried under (matches the adapter's `.target`)."""
        if self.type == "webhook":
            return self.url or ""
        if self.type == "file":
            return f"file:{self.dir}"
        if self.type == "python":
            e = self.entry or ""
            return e if e.startswith(("python:", "plugin:")) else (f"python:{e}" if ":" in e else f"plugin:{e}")
        return self.command or ""


@dataclass(frozen=True)
class Route:
    """Notes matching `glob` (vault-relative, `**` allowed) get this owner and, when `hooks` is set, only those hooks."""

    glob: str
    owner: str | None = None
    hooks: tuple[str, ...] | None = None


REVIEW_STATUSES = ("waiting_for_ink", "routed", "answered", "approved")
_FM_NAME = re.compile(r"^[A-Za-z_][\w-]*$")


@dataclass(frozen=True)
class FrontmatterMap:
    """Where the review state lives in note frontmatter: the names of the three keys, and the stored text of each
    status. inkback works on the canonical names (review_status, review_round, review_owner) and translates at the
    note boundary, renaming a key on its own line, so the line count and every ink anchor are unaffected."""

    status: str = "review_status"
    round: str = "review_round"
    owner: str = "review_owner"
    status_values: tuple[tuple[str, str], ...] = ()  # (canonical status, stored text)

    @property
    def is_default(self) -> bool:
        return self == FrontmatterMap()

    def key(self, canonical: str) -> str:
        """The configured name for review_status, review_round or review_owner."""
        return getattr(self, canonical.removeprefix("review_"))

    def store(self, status: str) -> str:
        return dict(self.status_values).get(status, status)

    def canonical(self, stored: str) -> str:
        return {v: k for k, v in self.status_values}.get(stored, stored)


@dataclass(frozen=True)
class Config:
    vault: Path | None = None
    editor: str = "pencil-layer"
    editor_options: dict[str, Any] = field(default_factory=dict)
    debounce_s: float = 15.0
    interval_s: float = 15.0
    wait_s: float = 60.0
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    callout: str = "obsidian"
    callout_template: str | None = None
    prompt_template: str | None = None
    approve_text: str = "Approve and go forward"
    archive_dir: Path | None = None
    render_format: str = "auto"
    render_layout: str = "auto"
    render_crops: bool = False
    frontmatter: FrontmatterMap = field(default_factory=FrontmatterMap)
    hooks: tuple[HookSpec, ...] = ()
    routes: tuple[Route, ...] = ()
    sources: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def route_for(self, note_rel: str) -> Route | None:
        """The first route whose glob matches the note, or None."""
        for r in self.routes:
            if glob_match(r.glob, note_rel):
                return r
        return None

    def wants(self, note_rel: str) -> bool:
        """True when the note passes the include and exclude globs."""
        if self.include and not any(glob_match(g, note_rel) for g in self.include):
            return False
        return not any(glob_match(g, note_rel) for g in self.exclude)


_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def glob_match(pattern: str, path: str) -> bool:
    """Match a POSIX path against a glob where `*` stays inside one folder and `**` crosses folders."""
    rx = _GLOB_CACHE.get(pattern)
    if rx is None:
        out, i = [], 0
        while i < len(pattern):
            c = pattern[i]
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            elif pattern.startswith("**", i):
                out.append(".*")
                i += 2
            elif c == "*":
                out.append("[^/]*")
                i += 1
            elif c == "?":
                out.append("[^/]")
                i += 1
            else:
                out.append(re.escape(c))
                i += 1
        rx = _GLOB_CACHE[pattern] = re.compile("".join(out) + r"\Z")
    return rx.match(path) is not None


# ---------------------------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------------------------


def _discovery(env: dict[str, str] | None, key: str) -> str | None:
    """A file-discovery variable: from `env` when it has the key, else from the process environment."""
    return env[key] if env is not None and key in env else os.environ.get(key)


def user_config_path(env: dict[str, str] | None = None) -> Path:
    base = _discovery(env, "XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "inkback" / "inkback.toml"


def find_project_config(start: Path | None = None, vault: Path | None = None,
                        env: dict[str, str] | None = None) -> Path | None:
    """$INKBACK_CONFIG, else the nearest inkback.toml / .inkback.toml from `start` upward, else one at the vault."""
    forced = _discovery(env, "INKBACK_CONFIG")
    if forced:
        p = Path(forced).expanduser()
        if not p.is_file():
            raise ConfigError(f"INKBACK_CONFIG points at {p}, which is not a file")
        return p
    if start is not None:
        d = start.resolve()
        for cand in (d, *d.parents):
            for name in CONFIG_NAMES:
                if (cand / name).is_file():
                    return cand / name
    if vault is not None:
        for name in CONFIG_NAMES:
            if (vault / name).is_file():
                return vault / name
    return None


# ---------------------------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------------------------

_TOP = {"vault", "editor", "watch", "reply", "prompt", "approve", "render", "frontmatter", "hooks", "routes"}
_SECTIONS = {
    "editor": {"name", "options"},
    "watch": {"debounce_s", "interval_s", "include", "exclude"},
    "reply": {"callout", "template", "wait_s"},
    "prompt": {"template"},
    "approve": {"text", "archive_dir"},
    "render": {"format", "layout", "crops"},
    "frontmatter": {"status", "round", "owner", "status_values"},
}
_HOOK_KEYS = {"type", "name", "command", "url", "secret_env", "headers", "dir", "entry", "timeout_s", "events"}
_ROUTE_KEYS = {"glob", "owner", "hooks"}


def _num(src: str, key: str, v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, int | float) or v < 0:
        raise ConfigError(f"{src}: {key} must be a non-negative number, got {v!r}")
    return float(v)


def _str(src: str, key: str, v: Any) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ConfigError(f"{src}: {key} must be a non-empty string, got {v!r}")
    return v


def _strs(src: str, key: str, v: Any) -> tuple[str, ...]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ConfigError(f"{src}: {key} must be a string or a list of strings")
    return tuple(v)


def _path(base: Path, v: str) -> Path:
    p = Path(v).expanduser()
    return p if p.is_absolute() else (base / p)


def _hook(src: str, i: int, raw: Any, base: Path, warn: list[str]) -> HookSpec:
    where = f"{src}: hooks[{i}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a table")
    for k in raw:
        if k not in _HOOK_KEYS:
            warn.append(f"{where}: unknown key {k!r}")
    t = raw.get("type") or ("webhook" if "url" in raw else "file" if "dir" in raw else "python" if "entry" in raw else "shell")
    if t not in HOOK_TYPES:
        raise ConfigError(f"{where}: type must be one of {', '.join(HOOK_TYPES)}, got {t!r}")
    need = {"shell": "command", "webhook": "url", "file": "dir", "python": "entry"}[t]
    if not isinstance(raw.get(need), str) or not raw[need].strip():
        raise ConfigError(f"{where}: a {t} hook needs {need} = \"...\"")
    if t == "webhook" and not raw["url"].startswith(("http://", "https://")):
        raise ConfigError(f"{where}: url must start with http:// or https://")
    headers = raw.get("headers") or {}
    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise ConfigError(f"{where}: headers must be a table of strings")
    events = _strs(where, "events", raw.get("events", list(HOOK_EVENTS)))
    bad = [e for e in events if e not in HOOK_EVENTS]
    if bad:
        raise ConfigError(f"{where}: events can only list {', '.join(HOOK_EVENTS)}, got {', '.join(bad)}")
    for k in ("name", "secret_env"):
        if k in raw:
            if not isinstance(raw[k], str) or not raw[k].strip():
                raise ConfigError(f"{src}: hooks[{i}].{k} must be a non-empty string, got {raw[k]!r}")
    if "timeout_s" in raw and (_num(where, "timeout_s", raw["timeout_s"]) <= 0):
        raise ConfigError(f"{src}: hooks[{i}].timeout_s must be a positive number, got {raw['timeout_s']!r}")
    command = raw.get("command")
    if t == "shell" and command and (command.startswith("./") or command.startswith("../")):
        head, sep, rest = command.partition(" ")  # a script next to the config file, then its arguments
        script = str(_path(base, head))
        quoted = (f'"{script}"' if " " in script else script) if os.name == "nt" else shlex.quote(script)
        command = quoted + sep + rest
    return HookSpec(
        type=t, name=raw.get("name"), command=command, url=raw.get("url"), secret_env=raw.get("secret_env"),
        headers=dict(headers), dir=str(_path(base, raw["dir"])) if t == "file" else None, entry=raw.get("entry"),
        timeout_s=_num(where, "timeout_s", raw["timeout_s"]) if "timeout_s" in raw else None, events=events,
        source=where,
    )


def _add_hooks(have: tuple[HookSpec, ...], new: list[HookSpec]) -> tuple[HookSpec, ...]:
    """Hooks accumulate across files; two entries with one name or one target would shadow each other, so that is
    an error naming both."""
    out = list(have)
    for h in new:
        for o in out:
            if h.name and h.name == o.name:
                raise ConfigError(f"{h.source}: hook name {h.name!r} is already used by {o.source}")
            if h.target == o.target:
                raise ConfigError(f"{h.source}: hook target {h.target!r} is already configured by {o.source}; "
                                  "merge the two entries (events takes a list)")
        out.append(h)
    return tuple(out)


def _frontmatter(src: str, raw: dict, cur: FrontmatterMap) -> FrontmatterMap:
    names = {}
    for k in ("status", "round", "owner"):
        if k in raw:
            v = _str(src, f"frontmatter.{k}", raw[k]).strip()
            if not _FM_NAME.match(v):
                raise ConfigError(f"{src}: frontmatter.{k} must be a YAML key (letters, digits, _ or -), got {v!r}")
            names[k] = v
    values = dict(cur.status_values)
    sv = raw.get("status_values")
    if sv is not None:
        if not isinstance(sv, dict):
            raise ConfigError(f"{src}: [frontmatter.status_values] must be a table")
        for k, v in sv.items():
            if k not in REVIEW_STATUSES:
                raise ConfigError(f"{src}: frontmatter.status_values.{k}: not a status ({', '.join(REVIEW_STATUSES)})")
            values[k] = _str(src, f"frontmatter.status_values.{k}", v).strip()
    out = replace(cur, **names, status_values=tuple(sorted(values.items())))
    keys = [out.status, out.round, out.owner]
    if len(set(keys)) != 3:
        raise ConfigError(f"{src}: frontmatter.status, round and owner must be three different keys, got {keys}")
    stored = [out.store(s) for s in REVIEW_STATUSES]
    if len(set(stored)) != len(stored):
        raise ConfigError(f"{src}: frontmatter.status_values must give each status its own text, got {stored}")
    return out


def parse(data: dict[str, Any], src: str, base: Path, cfg: Config | None = None) -> Config:
    """Apply one parsed TOML document on top of `cfg`. Relative paths are taken from `base` (the file's folder)."""
    cfg = cfg or Config()
    warn = list(cfg.warnings)
    upd: dict[str, Any] = {}
    for k in data:
        if k not in _TOP:
            warn.append(f"{src}: unknown key {k!r}")
    for sec, keys in _SECTIONS.items():
        v = data.get(sec)
        if isinstance(v, dict):
            for k in v:
                if k not in keys:
                    warn.append(f"{src}: unknown key {sec}.{k}")
        elif v is not None and sec != "editor":
            raise ConfigError(f"{src}: [{sec}] must be a table")
    if "vault" in data:
        upd["vault"] = _path(base, _str(src, "vault", data["vault"]))
    ed = data.get("editor")
    if isinstance(ed, str):
        upd["editor"] = _str(src, "editor", ed)
    elif isinstance(ed, dict):
        if "name" in ed:
            upd["editor"] = _str(src, "editor.name", ed["name"])
        if "options" in ed:
            if not isinstance(ed["options"], dict):
                raise ConfigError(f"{src}: editor.options must be a table, got {ed['options']!r}")
            upd["editor_options"] = {**cfg.editor_options, **ed["options"]}
    elif ed is not None:
        raise ConfigError(f"{src}: editor must be a name or an [editor] table, got {ed!r}")
    w = data.get("watch") or {}
    for k in ("debounce_s", "interval_s"):
        if k in w:
            upd[k] = _num(src, f"watch.{k}", w[k])
    for k in ("include", "exclude"):
        if k in w:
            upd[k] = _strs(src, f"watch.{k}", w[k])
    r = data.get("reply") or {}
    if "callout" in r:
        if r["callout"] not in CALLOUT_STYLES:
            raise ConfigError(f"{src}: reply.callout must be one of {', '.join(CALLOUT_STYLES)}, got {r['callout']!r}")
        upd["callout"] = r["callout"]
    if "template" in r:
        upd["callout_template"] = str(_path(base, _str(src, "reply.template", r["template"])))
        upd.setdefault("callout", "template")
    if "wait_s" in r:
        upd["wait_s"] = _num(src, "reply.wait_s", r["wait_s"])
    p = data.get("prompt") or {}
    if "template" in p:
        upd["prompt_template"] = str(_path(base, _str(src, "prompt.template", p["template"])))
    a = data.get("approve") or {}
    if "text" in a:
        upd["approve_text"] = _str(src, "approve.text", a["text"]).strip()
    if "archive_dir" in a:
        upd["archive_dir"] = _path(base, _str(src, "approve.archive_dir", a["archive_dir"]))
    rd = data.get("render") or {}
    if "format" in rd:
        if rd["format"] not in RENDER_FORMATS:
            raise ConfigError(f"{src}: render.format must be one of {', '.join(RENDER_FORMATS)}, got {rd['format']!r}")
        upd["render_format"] = rd["format"]
    if "layout" in rd:
        if rd["layout"] not in RENDER_LAYOUTS:
            raise ConfigError(f"{src}: render.layout must be one of {', '.join(RENDER_LAYOUTS)}, got {rd['layout']!r}")
        upd["render_layout"] = rd["layout"]
    if "crops" in rd:
        if not isinstance(rd["crops"], bool):
            raise ConfigError(f"{src}: render.crops must be true or false, got {rd['crops']!r}")
        upd["render_crops"] = rd["crops"]
    fmt = data.get("frontmatter") or {}
    if fmt:
        upd["frontmatter"] = _frontmatter(src, fmt, cfg.frontmatter)
    if "hooks" in data:
        if not isinstance(data["hooks"], list):
            raise ConfigError(f"{src}: hooks must be an array of tables ([[hooks]])")
        upd["hooks"] = _add_hooks(cfg.hooks, [_hook(src, i, h, base, warn) for i, h in enumerate(data["hooks"])])
    if "routes" in data:
        if not isinstance(data["routes"], list):
            raise ConfigError(f"{src}: routes must be an array of tables ([[routes]])")
        routes = []
        for i, rr in enumerate(data["routes"]):
            if not isinstance(rr, dict) or not isinstance(rr.get("glob"), str):
                raise ConfigError(f"{src}: routes[{i}] needs glob = \"...\"")
            for k in rr:
                if k not in _ROUTE_KEYS:
                    warn.append(f"{src}: routes[{i}]: unknown key {k!r}")
            hooks = _strs(src, f"routes[{i}].hooks", rr["hooks"]) if "hooks" in rr else None
            if "owner" in rr and not isinstance(rr["owner"], str):
                raise ConfigError(f"{src}: routes[{i}].owner must be a string, got {rr['owner']!r}")
            routes.append(Route(rr["glob"], rr.get("owner"), hooks))
        upd["routes"] = tuple(routes) + cfg.routes
    if upd.get("callout") == "template" and not (upd.get("callout_template") or cfg.callout_template):
        raise ConfigError(f"{src}: reply.callout = \"template\" needs reply.template = \"path/to/callout.md\"")
    return replace(cfg, **upd, sources=cfg.sources + (src,), warnings=tuple(warn))


def read_file(path: Path, cfg: Config | None = None) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"{path}: cannot read ({e.strerror})") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML ({e})") from e
    return parse(data, str(path), path.parent, cfg)


def with_editor(cfg: Config, name: str) -> dict[str, Any]:
    """Fields for switching to editor `name`; [editor] options written for a different editor are dropped."""
    return {"editor": name} if name == cfg.editor else {"editor": name, "editor_options": {}}


_ENV_NUM = {"INKBACK_DEBOUNCE_S": "debounce_s", "INKBACK_INTERVAL_S": "interval_s", "INKBACK_WAIT_S": "wait_s"}


def apply_env(cfg: Config, env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ) if env is None else env
    upd: dict[str, Any] = {}
    if env.get("INKBACK_VAULT"):
        upd["vault"] = Path(env["INKBACK_VAULT"]).expanduser()
    if env.get("INKBACK_EDITOR"):
        upd.update(with_editor(cfg, env["INKBACK_EDITOR"]))
    for var, key in _ENV_NUM.items():
        if env.get(var):
            try:
                upd[key] = float(env[var])
            except ValueError as e:
                raise ConfigError(f"{var} must be a number, got {env[var]!r}") from e
            if upd[key] < 0:
                raise ConfigError(f"{var} must be a non-negative number, got {env[var]!r}")
    if env.get("INKBACK_CALLOUT"):
        if env["INKBACK_CALLOUT"] not in CALLOUT_STYLES[:3]:
            raise ConfigError(f"INKBACK_CALLOUT must be one of {', '.join(CALLOUT_STYLES[:3])}")
        upd["callout"] = env["INKBACK_CALLOUT"]
    if env.get("INKBACK_FORMAT"):
        if env["INKBACK_FORMAT"] not in RENDER_FORMATS:
            raise ConfigError(f"INKBACK_FORMAT must be one of {', '.join(RENDER_FORMATS)}")
        upd["render_format"] = env["INKBACK_FORMAT"]
    if env.get("INKBACK_LAYOUT"):
        if env["INKBACK_LAYOUT"] not in RENDER_LAYOUTS:
            raise ConfigError(f"INKBACK_LAYOUT must be one of {', '.join(RENDER_LAYOUTS)}")
        upd["render_layout"] = env["INKBACK_LAYOUT"]
    if env.get("INKBACK_CROPS"):
        upd["render_crops"] = env["INKBACK_CROPS"].strip().lower() in ("1", "true", "yes", "on")
    return replace(cfg, **upd) if upd else cfg


def load(vault: Path | None = None, start: Path | None = None, path: Path | None = None,
         env: dict[str, str] | None = None, user: bool = True) -> Config:
    """Defaults, then the user file, then the project file (`path`, else discovered), then the environment.
    An explicit `vault` argument (a CLI flag or a library caller) wins over every layer."""
    cfg = Config()
    up = user_config_path(env)
    if user and up.is_file():
        cfg = read_file(up, cfg)
    project = path or find_project_config(start, vault, env)
    if project is not None and str(project) not in cfg.sources:
        cfg = read_file(project, cfg)
    cfg = apply_env(cfg, env)
    if vault is not None:
        cfg = replace(cfg, vault=vault)
    if cfg.vault is not None:
        vroot = cfg.vault.expanduser()
        cfg = replace(cfg, vault=vroot)
        if path is None and project is None:
            vp = find_project_config(None, vroot, env) if not _discovery(env, "INKBACK_CONFIG") else None
            if vp is not None and str(vp) not in cfg.sources:
                cfg = apply_env(read_file(vp, cfg), env)
                cfg = replace(cfg, vault=vault or vroot)
    return cfg

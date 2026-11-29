"""Delivery adapters: where each round's event goes.

Every hook has a `target` string. It is how a failed delivery is stored in the retry outbox, and `make_hook`
turns it back into a hook, so retries survive a restart without ever writing a secret to disk:

    https://...        webhook (JSON POST; HMAC-signed when its config names a secret_env)
    file:<dir>         drop `<event id>.json` into a folder
    python:<mod:fn>    call a Python function with the event dict
    plugin:<name>      call an installed `inkback.hooks` entry point
    anything else      a shell command, event JSON on stdin and INKBACK_* in the environment
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from ..config import HOOK_EVENTS, HookSpec

HOOK_TIMEOUT_S = 120.0
WEBHOOK_TIMEOUT_S = 30.0
SIGNATURE_HEADER = "X-Inkback-Signature-256"

#: last failure per target, for `inkback status` and the log (never contains a secret)
last_error: dict[str, str] = {}


def _fail(target: str, why: str) -> bool:
    last_error[target] = why[-400:]
    return False


def hook_env(event: dict[str, Any], base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env.update({
        "INKBACK_EVENT": str(event.get("event", "")),
        "INKBACK_NOTE": str(event.get("note_path", "")),
        "INKBACK_NOTE_REL": str(event.get("note", "")),
        "INKBACK_ROUND": str(event.get("round", "")),
        "INKBACK_PROMPT": str(event.get("prompt", "")),
        "INKBACK_ANCHORED": str(event.get("anchored") or ""),
        "INKBACK_PNGS": " ".join(event.get("pngs") or []),
        "INKBACK_SVGS": " ".join(event.get("svgs") or []),
        "INKBACK_IMAGES": " ".join(event.get("images") or event.get("pngs") or []),
        "INKBACK_OWNER": str(event.get("owner") or ""),
        "INKBACK_VAULT": str(event.get("vault") or env.get("INKBACK_VAULT", "")),
        "INKBACK_ROUND_DIR": str(event.get("round_dir") or ""),
        "INKBACK_EVENT_ID": str(event.get("id") or ""),
    })
    return env


class ShellHook:
    def __init__(self, command: str, timeout_s: float | None = None, events: tuple[str, ...] = HOOK_EVENTS) -> None:
        self.command = command
        self.target = command
        self.timeout_s = HOOK_TIMEOUT_S if timeout_s is None else timeout_s
        self.events = events

    def send(self, event: dict[str, Any]) -> bool:
        body = json.dumps(event, ensure_ascii=False)
        try:
            r = subprocess.run(self.command, shell=True, input=body, capture_output=True, text=True,
                               env=hook_env(event), timeout=self.timeout_s, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            return _fail(self.target, f"{type(e).__name__}: {e}")
        if r.returncode != 0:
            return _fail(self.target, f"exit {r.returncode}: {r.stderr.strip()}")
        return True


def sign(secret: str, body: bytes) -> str:
    """The value of X-Inkback-Signature-256: `sha256=` + hex HMAC-SHA256 of the raw request body."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, header: str | None) -> bool:
    """Receiver side: constant-time check of an X-Inkback-Signature-256 header."""
    return bool(header) and hmac.compare_digest(sign(secret, body), str(header))


class WebhookHook:
    def __init__(self, url: str, secret: str | None = None, headers: dict[str, str] | None = None,
                 timeout_s: float | None = None, events: tuple[str, ...] = HOOK_EVENTS) -> None:
        self.url = url
        self.target = url
        self.secret = secret
        self.headers = dict(headers or {})
        self.timeout_s = WEBHOOK_TIMEOUT_S if timeout_s is None else timeout_s
        self.events = events

    def request(self, event: dict[str, Any]) -> urllib.request.Request:
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "inkback",
                   "X-Inkback-Event": str(event.get("event", "")), "X-Inkback-Delivery": str(event.get("id", "")),
                   "X-Inkback-Timestamp": str(int(time.time())), **self.headers}
        if self.secret:
            headers[SIGNATURE_HEADER] = sign(self.secret, body)
        return urllib.request.Request(self.url, data=body, method="POST", headers=headers)

    def send(self, event: dict[str, Any]) -> bool:
        try:
            with urllib.request.urlopen(self.request(event), timeout=self.timeout_s) as r:  # noqa: S310 (user's URL)
                if not 200 <= r.status < 300:
                    return _fail(self.target, f"HTTP {r.status}")
                return True
        except urllib.error.HTTPError as e:
            e.close()
            return _fail(self.target, f"HTTP {e.code}")
        except (OSError, urllib.error.URLError, ValueError) as e:
            return _fail(self.target, f"{type(e).__name__}: {e}")


_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class FileDropHook:
    """Writes each event to `<dir>/<event id>.json` (atomic, unsafe filename characters as `_`), for a queue another process drains."""

    def __init__(self, dir: str | Path, events: tuple[str, ...] = HOOK_EVENTS) -> None:
        self.dir = Path(dir).expanduser()
        self.target = f"file:{dir}"
        self.events = events

    def send(self, event: dict[str, Any]) -> bool:
        from ..loop import atomic_write

        name = _SAFE.sub("_", str(event.get("id") or f"{event.get('event', 'event')}-{time.time_ns()}")).strip("_")
        try:
            atomic_write(self.dir / f"{name}.json", json.dumps(event, indent=2, ensure_ascii=False) + "\n")
        except OSError as e:
            return _fail(self.target, f"{type(e).__name__}: {e}")
        return True


def load_callable(entry: str) -> Callable[[dict[str, Any]], Any]:
    """`package.module:function`, or the name of an installed `inkback.hooks` entry point."""
    if ":" in entry:
        mod, _, attr = entry.partition(":")
        obj: Any = importlib.import_module(mod)
        for part in attr.split("."):
            obj = getattr(obj, part)
        return obj
    for ep in entry_points(group="inkback.hooks"):
        if ep.name == entry:
            return ep.load()
    raise LookupError(f"no inkback.hooks entry point named {entry!r}")


class PythonHook:
    """Calls fn(event). A return of False (or an exception) means not delivered; anything else means delivered."""

    def __init__(self, entry: str | Callable[[dict[str, Any]], Any], events: tuple[str, ...] = HOOK_EVENTS) -> None:
        if callable(entry):
            self._fn: Callable[[dict[str, Any]], Any] | None = entry
            self.target = f"python:{getattr(entry, '__module__', '?')}:{getattr(entry, '__qualname__', '?')}"
        else:
            self._fn = None
            self.target = entry if entry.startswith(("python:", "plugin:")) else (
                f"python:{entry}" if ":" in entry else f"plugin:{entry}")
        self.entry = self.target.split(":", 1)[1]
        self.events = events

    def send(self, event: dict[str, Any]) -> bool:
        try:
            fn = self._fn or load_callable(self.entry)
            return fn(event) is not False
        except Exception as e:  # a plugin may raise anything; it must not stop the watcher
            return _fail(self.target, f"{type(e).__name__}: {e}")


def from_spec(spec: HookSpec, env: dict[str, str] | None = None) -> ShellHook | WebhookHook | FileDropHook | PythonHook:
    env = dict(os.environ) if env is None else env
    if spec.type == "webhook":
        assert spec.url
        secret = env.get(spec.secret_env) if spec.secret_env else None
        return WebhookHook(spec.url, secret, spec.headers, spec.timeout_s, spec.events)
    if spec.type == "file":
        assert spec.dir
        return FileDropHook(spec.dir, spec.events)
    if spec.type == "python":
        assert spec.entry
        return PythonHook(spec.entry, spec.events)
    assert spec.command
    return ShellHook(spec.command, spec.timeout_s, spec.events)


def make_hook(target: str) -> ShellHook | WebhookHook | FileDropHook | PythonHook:
    """Rebuild a hook from its target string (no secret: configured webhooks are looked up in a HookSet first)."""
    if target.startswith(("http://", "https://")):
        return WebhookHook(target, os.environ.get("INKBACK_WEBHOOK_SECRET"))
    if target.startswith("file:"):
        return FileDropHook(target[5:])
    if target.startswith(("python:", "plugin:")):
        return PythonHook(target)
    return ShellHook(target)


class HookSet:
    """The configured hooks by target, used as the watcher's sender: sender(target, event) -> delivered."""

    def __init__(self, hooks: list[Any] | None = None) -> None:
        self.hooks: dict[str, Any] = {}
        self.names: dict[str, str] = {}
        for h in hooks or []:
            self.add(h)

    def add(self, hook: Any, name: str | None = None) -> None:
        self.hooks[hook.target] = hook
        if name:
            self.names[name] = hook.target

    @classmethod
    def from_specs(cls, specs: tuple[HookSpec, ...] | list[HookSpec], env: dict[str, str] | None = None) -> HookSet:
        hs = cls()
        for s in specs:
            hs.add(from_spec(s, env), s.name)
        return hs

    @property
    def targets(self) -> list[str]:
        return list(self.hooks)

    def get(self, target: str) -> Any:
        return self.hooks.get(target) or make_hook(target)

    def wants(self, target: str, event_name: str) -> bool:
        return event_name in getattr(self.get(target), "events", HOOK_EVENTS)

    def __call__(self, target: str, event: dict[str, Any]) -> bool:
        try:
            return bool(self.get(target).send(event))
        except Exception as e:  # a custom adapter that raises is a failed delivery
            return _fail(target, f"{type(e).__name__}: {e}")


def default_sender(target: str, event: dict[str, Any]) -> bool:
    return bool(make_hook(target).send(event))

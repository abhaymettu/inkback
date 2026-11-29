"""`inkback service`: a systemd user unit or a macOS LaunchAgent that keeps `inkback watch` running."""

from __future__ import annotations

import os
import shlex
import sys
from xml.sax.saxutils import escape

from . import core, loop

LABEL = "com.github.abhaymettu.inkback"


def command(ctx: loop.Context, on_ink: list[str] | None, webhooks: list[str] | None) -> list[str]:
    cmd = [sys.executable, "-m", "inkback", "--vault", str(ctx.vault)]
    if ctx.config.sources:
        cmd += ["--config", ctx.config.sources[-1]]
    cmd.append("watch")
    for h in on_ink or []:
        cmd += ["--on-ink", h]
    for w in webhooks or []:
        cmd += ["--webhook", w]
    return cmd


def _env() -> dict[str, str]:
    keep = ("PATH", "INKBACK_STATE", "INKBACK_CHROME", "INKBACK_CHROME_TIMEOUT_S", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "HOME")
    return {k: os.environ[k] for k in keep if os.environ.get(k)}


def systemd(ctx: loop.Context, on_ink: list[str] | None = None, webhooks: list[str] | None = None) -> str:
    env = "".join(f"Environment={shlex.quote(f'{k}={v}')}\n" for k, v in _env().items() if k != "HOME")
    return (
        "[Unit]\nDescription=inkback: Apple Pencil review rounds for your agent\nAfter=network-online.target\n\n"
        "[Service]\nType=simple\n"
        f"ExecStart={shlex.join(command(ctx, on_ink, webhooks))}\n{env}"
        "Restart=on-failure\nRestartSec=10\n\n[Install]\nWantedBy=default.target\n"
    )


def launchd(ctx: loop.Context, on_ink: list[str] | None = None, webhooks: list[str] | None = None) -> str:
    args = "".join(f"    <string>{escape(a)}</string>\n" for a in command(ctx, on_ink, webhooks))
    env = "".join(f"    <key>{escape(k)}</key><string>{escape(v)}</string>\n" for k, v in _env().items())
    log = escape(str(core.state_dir() / "watch.log"))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n<dict>\n'
        f"  <key>Label</key><string>{LABEL}</string>\n"
        f"  <key>ProgramArguments</key>\n  <array>\n{args}  </array>\n"
        f"  <key>EnvironmentVariables</key>\n  <dict>\n{env}  </dict>\n"
        "  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n"
        f"  <key>StandardOutPath</key><string>{log}</string>\n  <key>StandardErrorPath</key><string>{log}</string>\n"
        "</dict>\n</plist>\n"
    )


def render(kind: str, ctx: loop.Context, on_ink: list[str] | None = None, webhooks: list[str] | None = None) -> str:
    return launchd(ctx, on_ink, webhooks) if kind == "launchd" else systemd(ctx, on_ink, webhooks)


def next_steps(kind: str, path: str) -> str:
    if kind == "launchd":
        return f"load it with: launchctl bootstrap gui/$(id -u) {path}"
    return "enable it with: systemctl --user daemon-reload && systemctl --user enable --now inkback.service"

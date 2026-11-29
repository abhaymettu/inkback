"""inkback command line. Run `inkback --help` for the subcommands."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path

from . import __version__, core, loop
from . import config as _config

EPILOG = """hooks: `watch --on-ink CMD` runs CMD through the shell with the event JSON on stdin and INKBACK_* variables
set (INKBACK_EVENT, INKBACK_NOTE, INKBACK_ROUND, INKBACK_PROMPT, INKBACK_ANCHORED, INKBACK_PNGS, INKBACK_OWNER);
`--webhook URL` POSTs the same JSON. Both repeat, and $INKBACK_ON_INK / $INKBACK_WEBHOOK add one each."""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="inkback", description="Apple Pencil review loop for Obsidian notes and the "
                                 "Pencil Layer plugin.", epilog=EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vault", help="vault root (default: config `vault`, else $INKBACK_VAULT, else the current directory)")
    ap.add_argument("--config", help="inkback.toml to use (default $INKBACK_CONFIG, else the nearest inkback.toml)")
    ap.add_argument("--editor", help="editor adapter: pencil-layer (default), markdown-sidecar, or an installed one")
    ap.add_argument("--version", action="version", version=f"inkback {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("queue", help="stamp review frontmatter on a note and list it on Review/Review-Queue.md")
    q.add_argument("note")
    q.add_argument("--title")
    q.add_argument("--owner", help="free-form owner label passed to your hook (an agent, a session id, a person)")
    r = sub.add_parser("resolve", help="print the note's Pencil Layer sidecar path (exit 3 when there is no ink yet)")
    r.add_argument("note")
    r.add_argument("--json", action="store_true")
    rd = sub.add_parser("render", help="render note text + ink to line-numbered PNG pages and an anchored JSON index")
    rd.add_argument("note")
    rd.add_argument("--out")
    rd.add_argument("--format", choices=list(_config.RENDER_FORMATS),
                    help="png, svg, both, or auto: PNG when Chromium is found, else SVG (default: config, else auto)")
    rd.add_argument("--layout", choices=list(_config.RENDER_LAYOUTS),
                    help="chromium, estimate (text model, no browser) or auto (default: config, else auto)")
    rd.add_argument("--crops", action="store_true", default=None, help="also write one close-up per ink cluster")
    rd.add_argument("--json", action="store_true")
    pd = sub.add_parser("pending", help="list notes with new or changed ink (read-only)")
    pd.add_argument("--mark-seen", nargs="+", metavar="NOTE")
    pd.add_argument("--all", action="store_true", help="also list sidecars already seen")
    pd.add_argument("--json", action="store_true")
    w = sub.add_parser("watch", help="turn settled ink into a numbered round and hand it to your hooks")
    w.add_argument("--on-ink", action="append", metavar="CMD", help="shell command run per event, JSON on stdin")
    w.add_argument("--webhook", action="append", metavar="URL", help="URL that gets each event as a JSON POST")
    w.add_argument("--once", action="store_true", help="one pass, for cron or a systemd/launchd timer")
    w.add_argument("--interval", type=float, help="seconds between passes (default: config, else 15)")
    w.add_argument("--debounce-s", type=float, help="ink must be quiet this long before a round starts (default 15)")
    w.add_argument("--dry-run", action="store_true", help="report what would route; render, send and write nothing")
    w.add_argument("--json", action="store_true")
    rp = sub.add_parser("reply", help="insert an agent callout under an inked line, every ink anchor kept")
    rp.add_argument("note")
    rp.add_argument("--after-line", type=int, help="1-based line the reply is about (as in the PNG gutter)")
    rp.add_argument("--kind", default="answer", choices=list(loop.KINDS))
    rp.add_argument("--body", default="")
    rp.add_argument("--body-file", help="read the body from a file ('-' for stdin)")
    rp.add_argument("--stdin", action="store_true", help="read the body from stdin")
    rp.add_argument("--batch-json", metavar="FILE",
                    help="several replies in one atomic edit: a JSON list of {after_line, body, kind} ('-' for stdin)")
    rp.add_argument("--dry-run", action="store_true", help="print the diff and the anchor check, write nothing")
    rp.add_argument("--round", type=int, dest="rnd")
    rp.add_argument("--author")
    rp.add_argument("--summary", help="one line for the footer's round entry")
    rp.add_argument("--no-footer", action="store_true")
    rp.add_argument("--wait-s", type=float, help="wait this long for fresh ink to settle (default: config, else 60)")
    rp.add_argument("--json", action="store_true")
    apv = sub.add_parser("approve", help="mark the note approved; --archive-ink moves its ink out of the vault")
    apv.add_argument("note")
    apv.add_argument("--archive-ink", action="store_true")
    apv.add_argument("--note", dest="msg")
    apv.add_argument("--by", default="agent")
    apv.add_argument("--json", action="store_true")
    sub.add_parser("status", help="tracked notes, rounds and undelivered events").add_argument("--json", action="store_true")
    ins = sub.add_parser("inspect", help="one note's review state: ink health, anchors, rounds, outbox, hooks, problems "
                                         "(exit 1 when it lists a problem)")
    ins.add_argument("note")
    ins.add_argument("--json", action="store_true")
    rpl = sub.add_parser("replay", help="send a stored round's event.json to hooks again, to test an integration "
                                        "(exit 1 when a hook fails)")
    rpl.add_argument("note")
    rpl.add_argument("--round", type=int, dest="rnd", help="round number (default: the latest)")
    rpl.add_argument("--on-ink", action="append", metavar="CMD", help="send to this shell command instead of the "
                                                                      "configured hooks (repeatable)")
    rpl.add_argument("--webhook", action="append", metavar="URL", help="send to this URL instead (repeatable)")
    rpl.add_argument("--dry-run", action="store_true", help="list the targets, send nothing")
    rpl.add_argument("--json", action="store_true")
    sub.add_parser("mcp", help="run the MCP server on stdin/stdout (for Claude Code, Codex, Cursor, OpenCode, ...)")
    sv = sub.add_parser("service", help="print a systemd user unit or a macOS LaunchAgent that runs `inkback watch`")
    sv.add_argument("--kind", choices=["systemd", "launchd"], default="launchd" if sys.platform == "darwin" else "systemd")
    sv.add_argument("--on-ink", action="append", metavar="CMD")
    sv.add_argument("--webhook", action="append", metavar="URL")
    sv.add_argument("--output", "-o", help="write here instead of stdout")
    it = sub.add_parser("init", help="write a commented inkback.toml and register `inkback mcp` with a harness")
    it.add_argument("--dir", help="where inkback.toml and project harness files go (default: the current folder)")
    it.add_argument("--harness", action="append", metavar="NAME",
                    help="register the MCP server: claude-code, cursor, vscode, gemini, opencode (written into "
                         "--dir), codex, windsurf, zed (printed: user-level files are never written)")
    it.add_argument("--on-ink", action="append", metavar="CMD", help="add a shell hook")
    it.add_argument("--webhook", action="append", metavar="URL", help="add a webhook hook")
    it.add_argument("--format", choices=list(_config.RENDER_FORMATS), default="auto")
    it.add_argument("--force", action="store_true", help="overwrite an existing inkback.toml")
    it.add_argument("--json", action="store_true")
    dr = sub.add_parser("doctor", help="check install, config, vault, editor, renderer and hooks (exit 1 on a failure)")
    dr.add_argument("--no-render", action="store_true", help="skip the smoke render")
    dr.add_argument("--json", action="store_true")
    cf = sub.add_parser("config", help="print the effective settings and the files they came from")
    cf.add_argument("--json", action="store_true")
    return ap


def load_context(a: argparse.Namespace) -> loop.Context:
    """Config layers (user file, project file, env), then the --vault / --editor flags on top."""
    vault = Path(a.vault).expanduser().resolve() if a.vault else None
    cfg = _config.load(vault=vault, start=Path.cwd(), path=Path(a.config).expanduser() if a.config else None)
    if cfg.vault is None:
        cfg = dataclasses.replace(cfg, vault=core.vault_root())
    if a.editor:
        cfg = dataclasses.replace(cfg, **_config.with_editor(cfg, a.editor))
    return loop.Context(cfg.vault, cfg)


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        ctx = load_context(a)
        for w in ctx.config.warnings:
            print(f"inkback: warning: {w}", file=sys.stderr)
        return _run(a, ctx)
    except (core.ReviewError, LookupError) as e:
        print(f"inkback: {e}", file=sys.stderr)
        return 2


def _out(a: argparse.Namespace, res: object) -> bool:
    if getattr(a, "json", False):
        print(json.dumps(res, indent=2, default=str))
        return True
    return False


def config_summary(ctx: loop.Context) -> dict:
    d = dataclasses.asdict(ctx.config)
    d["vault"] = str(ctx.vault)
    d["editor_adapter"] = repr(ctx.editor)
    return json.loads(json.dumps(d, default=str))


def _run(a: argparse.Namespace, ctx: loop.Context) -> int:
    vault = ctx.vault
    ed = ctx.editor
    if a.cmd == "config":
        res = config_summary(ctx)
        if not _out(a, res):
            print(f"vault: {res['vault']}\neditor: {res['editor']}\nsources: {', '.join(res['sources']) or '(defaults only)'}")
            for k in ("debounce_s", "interval_s", "wait_s", "callout", "render_format", "approve_text"):
                print(f"{k}: {res[k]}")
            print(f"hooks: {len(res['hooks'])}, routes: {len(res['routes'])}")
            for w in res["warnings"]:
                print(f"warning: {w}")
        return 0
    if a.cmd == "init":
        return _init(a, ctx)
    if a.cmd == "doctor":
        from . import doctor

        checks = doctor.run(ctx, render=not a.no_render)
        if not _out(a, {"ok": not doctor.failed(checks), "checks": [c.as_dict() for c in checks]}):
            for c in checks:
                print(f"{c.status:4}  {c.name:9} {c.detail}")
            n = {s: sum(1 for c in checks if c.status == s) for s in ("ok", "warn", "fail")}
            print(f"{n['ok']} ok, {n['warn']} warn, {n['fail']} fail")
        return 1 if doctor.failed(checks) else 0
    if a.cmd == "mcp":
        from . import mcp

        return mcp.serve(ctx)
    if a.cmd == "service":
        from . import service

        text = service.render(a.kind, ctx, a.on_ink, a.webhook)
        if a.output:
            Path(a.output).expanduser().write_text(text, encoding="utf-8")
            print(f"wrote {a.output}; {service.next_steps(a.kind, a.output)}", file=sys.stderr)
        else:
            print(text, end="")
        return 0
    if a.cmd == "inspect":
        from . import rounds

        res = rounds.inspect(a.note, ctx)
        if not _out(a, res):
            _print_inspect(res)
        return 1 if res["problems"] else 0
    if a.cmd == "replay":
        from . import rounds

        override = (a.on_ink or []) + (a.webhook or [])
        res = rounds.replay(a.note, a.rnd, ctx, targets=override or None, dry_run=a.dry_run)
        if not _out(a, res):
            print(f"{res['note']} r{res['round']}: {res['event_file']}")
            if not res["targets"]:
                print("no targets: configure [[hooks]] or pass --on-ink / --webhook")
            for t in res["targets"]:
                state = "would send" if a.dry_run else ("sent" if t in res["delivered"] else "FAILED")
                print(f"  {state:10} {t}")
        return 1 if res["failed"] else 0
    if a.cmd == "queue":
        res = core.queue(a.note, a.title, vault, owner=a.owner, fmap=ctx.config.frontmatter,
                         note_exts=tuple(sorted({".md", loop.note_ext(ctx.editor)})), editor=ctx.editor)
        print(f"{'queued' if res['added'] else 'already queued'}: {res['note']}"
              f"{' (copied in)' if res['copied'] else ''} -> {res['queue']}")
    elif a.cmd == "resolve":
        res = core.resolve(a.note, vault, ed)
        if not _out(a, res):
            print(res["sidecar_path"])
            if not res["exists"]:
                print("(no ink yet)", file=sys.stderr)
        return 0 if res["exists"] else 3
    elif a.cmd == "render":
        cfg = ctx.config
        res = core.render(a.note, Path(a.out).expanduser() if a.out else None, vault, editor=ed,
                          fmt=a.format or cfg.render_format, layout=a.layout or cfg.render_layout,
                          crops=cfg.render_crops if a.crops is None else a.crops)
        if not _out(a, res):
            if not res["sidecar_exists"]:
                print("note: no ink sidecar yet, rendered text only", file=sys.stderr)
            if res["malformed"]:
                print("warning: sidecar is malformed, rendered what could be read", file=sys.stderr)
            for p in res["pngs"] + res["svgs"] + res["crops"]:
                print(p)
            print(res["anchored"])
    elif a.cmd == "pending":
        if a.mark_seen:
            for s in core.mark_seen(a.mark_seen, vault, ed):
                print(f"marked seen: {s}")
            return 0
        rows = core.scan(vault, ed)
        show = rows if a.all else [r for r in rows if r["status"] != "seen"]
        if _out(a, show):
            return 0
        if not show:
            print("no new or changed ink")
        for r in show:
            flags = ("" if r["note_exists"] else "  [note missing]") + ("  [malformed]" if r["malformed"] else "")
            print(f"{r['status']:8} {r['mtime']}  {r['strokes']:4} strokes  {r['note']}{flags}")
    elif a.cmd == "watch":
        return _watch(a, ctx)
    elif a.cmd == "reply":
        return _reply(a, ctx)
    elif a.cmd == "approve":
        res = loop.approve(a.note, a.archive_ink, a.msg, a.by, vault, ctx=ctx)
        if not _out(a, res):
            print(f"approved {res['note']} (r{res['round']})" + ("; queue entry ticked" if res["queue_ticked"] else "")
                  + (f"; ink archived to {res['archived']}" if res["archived"] else ""))
            print(loop.describe_check(res["check"]))
    elif a.cmd == "status":
        res = loop.status(vault)
        if not _out(a, res):
            print(f"watcher {'OFF' if res['off'] else 'on'}; last pass {res['last_pass'] or 'never'}; "
                  f"{res['sidecars']} sidecars tracked; {res['outbox']} undelivered events")
            for rel, n in sorted(res["notes"].items()):
                print(f"  {n.get('status', '?'):9} r{n.get('round') or 0}  {rel}")
            for qn in res["queued"]:
                if qn not in res["notes"]:
                    print(f"  {'queued':9} r0  {qn}")
    return 0


def _init(a: argparse.Namespace, ctx: loop.Context) -> int:
    from . import scaffold

    root = Path(a.dir or ".").expanduser().resolve()
    res = scaffold.init(root, ctx.vault, ctx.config.editor, a.harness, a.on_ink, a.webhook, a.format, a.force)
    if _out(a, res):
        return 0
    if res["config_written"]:
        print(f"wrote {res['config']}")
    else:
        print(f"kept {res['config']} (exists; --force overwrites)")
    for h in res["harnesses"]:
        if h["written"]:
            print(f"{'updated' if h['replaced'] else 'registered'} inkback mcp in {h['path']} ({h['harness']})")
        else:
            print(f"\n{h['harness']}: add this to {h['path']}:\n{h['snippet']}")
    print("next: `inkback doctor`, then `inkback watch` (or let your harness call `inkback mcp`)")
    return 0


def _read_arg(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8")


def _reply(a: argparse.Namespace, ctx: loop.Context) -> int:
    if a.batch_json:
        try:
            items = json.loads(_read_arg(a.batch_json))
        except ValueError as e:
            raise core.ReviewError(f"--batch-json: not valid JSON ({e})") from e
        if isinstance(items, dict):
            items = items.get("replies")
        if not isinstance(items, list):
            raise core.ReviewError("--batch-json: expected a list of {after_line, body, kind}")
        default_kind = a.kind
        items = [{**{"kind": default_kind}, **it} if isinstance(it, dict) else it for it in items]
    else:
        body = a.body
        if a.stdin or a.body_file == "-":
            body = sys.stdin.read()
        elif a.body_file:
            body = _read_arg(a.body_file)
        if a.after_line is not None and not body.strip():
            raise core.ReviewError("--body is empty")
        items = [{"after_line": a.after_line, "body": body, "kind": a.kind}] if a.after_line is not None else []
    res = loop.reply_many(a.note, items, a.rnd, a.author, a.summary, ctx.vault, wait_s=a.wait_s,
                          footer=not a.no_footer, ctx=ctx, dry_run=a.dry_run)
    if len(items) == 1:
        res["inserted_at"] = res["replies"][0]["inserted_at"]
    if not _out(a, res):
        if a.dry_run:
            print(res["diff"], end="")
            print(f"dry run: {len(items)} repl{'y' if len(items) == 1 else 'ies'}, nothing written")
        else:
            for r in res["replies"]:
                at = r["inserted_at"]
                print(f"replied on {res['note']} (r{res['round']}) about line {r['after_line']}"
                      + (f", callout at line {at}" if at else ", callout already there"))
            if not items:
                print(f"footer updated on {res['note']} (r{res['round']})")
        print(loop.describe_check(res["check"]))
    return 4 if res["check"]["displaced"] else 0


def _print_inspect(r: dict) -> None:
    ink, an, n = r["ink"], r["anchors"], r["state"] or {}
    print(f"{r['note']}  ({r['editor']}{'' if r['note_exists'] else ', note missing'})")
    print(f"  status   {r['frontmatter'].get('review_status', '-')} r{r['frontmatter'].get('review_round', '0')}"
          f"; owner {r['owner'] or '-'}" + (f" (route {r['route']})" if r["route"] else ""))
    print(f"  ink      {ink['state']}, {ink['strokes']} strokes" + (f", {ink['age_s']:g}s old" if "age_s" in ink else "")
          + f"  {ink['path']}")
    if an:
        print(f"  anchors  {an['exact']} exact, {an['moved']} moved, {an['clamped']} clamped of {an['total']}")
    if n:
        print(f"  state    {n.get('status', '-')} r{n.get('round', 0)}, routed {n.get('routed_at', '-')}, "
              f"delivered {n.get('delivered', '-')}")
    for row in r["rounds"]:
        print(f"  r{row['round']:<7} {row.get('images', 0)} image(s), {row.get('new_strokes', '?')} new strokes"
              + (f", render error: {row['render_error']}" if row.get("render_error") else "") + f"  {row['dir']}")
    print(f"  hooks    {', '.join(r['hooks']) or '-'}")
    for o in r["outbox"]:
        print(f"  outbox   {o['id']} -> {o['target']} ({o['attempts']} attempts)")
    for p in r["problems"]:
        print(f"  problem  {p}")
    for p in r["notes"]:
        print(f"  note     {p}")


def _watch(a: argparse.Namespace, ctx: loop.Context) -> int:
    cfg = ctx.config
    targets = loop.hook_targets(a.on_ink, a.webhook, cfg)
    interval = cfg.interval_s if a.interval is None else a.interval
    sender = loop.build_sender(cfg)
    if not a.json and not a.once:
        print(f"inkback watch: {ctx.vault} ({ctx.editor.name}) every {interval:g}s, {len(targets)} hook(s)"
              + ("" if targets else "; events are written to each round's event.json"))
    while True:
        res = loop.watch_once(ctx.vault, debounce_s=a.debounce_s, dry_run=a.dry_run, targets=targets, sender=sender,
                              ctx=ctx)
        busy = res["routed"] or res["approved"] or res["errors"] or res["retried"]
        if _out(a, res):
            pass
        elif res["off"]:
            print(f"inkback watch: OFF switch present ({loop.off_file()}), nothing done")
        else:
            for r in res["routed"]:
                print(f"round r{r.get('round', '?')}: {r.get('note')}"
                      + (" (dry run)" if r.get("dry_run") else f" -> {r.get('event_file')}")
                      + ("" if r.get("delivered", True) else " (hook failed, will retry)"))
            for r in res["approved"]:
                print(f"approved by checkbox: {r.get('note')}")
            for e in res["errors"]:
                print(f"error: {e}", file=sys.stderr)
            if a.once and not busy:
                print(f"inkback watch: nothing to route ({len(res['waiting'])} waiting to settle)")
        if a.once:
            return 1 if res["errors"] else 0
        sys.stdout.flush()
        time.sleep(max(loop.MIN_INTERVAL_S, interval))

"""`inkback mcp`: a Model Context Protocol server over stdio, with no dependencies.

JSON-RPC 2.0, one message per line on stdin and stdout (the MCP stdio transport). Any MCP client can launch it:
Claude Code, Codex, Cursor, OpenCode, Windsurf, Zed and others. Requests are handled in order, one at a time; the
engine's own file locks keep it safe next to a running `inkback watch`. Nothing but protocol messages is written to
stdout. docs/MCP.md lists the tools and resources and has a config snippet for each client.
"""

from __future__ import annotations

import base64
import contextlib
import json
import sys
import traceback
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from . import __version__, core, loop, rounds

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_IMAGE_BYTES = 8 * 1024 * 1024

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
RESOURCE_NOT_FOUND = -32002

INSTRUCTIONS = (
    "inkback turns Apple Pencil ink on Markdown notes into review rounds. Call inkback_pending or inkback_status to "
    "see what has ink, inkback_read_round to get a round's page images and the strokes by line, then inkback_reply "
    "once per inked line you answer (use the line numbers from the page gutter) and inkback_approve when done."
)


def _note_prop(desc: str = "the note: vault-relative, absolute, or relative to the server's working directory") -> dict:
    return {"type": "string", "description": desc}


REPLY_ITEM = {
    "type": "object",
    "properties": {
        "after_line": {"type": "integer", "minimum": 1, "description": "1-based line from the page gutter"},
        "body": {"type": "string", "description": "the reply text (Markdown)"},
        "kind": {"type": "string", "enum": list(loop.KINDS), "default": "answer"},
    },
    "required": ["after_line", "body"],
}

TOOLS: list[dict[str, Any]] = [
    {"name": "inkback_status", "title": "Review status",
     "description": "Tracked notes with their status and round, queued notes, undelivered events, and whether the "
                    "watcher is paused.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "inkback_pending", "title": "Notes with new ink",
     "description": "Notes whose ink is new or changed since it was last marked seen (read-only).",
     "inputSchema": {"type": "object", "properties": {"all": {"type": "boolean", "description": "include seen ink"}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "inkback_queue", "title": "Queue a note for review",
     "description": "Stamp review frontmatter on a note and list it on Review/Review-Queue.md.",
     "inputSchema": {"type": "object", "properties": {
         "note": _note_prop(), "owner": {"type": "string", "description": "free-form owner label passed to hooks"},
         "title": {"type": "string"}}, "required": ["note"]}},
    {"name": "inkback_render", "title": "Render a note with its ink",
     "description": "Render the note with its strokes to page images (line numbers in the gutter) and an anchored "
                    "JSON index of every cluster of ink with the words under it. Returns the images inline.",
     "inputSchema": {"type": "object", "properties": {
         "note": _note_prop(),
         "format": {"type": "string", "enum": ["auto", "png", "svg", "both"],
                    "description": "auto: PNG when Chromium is found, else SVG (default: the config's render.format)"},
         "layout": {"type": "string", "enum": ["auto", "chromium", "estimate"],
                    "description": "estimate lays text out without a browser (default: the config's render.layout)"},
         "crops": {"type": "boolean", "description": "also write one close-up image per ink cluster"},
         "images": {"type": "boolean", "default": True, "description": "return page images inline"}},
         "required": ["note"]}, "annotations": {"readOnlyHint": True}},
    {"name": "inkback_read_round", "title": "Read a review round",
     "description": "Everything about one round: the event (prompt, lines, highlighted words), the anchored index of "
                    "strokes by line, and the page images inline. Defaults to the note's latest round.",
     "inputSchema": {"type": "object", "properties": {
         "note": _note_prop(), "round": {"type": "integer", "minimum": 1},
         "images": {"type": "boolean", "default": True}}, "required": ["note"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "inkback_reply", "title": "Reply under an inked line",
     "description": "Insert one callout under each line you answer, keeping every stroke on its words. Give "
                    "after_line + body for one reply, or replies=[...] for several in one atomic edit. Line numbers "
                    "are the page gutter's; they are mapped past earlier replies in the same round.",
     "inputSchema": {"type": "object", "properties": {
         "note": _note_prop(), "after_line": REPLY_ITEM["properties"]["after_line"],
         "body": REPLY_ITEM["properties"]["body"], "kind": REPLY_ITEM["properties"]["kind"],
         "replies": {"type": "array", "items": REPLY_ITEM},
         "round": {"type": "integer", "minimum": 1}, "author": {"type": "string"},
         "summary": {"type": "string", "description": "one line for the footer's round entry"},
         "dry_run": {"type": "boolean", "default": False, "description": "return the diff, write nothing"}},
         "required": ["note"]}},
    {"name": "inkback_approve", "title": "Approve a note",
     "description": "Tick the note's Approve box, set review_status: approved, tick its queue entry, and optionally "
                    "move its ink out of the vault.",
     "inputSchema": {"type": "object", "properties": {
         "note": _note_prop(), "archive_ink": {"type": "boolean", "default": False},
         "message": {"type": "string"}, "by": {"type": "string", "default": "agent"}}, "required": ["note"]},
     "annotations": {"destructiveHint": False}},
    {"name": "inkback_inspect", "title": "Inspect a note",
     "description": "One note's whole review state, read-only: frontmatter, owner and route, ink file health and "
                    "stroke count, anchor check (exact, moved, clamped), rounds on disk, undelivered events, the hooks "
                    "its rounds go to, and a list of problems.",
     "inputSchema": {"type": "object", "properties": {"note": _note_prop()}, "required": ["note"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "inkback_replay", "title": "Replay a round to hooks",
     "description": "Send a stored round's event.json to the configured hooks again, with replay: true, to test an "
                    "integration without new ink. State and the outbox are not changed.",
     "inputSchema": {"type": "object", "properties": {
         "note": _note_prop(), "round": {"type": "integer", "minimum": 1},
         "dry_run": {"type": "boolean", "default": False, "description": "list the targets, send nothing"}},
         "required": ["note"]}},
    {"name": "inkback_watch_once", "title": "Run one watcher pass",
     "description": "Turn settled ink into rounds now (what `inkback watch --once` does) and report what routed.",
     "inputSchema": {"type": "object", "properties": {"dry_run": {"type": "boolean", "default": False}}}},
]


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _text(obj: Any) -> dict:
    return {"type": "text", "text": obj if isinstance(obj, str) else json.dumps(obj, indent=2, default=str, ensure_ascii=False)}


def _image_blocks(paths: list[str]) -> list[dict]:
    out = []
    for p in paths:
        path = Path(p)
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if len(data) > MAX_IMAGE_BYTES:
            out.append(_text(f"{p}: {len(data)} bytes, too large to inline; read it from disk"))
        elif path.suffix == ".png":
            out.append({"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"})
        elif path.suffix == ".svg":
            out.append({"type": "resource", "resource": {"uri": path.as_uri(), "mimeType": "image/svg+xml",
                                                         "text": data.decode("utf-8", errors="replace")}})
    return out


def round_info(ctx: loop.Context, note: str, rnd: int | None = None) -> dict:
    """The event and anchored index of a note's round (latest when rnd is None)."""
    try:
        return rounds.load_round(ctx, note, rnd)
    except LookupError as e:
        raise RpcError(RESOURCE_NOT_FOUND, str(e)) from None


class Server:
    def __init__(self, ctx: loop.Context, out: IO[str] | None = None) -> None:
        self.ctx = ctx
        self.out = out or sys.stdout
        self.protocol = PROTOCOL_VERSIONS[0]
        self.initialized = False
        self.tools: dict[str, Callable[[dict], dict]] = {
            "inkback_status": self.t_status, "inkback_pending": self.t_pending, "inkback_queue": self.t_queue,
            "inkback_render": self.t_render, "inkback_read_round": self.t_read_round, "inkback_reply": self.t_reply,
            "inkback_approve": self.t_approve, "inkback_watch_once": self.t_watch_once,
            "inkback_inspect": self.t_inspect, "inkback_replay": self.t_replay,
        }

    # -- transport --------------------------------------------------------------------------------
    def send(self, msg: dict | list) -> None:
        self.out.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":"), default=str) + "\n")
        self.out.flush()

    def serve(self, inp: IO[str] | None = None) -> int:
        inp = inp or sys.stdin
        for line in inp:
            if not line.strip():
                continue
            reply = self.handle_line(line)
            if reply is not None:
                self.send(reply)
        return 0

    def handle_line(self, line: str) -> dict | list | None:
        try:
            msg = json.loads(line)
        except ValueError:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": PARSE_ERROR, "message": "parse error"}}
        if isinstance(msg, list):  # a batch (2025-03-26 allows them)
            replies = [r for r in (self.handle(m) for m in msg) if r is not None]
            return replies or None
        return self.handle(msg)

    def handle(self, msg: Any) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                return None  # a response to something we never asked: ignore
            return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                    "error": {"code": INVALID_REQUEST, "message": "invalid request"}}
        is_request = "id" in msg
        try:
            result = self.dispatch(msg["method"], msg.get("params") or {})
        except RpcError as e:
            if not is_request:
                return None
            err: dict[str, Any] = {"code": e.code, "message": e.message}
            if e.data is not None:
                err["data"] = e.data
            return {"jsonrpc": "2.0", "id": msg["id"], "error": err}
        except Exception as e:  # never let one bad call kill the server
            if not is_request:
                return None
            print(traceback.format_exc(), file=sys.stderr)
            return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": INTERNAL_ERROR, "message": f"{type(e).__name__}: {e}"}}
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result} if is_request else None

    # -- protocol ---------------------------------------------------------------------------------
    def dispatch(self, method: str, params: dict) -> Any:
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            asked = params.get("protocolVersion")
            self.protocol = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {"protocolVersion": self.protocol,
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                    "serverInfo": {"name": "inkback", "title": "inkback", "version": __version__},
                    "instructions": INSTRUCTIONS}
        if method in ("notifications/initialized", "initialized"):
            self.initialized = True
            return None
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return self.call_tool(params)
        if method == "resources/list":
            return {"resources": self.list_resources()}
        if method == "resources/templates/list":
            return {"resourceTemplates": [{"uriTemplate": "inkback://round/{note}/{round}", "name": "round",
                                           "title": "A review round", "mimeType": "application/json",
                                           "description": "event + anchored index for one round; note is URL-encoded"}]}
        if method == "resources/read":
            return self.read_resource(str(params.get("uri", "")))
        if method == "logging/setLevel":
            return {}
        raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    def call_tool(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = self.tools.get(str(name))
        if fn is None:
            raise RpcError(INVALID_PARAMS, f"unknown tool: {name}")
        if not isinstance(args, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        schema = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
        missing = [k for k in schema.get("required", []) if k not in args]
        if missing:
            raise RpcError(INVALID_PARAMS, f"{name}: missing {', '.join(missing)}")
        try:
            with contextlib.redirect_stdout(sys.stderr):
                return fn(args)
        except (core.ReviewError, LookupError, OSError, ValueError, RpcError) as e:
            msg = e.message if isinstance(e, RpcError) else str(e)
            return {"content": [_text(f"inkback: {msg}")], "isError": True}

    @staticmethod
    def result(data: Any, extra: list[dict] | None = None) -> dict:
        res: dict[str, Any] = {"content": [_text(data), *(extra or [])]}
        if isinstance(data, dict):
            res["structuredContent"] = json.loads(json.dumps(data, default=str))
        return res

    # -- tools ------------------------------------------------------------------------------------
    def t_status(self, a: dict) -> dict:
        return self.result(loop.status(self.ctx.vault))

    def t_pending(self, a: dict) -> dict:
        rows = core.scan(self.ctx.vault, self.ctx.editor)
        if not a.get("all"):
            rows = [r for r in rows if r["status"] != "seen"]
        return self.result({"pending": rows})

    def t_queue(self, a: dict) -> dict:
        return self.result(core.queue(a["note"], a.get("title"), self.ctx.vault, owner=a.get("owner"),
                                      note_exts=tuple(sorted({".md", loop.note_ext(self.ctx.editor)})),
                                      editor=self.ctx.editor,
                                      fmap=self.ctx.config.frontmatter))

    def t_render(self, a: dict) -> dict:
        cfg = self.ctx.config
        res = core.render(a["note"], None, self.ctx.vault, editor=self.ctx.editor,
                          fmt=a.get("format") or cfg.render_format, layout=a.get("layout") or cfg.render_layout,
                          crops=cfg.render_crops if a.get("crops") is None else bool(a["crops"]))
        imgs = _image_blocks(res.get("pngs") or res.get("svgs") or []) if a.get("images", True) else []
        return self.result(res, imgs)

    def t_read_round(self, a: dict) -> dict:
        info = round_info(self.ctx, a["note"], a.get("round"))
        ev = info["event"]
        imgs = _image_blocks(ev.get("pngs") or ev.get("svgs") or []) if a.get("images", True) else []
        return self.result(info, imgs)

    def t_reply(self, a: dict) -> dict:
        replies = a.get("replies")
        if replies is None:
            if "after_line" not in a and not a.get("summary"):
                raise RpcError(INVALID_PARAMS, "give after_line + body, replies=[...], or summary")
            replies = [{"after_line": a["after_line"], "body": a.get("body", ""), "kind": a.get("kind", "answer")}] \
                if "after_line" in a else []
        res = loop.reply_many(a["note"], replies, rnd=a.get("round"), author=a.get("author"), summary=a.get("summary"),
                              ctx=self.ctx, dry_run=bool(a.get("dry_run")))
        out = self.result(res)
        moved = (res.get("check") or {}).get("displaced") or 0
        if moved:  # the CLI exits 4 here; the reply is written, and the caller has to look
            out["content"].insert(0, _text(f"inkback: reply written, but {moved} stroke reference(s) displaced; "
                                           "run inkback_inspect on the note"))
            out["isError"] = True
        return out

    def t_approve(self, a: dict) -> dict:
        return self.result(loop.approve(a["note"], bool(a.get("archive_ink")), a.get("message"), a.get("by") or "agent",
                                        ctx=self.ctx))

    def t_inspect(self, a: dict) -> dict:
        return self.result(rounds.inspect(a["note"], self.ctx))

    def t_replay(self, a: dict) -> dict:
        return self.result(rounds.replay(a["note"], a.get("round"), self.ctx, dry_run=bool(a.get("dry_run"))))

    def t_watch_once(self, a: dict) -> dict:
        cfg = self.ctx.config
        res = loop.watch_once(dry_run=bool(a.get("dry_run")), targets=loop.hook_targets(config=cfg),
                              sender=loop.build_sender(cfg), ctx=self.ctx)
        return self.result(res)

    # -- resources --------------------------------------------------------------------------------
    def list_resources(self) -> list[dict]:
        out = [{"uri": "inkback://queue", "name": "queue", "title": "Review queue and status",
                "mimeType": "application/json"}]
        for rel, n in sorted(loop.load_state()["notes"].items()):
            if n.get("round"):
                out.append({"uri": f"inkback://round/{urllib.parse.quote(rel, safe='')}/{n['round']}",
                            "name": f"{rel} r{n['round']}", "mimeType": "application/json"})
        return out

    def read_resource(self, uri: str) -> dict:
        if uri == "inkback://queue":
            data: Any = loop.status(self.ctx.vault)
        elif uri.startswith("inkback://round/"):
            parts = uri[len("inkback://round/"):].rsplit("/", 1)
            if len(parts) != 2 or not parts[1].isdigit():
                raise RpcError(INVALID_PARAMS, f"bad round uri: {uri} (inkback://round/<url-encoded note>/<round>)")
            data = round_info(self.ctx, urllib.parse.unquote(parts[0]), int(parts[1]))
        else:
            raise RpcError(RESOURCE_NOT_FOUND, f"unknown resource: {uri}")
        return {"contents": [{"uri": uri, "mimeType": "application/json",
                              "text": json.dumps(data, indent=2, default=str, ensure_ascii=False)}]}


def serve(ctx: loop.Context, inp: IO[str] | None = None, out: IO[str] | None = None) -> int:
    return Server(ctx, out).serve(inp)

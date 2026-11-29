"""Rounds on disk, `inkback inspect` (one note's whole review state) and `inkback replay` (re-send a round).

A round lives in $INKBACK_STATE/rounds/<note key>/r<N>/: event.json, the page images, anchored.json and the note
snapshot the page line numbers refer to. `inspect` reads that, the note, its ink and state.json, and writes
nothing. `replay` sends a stored event.json to hooks again without new ink, for testing an integration; it never
touches state.json or the outbox.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from . import core as pr
from . import loop


def _rel(ctx: loop.Context, note: str | Path) -> str:
    """Vault-relative path; a note that is gone keeps the path as given, so its rounds and state stay reachable."""
    try:
        return pr.note_vault_path(note, ctx.vault)
    except pr.ReviewError:
        return Path(note).as_posix()


def rounds_root(rel: str) -> Path:
    return pr.state_dir() / "rounds" / loop.note_key(rel)


def list_rounds(rel: str) -> list[int]:
    """Round numbers with a directory on disk, ascending."""
    base = rounds_root(rel)
    return sorted(int(p.name[1:]) for p in base.glob("r*") if p.is_dir() and p.name[1:].isdigit())


def load_round(ctx: loop.Context, note: str | Path, rnd: int | None = None) -> dict:
    """{note, round, round_dir, event, anchored} for one round, the latest when rnd is None.
    Raises LookupError when the note has no such round."""
    rel = _rel(ctx, note)
    if rnd is None:
        have = list_rounds(rel)
        if not have:
            raise LookupError(f"no rounds yet for {rel}")
        rnd = have[-1]
    rd = rounds_root(rel) / f"r{rnd}"
    ev_path = rd / "event.json"
    if not ev_path.is_file():
        raise LookupError(f"no round r{rnd} for {rel}")
    event = json.loads(ev_path.read_text(encoding="utf-8"))
    anchored = None
    if event.get("anchored") and Path(event["anchored"]).is_file():
        anchored = json.loads(Path(event["anchored"]).read_text(encoding="utf-8"))
    return {"note": rel, "round": rnd, "round_dir": str(rd), "event": event, "anchored": anchored}


def _ink(ctx: loop.Context, rel: str, st: dict) -> tuple[dict, dict | None]:
    side = ctx.editor.resolve_sidecar(rel)
    info: dict[str, Any] = {"path": str(side), "exists": side.is_file(), "state": "none", "strokes": 0}
    if info["exists"]:
        s = side.stat()
        info["bytes"] = s.st_size
        info["age_s"] = round(max(0.0, time.time() - s.st_mtime), 1)
    text = ctx.editor.read_ink(rel)
    if text is None:
        return info, None
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        info["state"] = "malformed"
        return info, None
    info["strokes"] = len(loop.stroke_ids(text))
    fp = loop.ink_fingerprint(text)
    routed = {e.get("routed_fp") for e in st["sidecars"].values() if isinstance(e, dict)}
    known = rel in st["notes"]
    info["state"] = "routed" if fp in routed else ("changed" if known else "new")
    info["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return info, data


def inspect(note: str | Path, ctx: loop.Context | None = None) -> dict:
    """Everything inkback knows about one note, read-only. `problems` lists what needs attention (the CLI exits 1
    when it is non-empty); `notes` lists facts worth knowing that are not faults."""
    ctx = ctx or loop.Context()
    cfg = ctx.config
    rel = _rel(ctx, note)
    st = loop.load_state()
    problems: list[str] = []
    notes: list[str] = []
    note_path = ctx.vault / rel
    lines: list[str] = []
    text = ""
    if note_path.is_file():
        text = ctx.editor.read_document(rel)
        lines, _, _ = loop.split_note(text)
    else:
        problems.append(f"note not found: {note_path}")
    fm = loop.fm_get(lines)
    rt = cfg.route_for(rel)
    if not cfg.wants(rel):
        problems.append("excluded by [watch] include/exclude; the watcher skips it")
    ink, data = _ink(ctx, rel, st)
    if ink["state"] == "malformed":
        problems.append("ink file is not valid JSON")
    anchors = None
    if data is not None and lines:
        res = loop._resolve_all(pr.split_lines(text), data)
        anchors = {"total": len(res), **loop._counts(res)}
        if anchors["clamped"]:
            problems.append(f"{anchors['clamped']} stroke(s) clamped: their line text is gone from the note")
    n = dict(st["notes"].get(rel) or {})
    if "stroke_ids" in n:
        n["stroke_ids"] = len(n["stroke_ids"] or [])
    rounds = []
    for r in list_rounds(rel):
        rd = rounds_root(rel) / f"r{r}"
        row: dict[str, Any] = {"round": r, "dir": str(rd), "event": (rd / "event.json").is_file()}
        if row["event"]:
            try:
                ev = json.loads((rd / "event.json").read_text(encoding="utf-8"))
                row.update(images=len(ev.get("images") or []), strokes=ev.get("strokes"),
                           new_strokes=ev.get("new_strokes"), render_error=ev.get("render_error"))
            except ValueError:
                row["event"] = False
        rounds.append(row)
    if rounds and rounds[-1].get("render_error"):
        problems.append(f"r{rounds[-1]['round']} rendered with an error: {rounds[-1]['render_error']}")
    fm_round = fm.get("review_round", "")
    if n.get("round") and fm_round.isdigit() and int(fm_round) != int(n["round"]):
        problems.append(f"frontmatter review_round {fm_round} differs from state round {n['round']}")
    outbox = [{"id": i["id"], "target": i["target"], "attempts": i["attempts"]} for i in st["outbox"]
              if isinstance(i, dict) and (i.get("event") or {}).get("note") == rel]
    if outbox:
        problems.append(f"{len(outbox)} undelivered event(s) in the outbox")
    hooks = loop.targets_for(rel, "ink", loop.hook_targets(config=cfg), cfg)
    if not hooks:
        notes.append("no hook receives this note's rounds; they are written to event.json (read them with "
                     "`inkback mcp` or the round directory)")
    return {
        "note": rel, "note_path": str(note_path), "note_exists": note_path.is_file(), "editor": ctx.editor.name,
        "included": cfg.wants(rel),
        "frontmatter": {k: fm[k] for k in ("review_status", "review_round", "review_owner") if k in fm},
        "owner": fm.get("review_owner") or (rt.owner if rt else None) or None,
        "route": rt.glob if rt else None,
        "approve_box": loop.checkbox_state(lines, cfg.approve_text) if lines else None,
        "ink": ink, "anchors": anchors, "state": n or None, "rounds": rounds, "outbox": outbox, "hooks": hooks,
        "problems": problems, "notes": notes,
    }


def replay(note: str | Path, rnd: int | None = None, ctx: loop.Context | None = None, targets: list[str] | None = None,
           sender: loop.Sender | None = None, dry_run: bool = False) -> dict:
    """Send a stored round's event.json to hooks again (the latest round when rnd is None). The copy sent carries
    `"replay": true`; its `id` is unchanged, so a receiver that dedupes on id sees a repeat. Targets default to the
    configured hooks filtered by [[routes]], as a live round would get. State and outbox are never written."""
    ctx = ctx or loop.Context()
    info = load_round(ctx, note, rnd)
    event = dict(info["event"], replay=True)
    name = str(event.get("event") or "ink")
    tg = loop.targets_for(info["note"], name, loop.hook_targets(config=ctx.config), ctx.config) if targets is None \
        else list(targets)
    out: dict[str, Any] = {"note": info["note"], "round": info["round"], "id": event.get("id"),
                           "event_file": str(Path(info["round_dir"]) / "event.json"), "targets": tg,
                           "delivered": [], "failed": [], "dry_run": dry_run}
    if dry_run:
        return out
    send = sender or loop.build_sender(ctx.config)
    for t in tg:
        (out["delivered"] if send(t, event) else out["failed"]).append(t)
    loop.log_event({"event": "replay", "note": info["note"], "round": info["round"], "delivered": len(out["delivered"]),
                    "failed": len(out["failed"])})
    return out

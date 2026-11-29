"""The review loop on top of the Pencil Layer reader: watch, route, reply in place, approve.

  watch        deterministic watcher (no model calls): settled, changed ink on a note is rendered into a numbered
               round and handed to your hooks (`--on-ink CMD`, `--webhook URL`) as one JSON event
  reply        insert an agent callout under an inked line without touching that line, keep every ink anchor
  approve      mark the note approved (frontmatter, footer checkbox, queue entry), optionally archive its ink
  status       tracked notes, rounds and undelivered events

Anchors: Pencil Layer pins each stroke to `{line, hash}` (0-based line + FNV-1a of the trimmed text). Any edit made
here goes through `edit_note`, which maps old lines to new lines and rewrites the sidecar's anchor line numbers
(strokes and drawing spaces) so every stroke still resolves to the same text, then re-resolves the sidecar against
the new note and reports exact / moved / clamped / displaced counts. A blank-line anchor never searches in the
plugin (it clamps to its saved index), so without that rewrite ink drawn beside a blank line below an insertion
would drift.

Routing ignores anchor line numbers and contentWidth: the watcher compares an ink fingerprint of the strokes and
spaces without them, so this module's own anchor rewrites, and the plugin re-saving normalized anchors, never
start a new round.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import difflib
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

from . import config as _config
from . import core as pr
from .adapters import hooks as _hooks
from .adapters.base import EditorAdapter
from .adapters.registry import get_editor

DEFAULT_DEBOUNCE_S = 15.0
DEFAULT_WAIT_S = 60.0
MIN_INTERVAL_S = 0.1  # floor for the watch loop's sleep, so interval_s = 0 polls instead of spinning
MAX_ATTEMPTS = 40  # an undelivered event is retried each pass (~10 min at 15 s), then dropped and logged
FOOTER_HEADING = "## Review status"
APPROVE_TEXT = "Approve and go forward"
CHECKBOX_RE = re.compile(r"^(\s*[-*+]\s+)\[( |x|X)\](\s+Approve(?!\w).*)$")  # any "Approve ..." task in the footer


def checkbox_re(approve_text: str = APPROVE_TEXT) -> re.Pattern[str]:
    """Any "Approve ..." task, plus tasks starting with a configured approve text that does not say Approve."""
    first = re.escape(approve_text.split()[0]) if approve_text.strip() else "Approve"
    return re.compile(rf"^(\s*[-*+]\s+)\[( |x|X)\](\s+(?:Approve|{first})(?!\w).*)$")
STATUSES = ("waiting_for_ink", "routed", "answered", "approved")
KINDS = {
    "answer": ("note", "Agent reply"),
    "proposal": ("tip", "Proposed edit"),
    "note": ("info", "Agent note"),
    "question": ("question", "Agent question"),
}
HOME = Path.home()
SNAPSHOT = "note-snapshot.md"  # the note as rendered for a round; reply maps PNG line numbers through it


class Context:
    """What every engine call needs: the vault, the layered config and the editor adapter."""

    def __init__(self, vault: Path | None = None, config: _config.Config | None = None,
                 editor: EditorAdapter | None = None) -> None:
        cfg = config or _config.load(vault=vault, start=Path.cwd())  # same discovery as the CLI
        self.vault = Path(vault or cfg.vault or pr.vault_root())
        self.config = cfg
        self.editor = editor or get_editor(self.vault, cfg.editor, cfg.editor_options)


def context(vault: Path | None = None, config: _config.Config | None = None,
            editor: EditorAdapter | None = None) -> Context:
    return Context(vault, config, editor)


def now_local() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def stamp(now: _dt.datetime | None = None) -> str:
    return (now or now_local()).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------------------------


def state_file() -> Path:
    return pr.state_dir() / "state.json"


def off_file() -> Path:
    return pr.state_dir() / "OFF"


def load_state() -> dict:
    try:
        d = json.loads(state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    for k in ("sidecars", "notes"):
        if not isinstance(d.get(k), dict):
            d[k] = {}
    if not isinstance(d.get("outbox"), list):
        d["outbox"] = []
    return d


def save_state(d: dict) -> None:
    atomic_write(state_file(), json.dumps(d, indent=2, sort_keys=True) + "\n")


if sys.platform == "win32":
    import msvcrt

    def _lock(f: Any) -> None:
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)  # retries for about 10 s, then raises
                return
            except OSError:
                continue

    def _unlock(f: Any) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(f: Any) -> None:
        fcntl.flock(f, fcntl.LOCK_EX)

    def _unlock(f: Any) -> None:
        fcntl.flock(f, fcntl.LOCK_UN)


@contextlib.contextmanager
def state_lock(name: str = "lock") -> Generator[None]:
    """Exclusive lock on $INKBACK_STATE/<name>: flock on POSIX, msvcrt byte-range locking on Windows."""
    p = pr.state_dir() / name
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a+") as f:
        _lock(f)
        try:
            yield
        finally:
            _unlock(f)


def log_event(rec: dict) -> None:
    p = pr.state_dir() / "log.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_local().isoformat(timespec="seconds"), **rec}, ensure_ascii=False) + "\n")


def note_ext(editor: Any) -> str:
    """The note file extension an editor works on (`note_ext` on the adapter, else `.md`)."""
    ext = getattr(editor, "note_ext", ".md")
    return ext if isinstance(ext, str) and ext else ".md"


note_key = pr.note_key


def atomic_write(path: Path, text: str) -> None:
    """Temp file beside the target (dot-prefixed, so Obsidian Sync never picks it up), then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}-{threading.get_ident()}.inkback-tmp"  # unique per writer
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = None
    with tmp.open("w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------
# note text helpers
# ---------------------------------------------------------------------------------------------


def split_note(text: str) -> tuple[list[str], str, bool]:
    """Lines without the trailing empty line a final newline gives, the newline style, and whether it had one."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = pr.split_lines(text)
    trailing = len(lines) > 1 and lines[-1] == ""
    if trailing:
        lines = lines[:-1]
    if lines == [""]:
        lines = []
    return lines, nl, trailing


def join_note(lines: list[str], nl: str, trailing: bool) -> str:
    return nl.join(lines) + (nl if trailing or not lines else "")


def frontmatter_range(lines: list[str]) -> tuple[int, int] | None:
    if not lines or pr.js_trim(lines[0]) != "---":
        return None
    for j in range(1, len(lines)):
        if re.fullmatch(r"---|\.\.\.", pr.js_trim(lines[j])):
            return 0, j
    return None


FM_KEY = re.compile(r"^([A-Za-z_][\w-]*):(?:\s*(.*))?$")


def fm_get(lines: list[str]) -> dict[str, str]:
    r = frontmatter_range(lines)
    out: dict[str, str] = {}
    if not r:
        return out
    for t in lines[r[0] + 1: r[1]]:
        m = FM_KEY.match(t)
        if m:
            v = (m.group(2) or "").strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[m.group(1)] = v
    return out


def _fm_value(v: Any) -> str:
    s = str(v)
    if s == "" or re.search(r"[:#\[\]{},&*!|>'\"%@`]", s) or s != s.strip():
        return json.dumps(s, ensure_ascii=False)
    return s


def fm_set(lines: list[str], updates: dict[str, Any]) -> list[str]:
    """Replace each key's line in place (no line-count change); add missing keys before the closing `---`."""
    out = list(lines)
    r = frontmatter_range(out)
    if not r:
        block = ["---"] + [f"{k}: {_fm_value(v)}" for k, v in updates.items() if v is not None] + ["---"]
        return block + out
    start, end = r
    missing = []
    for k, v in updates.items():
        if v is None:
            continue
        for i in range(start + 1, end):
            m = FM_KEY.match(out[i])
            if m and m.group(1) == k:
                out[i] = f"{k}: {_fm_value(v)}"
                break
        else:
            missing.append(f"{k}: {_fm_value(v)}")
    return out[:end] + missing + out[end:]


def _items(data: Any, key: str) -> list:
    """data[key] when it is a list, else []: a corrupt ink file never raises while being read."""
    v = data.get(key) if isinstance(data, dict) else None
    return v if isinstance(v, list) else []


REVIEW_KEYS = ("review_status", "review_round", "review_owner")
_LITERAL = "inkback-literal-"  # hides a note's own review_* key while a mapping is active, restored on write


def _rekey(lines: list[str], fmap: _config.FrontmatterMap | None, to_canonical: bool) -> list[str]:
    if fmap is None or fmap.is_default:
        return lines
    r = frontmatter_range(lines)
    if not r:
        return lines
    names = {c: fmap.key(c) for c in REVIEW_KEYS}
    rename = {v: k for k, v in names.items()} if to_canonical else names
    out = list(lines)
    for i in range(r[0] + 1, r[1]):
        m = FM_KEY.match(out[i])
        if not m:
            continue
        if m.group(1) not in rename:
            if to_canonical and m.group(1) in REVIEW_KEYS:
                out[i] = _LITERAL + out[i]
            elif not to_canonical and m.group(1).startswith(_LITERAL):
                out[i] = out[i][len(_LITERAL):]
            continue
        dst = rename[m.group(1)]
        if (dst if to_canonical else m.group(1)) == "review_status":
            v = (m.group(2) or "").strip()
            v = v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else v
            nv = fmap.canonical(v) if to_canonical else fmap.store(v)
            if nv != v:
                out[i] = f"{dst}: {_fm_value(nv)}"
                continue
        out[i] = dst + out[i][m.end(1):]
    return out


def to_canonical(lines: list[str], fmap: _config.FrontmatterMap | None) -> list[str]:
    """The note's lines with the configured review keys and status texts under inkback's canonical names
    (review_status, review_round, review_owner). Same line count; identity under the default mapping."""
    return _rekey(lines, fmap, True)


def from_canonical(lines: list[str], fmap: _config.FrontmatterMap | None) -> list[str]:
    """Inverse of to_canonical: canonical review keys and statuses back to the configured names."""
    return _rekey(lines, fmap, False)


def fm_review(lines: list[str], fmap: _config.FrontmatterMap | None = None) -> dict[str, str]:
    """Frontmatter with the review keys under their canonical names."""
    return fm_get(to_canonical(lines, fmap))


def footer_range(lines: list[str]) -> tuple[int, int] | None:
    """(heading index, end exclusive) of the `## Review status` section, the last one in the note."""
    idx = None
    for i, t in enumerate(lines):
        if t.strip() == FOOTER_HEADING:
            idx = i
    if idx is None:
        return None
    j = idx + 1
    while j < len(lines) and not pr.HEADING.match(lines[j]):
        j += 1
    return idx, j


def checkbox_state(lines: list[str], approve_text: str = APPROVE_TEXT) -> bool | None:
    """True when the footer's approve box is ticked, False when unticked, None when there is no box."""
    fr = footer_range(lines)
    if not fr:
        return None
    rx = checkbox_re(approve_text)
    for t in lines[fr[0] + 1: fr[1]]:
        m = rx.match(t)
        if m:
            return m.group(2) in "xX"
    return None


def ensure_footer(lines: list[str], entry: str | None, tick: bool = False, round_prefix: str | None = None,
                  approve_text: str = APPROVE_TEXT) -> list[str]:
    """Add `entry` (one list line) to the footer above the approve box, creating the section at the end if missing.
    When round_prefix is given and a line already starts with it, that line is kept and no entry is added."""
    out = list(lines)
    fr = footer_range(out)
    if not fr:
        while out and pr.js_trim(out[-1]) == "":
            out.pop()
        out += ["", FOOTER_HEADING]
        if entry:
            out.append(entry)
        out.append(f"- [{'x' if tick else ' '}] {approve_text}")
        return out
    h, end = fr
    rx = checkbox_re(approve_text)
    box = next((i for i in range(h + 1, end) if rx.match(out[i])), None)
    if box is None:
        last = end
        while last > h + 1 and pr.js_trim(out[last - 1]) == "":
            last -= 1
        out.insert(last, f"- [{'x' if tick else ' '}] {approve_text}")
        box = last
    elif tick:
        m = rx.match(out[box])
        assert m
        out[box] = f"{m.group(1)}[x]{m.group(3)}"
    if entry and not (round_prefix and any(out[i].startswith(round_prefix) for i in range(h + 1, box))):
        out.insert(box, entry)
    return out


# ---------------------------------------------------------------------------------------------
# anchor-preserving note edits
# ---------------------------------------------------------------------------------------------


def line_map(old: list[str], new: list[str]) -> list[int]:
    """New index for every old line: equal runs map 1:1, same-size replacements map positionally, deleted or
    resized lines map to the start of what replaced them."""
    m = [0] * len(old)
    sm = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        for k in range(i2 - i1):
            if tag == "equal" or (tag == "replace" and (i2 - i1) == (j2 - j1)):
                m[i1 + k] = j1 + k
            else:
                m[i1 + k] = min(j1, max(len(new) - 1, 0))
    return m


def _rel_fields(s: dict) -> list[tuple[dict, str]]:
    """Save-time line numbers the plugin reads relative to anchor.line: char.line and text.endLine
    (src/model.ts:60-85, 353-369). They move with the anchor."""
    out = []
    if isinstance(s.get("char"), dict) and pr._is_num(s["char"].get("line")):
        out.append((s["char"], "line"))
    if isinstance(s.get("text"), dict) and pr._is_num(s["text"].get("endLine")):
        out.append((s["text"], "endLine"))
    return out


def _word_lines(lines: list[str], data: dict) -> list[int]:
    """Effective line of every char/text reference: resolved anchor + (saved line - saved anchor line)."""
    out = []
    for s in _items(data, "strokes"):
        if not (isinstance(s, dict) and isinstance(s.get("anchor"), dict)):
            continue
        a = s["anchor"]
        r, _ = pr.resolve_anchor(lines, a.get("line"), str(a.get("hash")))
        al = a.get("line")
        base = int(al) if pr._is_num(al) else 0
        out += [r + int(obj[k]) - base for obj, k in _rel_fields(s)]
    return out


def _anchor_targets(data: dict) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for s in _items(data, "strokes"):
        if isinstance(s, dict) and isinstance(s.get("anchor"), dict):
            out.append((f"stroke {s.get('id')}", s["anchor"]))
    for sp in _items(data, "spaces"):
        if isinstance(sp, dict) and isinstance(sp.get("after"), dict):
            out.append((f"space {sp.get('id')}", sp["after"]))
    return out


def _resolve_all(lines: list[str], data: dict) -> list[tuple[int, str]]:
    # resolve against the CodeMirror line list (a final newline adds an empty last line)
    return [pr.resolve_anchor(lines, a.get("line"), str(a.get("hash"))) for _, a in _anchor_targets(data)]


def reanchor(old_lines: list[str], new_lines: list[str], data: dict) -> tuple[dict, list[int]]:
    """Return a copy of the sidecar with anchors re-pointed through the edit, and the expected new line of each
    anchor target (strokes then spaces). Line lists are CodeMirror lines (trailing empty line included)."""
    new = json.loads(json.dumps(data))
    mp = line_map(old_lines, new_lines)
    expected = []
    owners = {id(st["anchor"]): st for st in _items(new, "strokes") if isinstance(st, dict) and isinstance(st.get("anchor"), dict)}
    for (_, a), (r, status) in zip(_anchor_targets(new), _resolve_all(old_lines, data)):
        m = mp[r] if 0 <= r < len(mp) else r
        expected.append(m)
        al = a.get("line")
        old_al = int(al) if pr._is_num(al) else 0
        st = owners.get(id(a))
        if st is not None:
            for obj, k in _rel_fields(st):
                w = r + int(obj[k]) - old_al  # the word line it points at now
                wm = mp[w] if 0 <= w < len(mp) else w + (m - r)
                obj[k] = wm  # read back as m + (wm - m): the same words
        if m != a.get("line"):
            a["line"] = m
        if status != "clamped" and 0 <= m < len(new_lines):
            h = pr.hash_line(new_lines[m])
            if h != a.get("hash") and pr.js_trim(old_lines[r]) != "":
                a["hash"] = h  # a same-size replaced line (a ticked box): the ink stays on that line
    return new, expected


def _counts(res: list[tuple[int, str]]) -> dict[str, int]:
    c = {"exact": 0, "moved": 0, "clamped": 0}
    for _, st in res:
        c[st] = c.get(st, 0) + 1
    return c


def _own_writes_file() -> Path:
    return pr.state_dir() / "own-writes.json"


def own_write(path: Path) -> dict:
    """{"sha": ..., "from_fp": ...} for the last sidecar write inkback made at path, or {}."""
    try:
        v = json.loads(_own_writes_file().read_text(encoding="utf-8")).get(str(path.resolve()))
    except (OSError, ValueError, AttributeError):
        return {}
    if isinstance(v, str):
        return {"sha": v}
    return v if isinstance(v, dict) else {}


def own_write_sha(path: Path) -> str | None:
    return own_write(path).get("sha")


def record_own_write(path: Path, from_fp: str | None = None) -> str:
    """Remember the bytes inkback just wrote, and the ink fingerprint they replaced: a re-anchor can re-hash a
    stroke whose line was edited in place, and the watcher must not read that as new ink."""
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    with state_lock("own-writes.lock"):  # read-modify-write; its own lock, so callers holding state_lock are fine
        try:
            d = json.loads(_own_writes_file().read_text(encoding="utf-8"))
            d = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            d = {}
        d[str(path.resolve())] = {"sha": sha, "from_fp": from_fp}
        atomic_write(_own_writes_file(), json.dumps(d, indent=2, sort_keys=True) + "\n")
    return sha


def _own_rewrite_of(path: Path, routed_fp: str | None) -> bool:
    """True when the sidecar's bytes are inkback's own last write and that write started from routed ink."""
    ow = own_write(path)
    if not routed_fp or ow.get("from_fp") != routed_fp:
        return False
    raw = _raw(path)
    return raw is not None and hashlib.sha256(raw).hexdigest() == ow.get("sha")


def sidecar_quiet(path: Path, debounce_s: float, wait_s: float) -> bool:
    """True once the sidecar has not been touched by the plugin for debounce_s (a file this module wrote last
    counts as quiet), waiting up to wait_s for that."""
    deadline = time.time() + max(0.0, wait_s)
    while True:
        try:
            age = time.time() - path.stat().st_mtime
            if age < debounce_s and own_write_sha(path) == hashlib.sha256(path.read_bytes()).hexdigest():
                return True
        except OSError:
            return True
        if age >= debounce_s:
            return True
        need = debounce_s - age  # wait only when the quiet point falls inside wait_s
        if time.time() + need > deadline:
            return False
        time.sleep(min(1.0, need + 0.01))


def _raw(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def edit_note(vault: Path | None, rel: str, fn: Callable[[list[str]], list[str]], debounce_s: float | None = None,
              wait_s: float | None = None, editor: EditorAdapter | None = None, dry_run: bool = False,
              fmap: _config.FrontmatterMap | None = None, ctx: Context | None = None) -> dict:
    """Apply fn to the note's lines, write atomically, keep the ink anchored. Returns the anchor self-check.
    fn sees the review keys under their canonical names (see to_canonical); `fmap` maps them back on write.
    With dry_run, nothing is written and the report carries a unified `diff` plus the check the edit would get.
    `ctx` supplies the vault, editor, frontmatter map and quiet window when they are not given."""
    if ctx is not None:
        vault = vault or ctx.vault
        editor = editor or ctx.editor
        fmap = fmap if fmap is not None else ctx.config.frontmatter
        debounce_s = ctx.config.debounce_s if debounce_s is None else debounce_s
        wait_s = ctx.config.wait_s if wait_s is None else wait_s
    debounce_s = DEFAULT_DEBOUNCE_S if debounce_s is None else debounce_s
    wait_s = DEFAULT_WAIT_S if wait_s is None else wait_s
    vault = vault or pr.vault_root()
    ed = editor or get_editor(vault)
    old_text = ed.read_document(rel)
    lines, nl, trailing = split_note(old_text)
    new_lines = from_canonical(fn(to_canonical(list(lines), fmap)), fmap)
    new_text = join_note(new_lines, nl, trailing)
    report: dict[str, Any] = {"note": rel, "changed": new_text != old_text, "sidecar": None, "anchors": 0,
                              "before": {}, "after": {}, "displaced": 0, "sidecar_rewritten": False}
    side_path = ed.resolve_sidecar(rel)
    side_raw = _raw(side_path)
    side_text = ed.read_ink(rel)
    data = None
    if side_text is not None:
        try:
            data = json.loads(side_text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            data = None
            report["sidecar_skipped"] = "ink file is not valid JSON; left untouched"
    if new_text == old_text:
        if data is not None:
            res = _resolve_all(pr.split_lines(old_text), data)
            report.update(sidecar=str(side_path), anchors=len(res), before=_counts(res), after=_counts(res))
        return report
    old_cm, new_cm = pr.split_lines(old_text), pr.split_lines(new_text)
    new_data, expected = (None, [])
    want_words: list[int] = []
    if data is not None:
        new_data, expected = ed.reanchor_ink(old_cm, new_cm, data)
        mp = line_map(old_cm, new_cm)
        want_words = [mp[w] if 0 <= w < len(mp) else w for w in _word_lines(old_cm, data)]
        report["before"] = _counts(_resolve_all(old_cm, data))
    if dry_run:
        report["diff"] = "".join(difflib.unified_diff(old_text.splitlines(keepends=True), new_text.splitlines(keepends=True),
                                                      f"a/{rel}", f"b/{rel}"))
        final = new_data if new_data is not None else data
        if data is not None and new_data is not None and new_data != data and not sidecar_quiet(side_path, debounce_s, 0):
            report["sidecar_skipped"] = (f"ink written inside the {debounce_s:g}s quiet window; a real edit now would "
                                         "leave anchors to the plugin's hash search")
            final = data
        if final is not None:
            after = _resolve_all(new_cm, final)
            report.update(sidecar=str(side_path), anchors=len(after), after=_counts(after),
                          displaced=_displaced(new_cm, final, after, expected, want_words))
        return report
    ed.write_document(rel, new_text)
    final = data
    if data is not None and new_data is not None and new_data != data:
        # Compare the stored bytes, not read_ink(): an adapter may derive anchors from the note text just written.
        quiet = sidecar_quiet(side_path, debounce_s, wait_s)
        # compared after the wait, so ink the editor saved while we waited is never overwritten
        unchanged = _raw(side_path) == side_raw if side_raw is not None else ed.read_ink(rel) == side_text
        if quiet and unchanged:
            ed.write_ink(rel, json.dumps(new_data, ensure_ascii=False, separators=(",", ":")))
            report["sidecar_rewritten"] = True
            if side_path.is_file():
                report["sidecar_sha256"] = record_own_write(side_path, ink_fingerprint(side_text or ""))
            final = new_data
        elif not unchanged:
            report["sidecar_skipped"] = "ink changed during the edit; anchors left to the plugin's hash search"
        else:
            report["sidecar_skipped"] = (f"ink written inside the {debounce_s:g}s quiet window (the editor may still be "
                                         "saving); anchors left to the plugin's hash search")
    if final is not None:
        after = _resolve_all(new_cm, final)
        report["sidecar"] = str(side_path)
        report["anchors"] = len(after)
        report["after"] = _counts(after)
        report["displaced"] = _displaced(new_cm, final, after, expected, want_words)
    return report


def _displaced(new_cm: list[str], final: dict, after: list, expected: list[int], want_words: list[int]) -> int:
    """Anchors off their mapped line plus char/text references off their mapped line."""
    return (sum(1 for (r, _), e in zip(after, expected) if r != e)
            + sum(1 for w, e in zip(_word_lines(new_cm, final), want_words) if w != e))


def describe_check(rep: dict) -> str:
    if not rep.get("sidecar"):
        return "ink check: no sidecar, nothing to keep anchored"
    a, b = rep["after"], rep["before"]
    s = (f"ink check: {rep['anchors']} anchors, after edit exact {a.get('exact', 0)}, moved {a.get('moved', 0)}, "
         f"clamped {a.get('clamped', 0)}, displaced {rep['displaced']}")
    if b:
        s += f" (before: exact {b.get('exact', 0)}, moved {b.get('moved', 0)}, clamped {b.get('clamped', 0)})"
    if rep.get("sidecar_rewritten"):
        s += "; sidecar anchors re-pointed"
    if rep.get("sidecar_skipped"):
        s += f"; {rep['sidecar_skipped']}"
    return s


# ---------------------------------------------------------------------------------------------
# reply
# ---------------------------------------------------------------------------------------------

LIST_PREFIX = re.compile(r"^(\s*)((?:[-*+]|\d+[.)])[ \t]+)")


def _indent(t: str) -> int:
    return len(t) - len(t.lstrip(" \t"))


def insertion_point(lines: list[str], idx: int) -> tuple[int, str, bool, bool]:
    """(insert index, line prefix, blank line before, blank line after) for a callout about line idx (0-based).
    The inked line itself is never touched, and no Markdown block is split: a paragraph, quote, table, fence or
    frontmatter gets the callout after its last line; a list item gets it nested inside the item."""
    n = len(lines)
    if n == 0:
        return 0, "", False, False
    idx = min(max(idx, 0), n - 1)
    fm = frontmatter_range(lines)
    if fm and idx <= fm[1]:
        idx = fm[1]
    ends = pr.block_ends(lines)
    for i in range(idx + 1):  # ink inside a fenced block (a blank line in code included) is answered after the fence
        f = pr.FENCE.match(lines[i])
        if f and i <= idx <= ends[i]:
            if ends[i] == i or not pr.js_trim(lines[ends[i]]).startswith(f.group(1)):
                # The fence never closes, so everything after it renders as code: answer above the fence instead.
                return i, "", i > 0 and pr.js_trim(lines[i - 1]) != "", True
            idx = ends[i]
            break
    t = lines[idx]
    fence_open = any(pr.FENCE.match(lines[i]) and ends[i] >= idx and i < idx for i in range(idx))
    lm = LIST_PREFIX.match(t)
    if lm and not fence_open and not (fm and idx == fm[1]):
        base = len(lm.group(1))
        prefix = " " * (base + len(lm.group(2)))
        j = idx
        while j + 1 < n:
            nx = lines[j + 1]
            if pr.js_trim(nx) == "":
                break
            nm = LIST_PREFIX.match(nx)
            if nm and len(nm.group(1)) <= base:
                break
            if not nm and _indent(nx) <= base and pr._starts_block(nx):
                break
            j += 1
        return j + 1, prefix, False, False
    if pr.js_trim(t) == "":
        nxt_blank = idx + 1 >= n or pr.js_trim(lines[idx + 1]) == ""
        return idx + 1, "", False, not nxt_blank
    e = ends[idx]
    if e + 1 >= n:
        return n, "", True, False
    if pr.js_trim(lines[e + 1]) == "":
        after = e + 2
        return after, "", False, after < n and pr.js_trim(lines[after]) != ""
    return e + 1, "", True, True


GITHUB_ALERTS = {"answer": "NOTE", "proposal": "TIP", "note": "NOTE", "question": "IMPORTANT"}


def callout_lines(kind: str, rnd: int, body: str, author: str | None, style: str = "obsidian",
                  template: str | None = None) -> list[str]:
    """The reply block. Styles: `obsidian` callouts, `github` alerts, a plain `blockquote`, or a `template` file
    with {type} {label} {kind} {round} {author} {by} {body} {quoted_body} placeholders."""
    ctype, label = KINDS[kind]
    by = f" from {author}" if author else ""
    body_lines = body.strip("\n").splitlines() or [""]
    quoted = [f"> {b}".rstrip() for b in body_lines]
    if style == "github":
        return [f"> [!{GITHUB_ALERTS[kind]}]", f"> **{label} (r{rnd})**{by}", *quoted]
    if style == "blockquote":
        return [f"> **{label} (r{rnd})**{by}", *quoted]
    if style == "template" and template:
        text = Path(template).expanduser().read_text(encoding="utf-8") if "\n" not in template else template
        try:
            out = text.strip("\n").format(type=ctype, label=label, kind=kind, round=rnd, author=author or "", by=by,
                                          body="\n".join(body_lines), quoted_body="\n".join(quoted))
        except (KeyError, IndexError, ValueError) as e:
            raise pr.ReviewError(f"callout template {template}: bad placeholder ({e})") from e
        return [t.rstrip() for t in out.splitlines()]
    return [f"> [!{ctype}] {label} (r{rnd}){by}", *quoted]


def _note_rel(note: str | Path, vault: Path) -> str:
    rel = pr.note_vault_path(note, vault)
    if not (vault / rel).is_file():
        raise pr.ReviewError(f"no such note: {rel}")
    return rel


def current_round(lines: list[str]) -> int:
    try:
        return max(0, int(fm_get(lines).get("review_round", "0") or 0))
    except ValueError:
        return 0


def reply(note: str | Path, body: str, after_line: int | None = None, kind: str = "answer", rnd: int | None = None,
          author: str | None = None, summary: str | None = None, vault: Path | None = None,
          now: _dt.datetime | None = None, debounce_s: float | None = None, wait_s: float | None = None,
          footer: bool = True, ctx: Context | None = None, dry_run: bool = False) -> dict:
    """One callout under `after_line` (1-based, the round's PNG numbering). See reply_many for several at once."""
    if after_line is not None and not body.strip():
        raise pr.ReviewError("--body is empty")
    items = [{"after_line": after_line, "body": body, "kind": kind}] if after_line is not None else []
    res = reply_many(note, items, rnd, author, summary, vault, now, debounce_s, wait_s, footer, ctx, dry_run)
    res["inserted_at"] = res["replies"][0]["inserted_at"] if res["replies"] else None
    res["mapped_from"] = res["replies"][0]["mapped_from"] if res["replies"] else None
    return res


def reply_many(note: str | Path, replies: list[dict], rnd: int | None = None, author: str | None = None,
               summary: str | None = None, vault: Path | None = None, now: _dt.datetime | None = None,
               debounce_s: float | None = None, wait_s: float | None = None, footer: bool = True,
               ctx: Context | None = None, dry_run: bool = False) -> dict:
    """Insert several callouts in one atomic edit with one anchor rewrite and one check. Each reply is
    {"after_line": N, "body": "...", "kind": "answer"}; N is the round's PNG line number. `dry_run` returns the
    unified diff and writes nothing."""
    ctx = ctx or Context(vault)
    vault = ctx.vault
    cfg = ctx.config
    wait_s = cfg.wait_s if wait_s is None else wait_s
    debounce_s = cfg.debounce_s if debounce_s is None else debounce_s
    items = []
    for k, r in enumerate(replies):
        if not isinstance(r, dict):
            raise pr.ReviewError(f"reply {k + 1}: expected an object with after_line and body")
        kind = r.get("kind") or "answer"
        if kind not in KINDS:
            raise pr.ReviewError(f"reply {k + 1}: kind must be one of {', '.join(KINDS)}")
        n = r.get("after_line")
        if isinstance(n, bool) or not isinstance(n, int):
            raise pr.ReviewError(f"reply {k + 1}: after_line must be an integer")
        body = str(r.get("body") or "")
        if not body.strip():
            raise pr.ReviewError(f"reply {k + 1}: body is empty")
        items.append((k, n, body, kind))
    if not items and not summary:
        raise pr.ReviewError("give --after-line N (with --body) or --summary")
    rel = _note_rel(note, vault)
    info: dict[str, Any] = {"replies": [None] * len(items)}
    known = load_state()["notes"].get(rel) or {}

    def fn(lines: list[str]) -> list[str]:
        r = rnd or current_round(lines) or 1
        info["round"] = r
        out = list(lines)
        snap = pr.state_dir() / "rounds" / note_key(rel) / f"r{r}" / SNAPSHOT
        if not snap.is_file() and known.get("round") == r and known.get("round_dir"):
            snap = Path(str(known["round_dir"])) / SNAPSHOT
        base = out
        if snap.is_file():
            base, _, _ = split_note(snap.read_text(encoding="utf-8"))
            base = to_canonical(base, cfg.frontmatter)
        mp = line_map(base, out) if base is not out and base else None
        planned = []
        for k, n, body, kind in items:
            if not 1 <= n <= max(len(base), 1):
                raise pr.ReviewError(f"--after-line {n} is outside the note (1-{len(base)})")
            target = mp[n - 1] if mp is not None else n - 1  # PNG numbering followed into the note as it is now
            planned.append((target, k, n, body, kind))
        done = []  # (k, at, size), bottom-up so earlier targets keep their index
        for target, k, n, body, kind in sorted(planned, key=lambda t: (t[0], t[1]), reverse=True):
            block = callout_lines(kind, r, body, author, cfg.callout, cfg.callout_template)
            before = len(out)
            out, at = ctx.editor.insert_reply(out, target, block)
            done.append((k, at, len(out) - before, n if mp is not None else None))
        for idx, (k, at, _size, mapped) in enumerate(done):
            final = None if at is None else at + sum(sz for (_, a2, sz, _) in done[idx + 1:] if a2 is not None and a2 <= at)
            info["replies"][k] = {"after_line": items[k][1], "inserted_at": final, "mapped_from": mapped}
        mid = list(out)
        status = fm_get(out).get("review_status")
        if footer:
            entry = f"- Round {r}: answered ({stamp(now)})" + (f": {summary.strip()}" if summary else "")
            out = ensure_footer(out, entry, round_prefix=None if summary else f"- Round {r}: answered",
                                approve_text=cfg.approve_text)
        info["status"] = "approved" if status == "approved" else "answered"
        if status != "approved":
            out = fm_set(out, {"review_status": "answered", "review_round": max(r, current_round(out))})
        if out != mid:  # footer and frontmatter edits can shift the inserted blocks
            m2 = line_map(mid, out)
            for rep_info in info["replies"]:
                if rep_info and rep_info["inserted_at"]:
                    rep_info["inserted_at"] = m2[rep_info["inserted_at"] - 1] + 1
        return out

    rep = edit_note(vault, rel, fn, debounce_s, wait_s, ctx.editor, dry_run=dry_run, fmap=cfg.frontmatter)
    res = {"note": rel, "round": info.get("round"), "replies": info["replies"], "check": rep, "dry_run": dry_run}
    if dry_run:
        res["diff"] = rep.get("diff", "")
        return res
    with state_lock():
        st = load_state()
        n = st["notes"].setdefault(rel, {})
        # state follows the frontmatter: an approved note stays approved, and a reply to an earlier round
        # never moves the latest round back
        n.update(status=info.get("status", "answered"), round=max(int(n.get("round") or 0), int(info.get("round") or 0)),
                 answered_at=(now or now_local()).isoformat(timespec="seconds"))
        save_state(st)
    log_event({"event": "reply", "note": rel, "round": info.get("round"), "replies": len(items), "check": rep})
    return res


def contains_block(lines: list[str], block: list[str]) -> bool:
    k = len(block)
    return any(lines[i:i + k] == block for i in range(len(lines) - k + 1))


_contains = contains_block


# ---------------------------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------------------------


def approve(note: str | Path, archive_ink: bool = False, msg: str | None = None, by: str = "agent",
            vault: Path | None = None, now: _dt.datetime | None = None, debounce_s: float | None = None,
            wait_s: float | None = None, st: dict | None = None, ctx: Context | None = None) -> dict:
    ctx = ctx or Context(vault)
    vault = ctx.vault
    wait_s = ctx.config.wait_s if wait_s is None else wait_s
    debounce_s = ctx.config.debounce_s if debounce_s is None else debounce_s
    rel = _note_rel(note, vault)
    info: dict[str, Any] = {}

    def fn(lines: list[str]) -> list[str]:
        info["round"] = current_round(lines)
        entry = f"- Approved ({stamp(now)}, {by})" + (f": {msg.strip()}" if msg else "")
        return ctx.editor.approve_document(lines, entry, ctx.config.approve_text)

    rep = edit_note(vault, rel, fn, debounce_s, wait_s, ctx.editor, fmap=ctx.config.frontmatter)
    queue_ticked = tick_queue_entry(vault, rel, now, ctx.editor)
    if st is None:
        with state_lock():
            st = load_state()
            archived = _approve_state(ctx, rel, info["round"], archive_ink, by, now, st)
            save_state(st)
    else:
        archived = _approve_state(ctx, rel, info["round"], archive_ink, by, now, st)
    log_event({"event": "approve", "note": rel, "by": by, "archived": archived, "check": rep})
    return {"note": rel, "round": info["round"], "archived": archived, "queue_ticked": queue_ticked, "check": rep}


def _approve_state(ctx: Context, rel: str, rnd: int, archive_ink: bool, by: str, now: _dt.datetime | None,
                   st: dict) -> str | None:
    archived = None
    side = ctx.editor.resolve_sidecar(rel)
    if archive_ink:
        base = ctx.config.archive_dir.expanduser() if ctx.config.archive_dir else pr.state_dir() / "archive"
        dest = ctx.editor.archive_ink(rel, base / note_key(rel), f"r{rnd}")
        if dest is not None:
            archived = str(dest)
            st["sidecars"].pop(pr._rel_to(side, ctx.vault), None)
    n = st["notes"].setdefault(rel, {})
    n.update(status="approved", approved_at=(now or now_local()).isoformat(timespec="seconds"), approved_by=by)
    if archived:
        n["archived"] = archived
    return archived


def tick_queue_entry(vault: Path, rel: str, now: _dt.datetime | None = None, editor: EditorAdapter | None = None) -> bool:
    qrel = f"{pr.REVIEW_DIR}/{pr.QUEUE_NOTE}"
    if not (vault / qrel).is_file():
        return False
    target = pr.link_target(rel)
    hit = {"done": False}

    def fn(lines: list[str]) -> list[str]:
        out = list(lines)
        for i, t in enumerate(out):
            if t.startswith("- [ ] ") and (f"[[{target}|" in t or f"[[{target}]]" in t):
                out[i] = "- [x] " + t[6:] + f" (approved {stamp(now)})"
                hit["done"] = True
                break
        return out

    edit_note(vault, qrel, fn, wait_s=0, editor=editor)
    return hit["done"]


def queued_notes(vault: Path) -> list[str]:
    qp = vault / pr.REVIEW_DIR / pr.QUEUE_NOTE
    if not qp.is_file():
        return []
    out = []
    for t in qp.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^- \[ \] \[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]", t)
        if m:
            target = m.group(1)
            out.append(target if not (vault / f"{target}.md").is_file() and (vault / target).is_file() else f"{target}.md")
    return out


# ---------------------------------------------------------------------------------------------
# routing
# ---------------------------------------------------------------------------------------------


Sender = Callable[[str, dict], bool]
HOOK_TIMEOUT_S = _hooks.HOOK_TIMEOUT_S


def hook_targets(on_ink: list[str] | None = None, webhooks: list[str] | None = None,
                 config: _config.Config | None = None) -> list[str]:
    """Shell commands and http(s) URLs that receive each event; $INKBACK_ON_INK and $INKBACK_WEBHOOK add one each,
    and every [[hooks]] entry in the config adds its target."""
    out = list(on_ink or []) + list(webhooks or [])
    for env in ("INKBACK_ON_INK", "INKBACK_WEBHOOK"):
        v = os.environ.get(env, "").strip()
        if v and v not in out:
            out.append(v)
    if config is not None:
        for h in _hooks.HookSet.from_specs(config.hooks).targets:
            if h not in out:
                out.append(h)
    return out


def _is_url(target: str) -> bool:
    return target.startswith(("http://", "https://"))


hook_env = _hooks.hook_env


def default_sender(target: str, event: dict) -> bool:
    """Deliver one event: POST it as JSON to a URL, or run a shell command with the JSON on stdin (exit 0 = done).
    `file:<dir>`, `python:<mod:fn>` and `plugin:<name>` targets go to the matching adapter in adapters/hooks.py."""
    ok = _hooks.default_sender(target, event)
    if not ok:
        log_event({"event": "send-failed", "target": target, "error": _hooks.last_error.get(target, "")})
    return ok


def build_sender(config: _config.Config) -> Sender:
    """A sender that knows the configured hooks (webhook secrets, headers, timeouts) and logs failures."""
    hs = _hooks.HookSet.from_specs(config.hooks)

    def send(target: str, event: dict) -> bool:
        ok = hs(target, event)
        if not ok:
            log_event({"event": "send-failed", "target": target, "error": _hooks.last_error.get(target, "")})
        return ok

    return send


def targets_for(rel: str, event_name: str, targets: list[str], config: _config.Config) -> list[str]:
    """The targets one note's event goes to: a matching [[routes]] entry with `hooks` narrows them by hook name,
    and a configured hook only gets the events it lists."""
    hs = _hooks.HookSet.from_specs(config.hooks)
    route = config.route_for(rel)
    out = list(targets)
    if route is not None and route.hooks is not None:
        allowed = {hs.names.get(n, n) for n in route.hooks}
        out = [t for t in out if t in allowed]
    return [t for t in out if t not in hs.hooks or hs.wants(t, event_name)]


def send_safely(sender: Sender, target: str, event: dict) -> bool:
    """sender(target, event), with an exception counted as a failed delivery and logged."""
    try:
        return bool(sender(target, event))
    except Exception as err:  # a custom hook that raises is a failed delivery, never a crashed pass
        _hooks.last_error[target] = f"{type(err).__name__}: {err}"[-400:]
        log_event({"event": "hook-error", "target": target, "id": event.get("id"), "error": str(err)})
        return False


def deliver(event: dict, targets: list[str], sender: Sender, st: dict) -> list[str]:
    """Send to every target; each failure goes to the outbox on its own, so a retry never repeats a success."""
    done = []
    for t in targets:
        if send_safely(sender, t, event):
            done.append(t)
        else:
            st["outbox"].append({"id": event["id"], "target": t, "event": event, "attempts": 1})
    return done


def read_ink_text(editor: EditorAdapter, note: str, sidecar: Path) -> str:
    """The note's ink as Pencil Layer v2 text through the adapter, falling back to the raw file when the adapter
    cannot convert it (a missing note, a half-written file); the raw text then reads as malformed or as no ink."""
    try:
        text = editor.read_ink(note)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        text = None
    return text if text is not None else sidecar.read_text(encoding="utf-8", errors="replace")


def ink_fingerprint(text: str) -> str | None:
    """sha256 of the ink without its line numbers (anchor.line, char.line, text.endLine, after.line) and
    contentWidth, so anchor rewrites by this module or the plugin never count as new ink (None: not ink JSON)."""
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    strokes = []
    for s in _items(d, "strokes"):
        if isinstance(s, dict):
            s = dict(s)
            for key, drop in (("anchor", "line"), ("char", "line"), ("text", "endLine")):
                if isinstance(s.get(key), dict):
                    s[key] = {k: v for k, v in s[key].items() if k != drop}
            strokes.append(s)
    spaces = []
    for sp in _items(d, "spaces"):
        if isinstance(sp, dict):
            sp = dict(sp)
            if isinstance(sp.get("after"), dict):
                sp["after"] = {k: v for k, v in sp["after"].items() if k != "line"}
            spaces.append(sp)
    strokes.sort(key=lambda s: str(s.get("id")))
    spaces.sort(key=lambda s: str(s.get("id")))
    canon = json.dumps({"strokes": strokes, "spaces": spaces, "pages": d.get("pages")}, sort_keys=True,
                       separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def stroke_ids(text: str) -> list[str]:
    """Stroke ids as the render sees them (parse_ink: unusable strokes dropped, duplicate ids made unique)."""
    try:
        return [s.id for s in pr.parse_ink(text).strokes]
    except (ValueError, AttributeError, TypeError):
        return []


Renderer = Callable[..., dict]  # (rel, out_dir, vault[, prior_strokes=...]) -> render result


def default_renderer(rel: str, out: Path, vault: Path, prior_strokes: list[str] | None = None) -> dict:
    return pr.render(rel, out, vault, prior_strokes=prior_strokes)


def config_renderer(ctx: Context) -> Renderer:
    """The renderer watch uses: the context's editor and the [render] settings (format, layout, crops)."""
    cfg = ctx.config

    def renderer(rel: str, out: Path, v: Path, prior_strokes: list[str] | None = None) -> dict:
        return pr.render(rel, out, v, editor=ctx.editor, fmt=cfg.render_format, crops=cfg.render_crops,
                         layout=cfg.render_layout, prior_strokes=prior_strokes)
    return renderer


def _call_renderer(renderer: Renderer, rel: str, out: Path, vault: Path, prior: list[str] | None) -> dict:
    """Pass prior_strokes to renderers that take it; plain (rel, out, vault) renderers keep working."""
    try:
        takes = "prior_strokes" in inspect.signature(renderer).parameters
    except (TypeError, ValueError):
        takes = False
    return renderer(rel, out, vault, prior_strokes=prior) if takes else renderer(rel, out, vault)


def _lines_summary(anchored_path: str | None) -> tuple[list[int], list[str]]:
    if not anchored_path:
        return [], []
    try:
        aj = json.loads(Path(anchored_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    lines: set[int] = set()
    words: list[str] = []
    for c in aj.get("clusters") or []:
        lines.update(int(x) for x in c.get("lines") or [] if isinstance(x, int))
        if c.get("after_line"):
            lines.add(int(c["after_line"]))
        hl = " ".join(c.get("highlighted_text") or [])
        if hl:
            words.append(hl)
    return sorted(lines), words


def agent_prompt(vault: Path, rel: str, rnd: int, res: dict | None, err: str | None, total: int, new: int,
                 removed: int, config: _config.Config | None = None, editor: EditorAdapter | None = None) -> str:
    """Plain-text instructions any coding agent can follow as-is (also sent as the event's `prompt`).
    A [prompt] template in the config can rewrap it with $default, $note, $note_path, $round, $images, $pngs,
    $svgs, $anchored, $lines, $reply_cmd and $approve_cmd."""
    note_abs = str(vault / rel)
    lines, _ = _lines_summary(res.get("anchored") if res else None)
    where = f" on lines {', '.join(map(str, lines))}" if lines else ""
    delta = f"{new} new" + (f", {removed} erased" if removed else "") + f" since r{rnd - 1}" if rnd > 1 else "first round"
    v = f'--vault "{vault}" '
    images = list((res or {}).get("pngs") or []) or list((res or {}).get("svgs") or [])
    out = [f"New Apple Pencil ink on {rel} (round r{rnd}): {total} strokes ({delta}){where}."]
    if res and images:
        kind = "PNGs" if res.get("pngs") else "SVGs"
        out.append(f"Page {kind} (ink composited on the note, 1-based line numbers in the gutter): " + " ".join(images))
        if res.get("crops"):
            out.append("Close-ups of each cluster of ink: " + " ".join(res["crops"]))
        out.append(f"Strokes by line, with the words under them: {res['anchored']}")
    else:
        side = (editor or get_editor(vault)).resolve_sidecar(rel)
        out.append(f"Render failed ({err}); read the sidecar directly: {side}")
    out.append("Transcribe handwriting verbatim first and keep your reading of it separate. Ask before acting on an "
               "ambiguous arrow.")
    out.append("Answer in place, one callout under each inked line you answer. Use the PNG line numbers for every reply "
               "this round; they are mapped past earlier callouts:")
    reply_cmd = (f'inkback {v}reply "{note_abs}" --after-line <N> --round {rnd} '
                 '--kind answer|proposal|question|note --body "<text>"')
    approve_cmd = f'inkback {v}approve "{note_abs}" [--archive-ink]'
    out.append(f"  {reply_cmd}")
    out.append(f'When the reviewer writes "go" or ticks Approve, or you are done: {approve_cmd}')
    default = "\n".join(out)
    if config is None or not config.prompt_template:
        return default
    try:
        tpl = Path(config.prompt_template).expanduser().read_text(encoding="utf-8")
    except OSError as e:
        raise pr.ReviewError(f"prompt template {config.prompt_template}: {e.strerror}") from e
    import string

    return string.Template(tpl).safe_substitute(
        default=default, note=rel, note_path=note_abs, round=rnd, images=" ".join(images),
        pngs=" ".join((res or {}).get("pngs") or []), svgs=" ".join((res or {}).get("svgs") or []),
        anchored=(res or {}).get("anchored") or "", lines=", ".join(map(str, lines)), reply_cmd=reply_cmd,
        approve_cmd=approve_cmd, strokes=total, new_strokes=new, erased_strokes=removed,
    ).strip("\n")


def route(vault: Path, rel: str, side_text: str, st: dict, now: _dt.datetime, sender: Sender, renderer: Renderer,
          targets: list[str], ctx: Context | None = None) -> dict:
    ctx = ctx or Context(vault)
    lines, _, _ = split_note(ctx.editor.read_document(rel))
    lines = to_canonical(lines, ctx.config.frontmatter)
    fm = fm_get(lines)
    rt = ctx.config.route_for(rel)
    owner = fm.get("review_owner") or (rt.owner if rt else None) or None
    n = st["notes"].setdefault(rel, {})
    rnd = max(current_round(lines), int(n.get("round") or 0)) + 1
    out = pr.state_dir() / "rounds" / note_key(rel) / f"r{rnd}"
    # stamp first, so the PNG's line numbers are the note's numbers when the agent reads them
    rep = edit_note(vault, rel, lambda ls: fm_set(ls, {"review_status": "routed", "review_round": rnd}), wait_s=0,
                    editor=ctx.editor, fmap=ctx.config.frontmatter)
    out.mkdir(parents=True, exist_ok=True)
    atomic_write(out / SNAPSHOT, ctx.editor.read_document(rel))
    ids = stroke_ids(side_text)
    prev = set(n.get("stroke_ids") or [])
    res, err = None, None
    try:
        res = _call_renderer(renderer, rel, out, vault, sorted(prev) if prev else None)
    except (pr.ReviewError, OSError, subprocess.SubprocessError) as e:
        err = f"{type(e).__name__}: {e}"
    new = sum(1 for i in ids if i not in prev)
    removed = sum(1 for i in prev if i not in set(ids))
    line_nums, highlighted = _lines_summary((res or {}).get("anchored"))
    pngs = (res or {}).get("pngs") or []
    svgs = (res or {}).get("svgs") or []
    event = {
        "event": "ink", "id": f"inkback:{note_key(rel)}:r{rnd}", "vault": str(vault), "note": rel,
        "note_path": str(vault / rel), "round": rnd, "owner": owner, "editor": ctx.editor.name,
        "strokes": len(ids), "new_strokes": new, "erased_strokes": removed, "lines": line_nums,
        "highlighted": highlighted, "pngs": pngs, "svgs": svgs, "images": pngs or svgs,
        "crops": (res or {}).get("crops") or [], "new_clusters": (res or {}).get("new_clusters"),
        "anchored": (res or {}).get("anchored"),
        "render_error": err, "round_dir": str(out),
        "prompt": agent_prompt(vault, rel, rnd, res, err, len(ids), new, removed, ctx.config, ctx.editor),
    }
    atomic_write(out / "event.json", json.dumps(event, indent=2, ensure_ascii=False) + "\n")
    tg = targets_for(rel, "ink", targets, ctx.config)
    done = deliver(event, tg, sender, st)
    ok = len(done) == len(tg)
    n.update(round=rnd, status="routed", routed_at=now.isoformat(timespec="seconds"), stroke_ids=ids,
             round_dir=str(out), delivered=ok)
    rec = {"event": "route", "note": rel, "round": rnd, "targets": len(tg), "delivered": ok,
           "render_error": err, "pngs": pngs, "svgs": svgs, "event_file": str(out / "event.json"), "check": rep}
    log_event(rec)
    return rec


def _event_approved(vault: Path, rel: str, rec: dict, sender: Sender, st: dict, targets: list[str],
                    ctx: Context | None = None) -> bool:
    ctx = ctx or Context(vault)
    lines, _, _ = split_note(ctx.editor.read_document(rel))
    fm = fm_review(lines, ctx.config.frontmatter)
    rt = ctx.config.route_for(rel)
    event = {
        "event": "approved", "id": f"inkback:{note_key(rel)}:approved:r{rec['round']}", "vault": str(vault),
        "note": rel, "note_path": str(vault / rel), "round": rec["round"],
        "owner": fm.get("review_owner") or (rt.owner if rt else None) or None, "editor": ctx.editor.name,
        "archived": rec.get("archived"),
        "prompt": f"The reviewer ticked Approve on {rel} (round r{rec['round']}). Go forward with the plan as answered. "
                  f"Note: {vault / rel}",
    }
    tg = targets_for(rel, "approved", targets, ctx.config)
    return len(deliver(event, tg, sender, st)) == len(tg)


def watch_once(vault: Path | None = None, now: _dt.datetime | None = None, debounce_s: float | None = None,
               sender: Sender | None = None, renderer: Renderer | None = None, dry_run: bool = False,
               targets: list[str] | None = None, ctx: Context | None = None) -> dict:
    ctx = ctx or Context(vault)
    vault = ctx.vault
    cfg = ctx.config
    debounce_s = cfg.debounce_s if debounce_s is None else debounce_s
    now = now or now_local()
    t = now.timestamp()
    sender = sender or (build_sender(cfg) if cfg.hooks else default_sender)
    targets = hook_targets(config=cfg) if targets is None else targets
    if renderer is None:
        renderer = config_renderer(ctx)
    summary: dict[str, Any] = {"off": False, "routed": [], "waiting": [], "approved": [], "retried": 0, "errors": []}
    if off_file().exists():
        summary["off"] = True
        return summary
    with state_lock():
        st = load_state()
        queued_before = len(st["outbox"])
        present = set()
        for cand in ctx.editor.list_ink_candidates():
            p, side, rel = cand.sidecar, cand.key, cand.note
            if not cfg.wants(rel):
                continue
            present.add(side)
            e = st["sidecars"].setdefault(side, {})
            try:
                sto = p.stat()
            except OSError:
                continue
            statkey = [sto.st_size, sto.st_mtime_ns]
            if e.get("stat") == statkey and not e.get("pending_fp"):
                continue
            text = read_ink_text(ctx.editor, rel, p)
            fp = ink_fingerprint(text)
            e["stat"] = statkey
            if fp is not None and fp != e.get("routed_fp") and _own_rewrite_of(p, e.get("routed_fp")):
                e["routed_fp"] = fp  # inkback re-anchored ink that was already routed: not new ink
            if fp is None or fp == e.get("routed_fp"):
                e.pop("pending_fp", None)
                e.pop("pending_since", None)
                continue
            if not (vault / rel).is_file() or not rel.endswith(note_ext(ctx.editor)):
                if e.get("orphan_fp") != fp:
                    e["orphan_fp"] = fp
                    log_event({"event": "orphan", "sidecar": side})
                continue
            if e.get("pending_fp") != fp:
                e["pending_fp"], e["pending_since"] = fp, t
            if t - max(sto.st_mtime, float(e["pending_since"])) < debounce_s:
                summary["waiting"].append(rel)
                continue
            if dry_run:
                summary["routed"].append({"note": rel, "dry_run": True})
                continue
            try:
                rec = route(vault, rel, text, st, now, sender, renderer, targets, ctx)
            except Exception as err:  # one bad note never stops the watcher; the error is logged and reported
                summary["errors"].append(f"{rel}: {type(err).__name__}: {err}")
                log_event({"event": "route-error", "note": rel, "error": str(err)})
                continue
            e["routed_fp"] = fp
            if _own_rewrite_of(p, fp):  # routing stamped the note and re-anchored the ink it just routed
                e["routed_fp"] = ink_fingerprint(read_ink_text(ctx.editor, rel, p)) or fp
            e.pop("pending_fp", None)
            e.pop("pending_since", None)
            try:
                s2 = p.stat()
                e["stat"] = [s2.st_size, s2.st_mtime_ns]
            except OSError:
                pass
            summary["routed"].append(rec)
        for side in [s for s in st["sidecars"] if s not in present]:
            # keep what was routed: a file that sync removes for a moment and puts back is not new ink
            kept = {k: v for k, v in st["sidecars"][side].items() if k == "routed_fp"}
            if kept:
                st["sidecars"][side] = kept
            else:
                st["sidecars"].pop(side, None)
        # one-tap approval: the footer box on a tracked note going from [ ] to [x]
        tracked = set(queued_notes(vault)) | {r for r, n in st["notes"].items() if n.get("status") in ("routed", "answered")}
        for rel in sorted(tracked):
            p = vault / rel
            if not p.is_file():
                continue
            try:
                lines, _, _ = split_note(ctx.editor.read_document(rel))
            except (OSError, UnicodeDecodeError):
                continue
            if fm_review(lines, cfg.frontmatter).get("review_status") == "approved" \
                    or checkbox_state(lines, cfg.approve_text) is not True:
                continue
            if dry_run:
                summary["approved"].append({"note": rel, "dry_run": True})
                continue
            rec = approve(rel, by="checkbox", vault=vault, now=now, wait_s=0, st=st, ctx=ctx)
            _event_approved(vault, rel, rec, sender, st, targets, ctx)
            summary["approved"].append(rec)
        if not dry_run:
            keep = st["outbox"][queued_before:]  # queued in this pass: first retry is next pass
            late: set[str] = set()
            for item in st["outbox"][:queued_before]:
                summary["retried"] += 1
                if send_safely(sender, item["target"], item["event"]):
                    log_event({"event": "delivered-late", "id": item["id"], "attempts": item["attempts"] + 1})
                    late.add(item["id"])
                    continue
                item["attempts"] += 1
                if item["attempts"] >= MAX_ATTEMPTS:
                    log_event({"event": "dropped", "id": item["id"], "target": item["target"]})
                    continue
                keep.append(item)
            st["outbox"] = keep
            waiting = {i["id"] for i in keep}
            for rel, n in st["notes"].items():
                eid = f"inkback:{note_key(rel)}:r{n.get('round')}"
                if n.get("delivered") is False and eid in late and eid not in waiting:
                    n["delivered"] = True
            st["last_pass"] = now.isoformat(timespec="seconds")
            save_state(st)
    return summary


def status(vault: Path | None = None, ctx: Context | None = None) -> dict:
    vault = vault or (ctx.vault if ctx is not None else None)
    st = load_state()
    return {"off": off_file().exists(), "notes": st["notes"], "outbox": len(st["outbox"]),
            "sidecars": len(st["sidecars"]), "last_pass": st.get("last_pass"),
            "queued": queued_notes(vault or pr.vault_root())}

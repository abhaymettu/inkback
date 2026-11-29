# Custom adapters

inkback has two extension points written in Python: editor adapters (where ink and notes live) and delivery hooks (where events go). Both are `typing.Protocol` classes in `inkback.adapters`, checked at runtime with `isinstance`. The package ships `py.typed`.

## Editor adapters

The engine (rounds, debounce, rendering, re-anchoring, hooks, retries) reads and writes the editor only through `EditorAdapter`. Ink crosses that boundary as text in the Pencil Layer v2 schema (`docs/SCHEMA.md`). An editor with another format converts in `read_ink` and `write_ink` and gets the rest unchanged.

### Protocol

| member | contract |
|---|---|
| `name: str` | adapter name, reported in each event's `editor` field |
| `vault: Path` | root folder |
| `resolve_sidecar(note) -> Path` | where the ink for a vault-relative note lives; it may not exist yet |
| `note_for_sidecar(sidecar) -> str \| None` | the note an ink file belongs to, or `None` when the file is not this editor's |
| `list_ink_candidates() -> list[InkCandidate]` | every ink file under the vault, in a stable order; `InkCandidate(note, sidecar, key)` with `key` a stable vault-relative id |
| `read_document(note) -> str` | note text exactly as stored, line endings included (read bytes and decode; `read_text` turns CRLF into LF) |
| `write_document(note, text)` | write the note; must be atomic |
| `read_ink(note) -> str \| None` | the note's ink as Pencil Layer v2 JSON text, or `None` |
| `write_ink(note, text)` | store v2 JSON text, converting to the editor's format if needed; must be atomic |
| `insert_reply(lines, index, block)` | insert a reply block about 0-based line `index`; return the new lines and the 1-based first line of the block, or `None` when the same block is already there |
| `reanchor_ink(old_lines, new_lines, data)` | re-point v2 ink through a text edit; return the new ink and the expected line of each anchor |
| `approve_document(lines, entry, approve_text)` | the note's lines with approval applied |
| `archive_ink(note, dest_dir, name) -> Path \| None` | move the ink out of the editor's reach; return where it went |

### `FileSidecarAdapter`

Most editors keep one ink file per note. `FileSidecarAdapter` implements every member for that layout; a subclass supplies only where the file is:

| override | required | default |
|---|---|---|
| `resolve_sidecar(note)` | yes | |
| `note_for_sidecar(sidecar)` | yes | |
| `sidecar_globs` | no | `("**/*.json",)`, relative to `ink_root()` |
| `ink_root()` | no | the vault |

Hidden files, anything under a dot folder (`.trash`, `.obsidian`, sync temp folders) and `.bak` files are never listed. Constructor keyword arguments arrive from `[editor] options` in `inkback.toml` and are kept in `self.options`.

The built-in `markdown-sidecar` adapter is the minimal case: about 40 lines, mapping `plans/week-3.md` to `plans/week-3.ink.json`.

### A different ink format

`examples/adapters/line_strokes.py` adapts an editor that stores `<note stem>.strokes.json` with 0-based line numbers, point lists in pixels, and no line hashes:

```json
{"width": 700, "marks": [{"line": 8, "color": "#0072B2", "width": 2.5, "highlight": false,
                          "path": [[93.5, 1.5], [90.1, 0.9]]}]}
```

`read_ink` builds v2 strokes: `anchor = {line, hash_line(text of that line)}` and `xy` as tenths of a pixel, first point absolute and then deltas. `write_ink` maps the re-anchored v2 strokes back to `marks` with line numbers and point paths. `tests/test_adapters.py` runs a full round on it: the watcher routes the note, a reply inserts a callout, every stroke below moves down by the inserted lines and stays on its original words, and the anchor check reports 0 displaced.

Constraints on a converting adapter:

- `read_ink` may depend on the note text (to compute hashes, as here). The engine detects ink written during an edit by comparing the stored bytes at `resolve_sidecar`, not by calling `read_ink` again.
- `write_ink` receives every v2 field the engine read. Fields the editor cannot store (`char`, `text`, `space`, pressure) are dropped on write; anchoring needs only `anchor.line` and `anchor.hash`.
- Stroke `id`s must be stable across a read and write, so new-ink detection can tell this round's strokes from earlier ones.

### Selecting an adapter

| how | value |
|---|---|
| `inkback.toml` | `editor = "line_strokes:LineStrokesAdapter"` with the module on `PYTHONPATH` |
| command line | `inkback --editor line_strokes:LineStrokesAdapter ...` |
| entry point | `[project.entry-points."inkback.editors"]` `line-strokes = "my_pkg.line_strokes:LineStrokesAdapter"`, then `editor = "line-strokes"` |

`inkback doctor` reports the adapter in use and lists the ink files it finds. `inkback.adapters.editor_names()` lists every installed name.

### Non-file editors

An editor whose ink lives behind an API (a web canvas, a database) implements the protocol directly instead of subclassing, and keeps a local cache file per note. The watcher detects change and measures the quiet period from the size and modification time of each candidate's `sidecar` path, so that path must exist and change whenever the ink does. A sync step (a thread, a cron job, the editor's webhook) refreshes the cache files; `read_ink` and `write_ink` read and write the cache and push writes back to the editor.

## Delivery hooks

```python
class DeliveryAdapter(Protocol):
    target: str                  # stable id, stored in the retry outbox
    events: tuple[str, ...]      # subset of ("ink", "approved")
    def send(self, event: dict) -> bool: ...   # True when delivered
```

`False` or an exception keeps the event in the outbox; the next watcher pass retries it. The built-in hooks are `ShellHook`, `WebhookHook`, `FileDropHook` and `PythonHook`; `docs/CONFIGURATION.md` lists their options.

A Python function is a hook without a class:

```toml
[[hooks]]
type = "python"
entry = "my_pkg.hooks:on_ink"   # or the name of an installed inkback.hooks entry point
```

```python
def on_ink(event: dict) -> bool:
    if event["event"] != "ink":
        return True
    create_ticket(title=f"{event['note']} r{event['round']}", body=event["prompt"])
    return True
```

Entry point form, in the hook package's `pyproject.toml`:

```toml
[project.entry-points."inkback.hooks"]
tracker = "my_pkg.hooks:on_ink"
```

## Python SDK

`import inkback` exposes `Context`, `watch_once`, `render`, `reply`, `reply_many`, `approve`, `edit_note` and `get_editor`. `Context(vault, config, editor)` carries the settings; without `config` it loads the same layers as the CLI (user file, nearest `inkback.toml` from the working directory upward, else the vault's, then the environment); every engine function takes `ctx=`. On `render`, `resolve`, `pending_rows` and `status`, `ctx` supplies the vault and editor; on `edit_note`, also the frontmatter map and the quiet window; on `watch_once`, `reply`, `reply_many` and `approve`, every setting. `examples/harnesses/python/custom_loop.py` drives the loop from a plain Python process.

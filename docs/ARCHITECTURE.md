# Architecture

inkback is a loop with three boundaries: an editor adapter on one side, delivery hooks on the other, and a state folder between passes. The engine in the middle owns rounds, debounce, rendering, re-anchoring, retries and approval.

```
 editor (Obsidian + Pencil Layer, or any adapter)
   |  read_document / read_ink / write_document / write_ink
   v
 watch_once ---- render ----> round folder: pages, anchored.json, note-snapshot.md, event.json
   |                                                      |
   |  hooks: shell | webhook | file | python              v
   +-------------------------------------------------> agent
                                                          |
 reply / reply_many / approve  <--------------------------+
   |  edit_note: insert callouts, re-anchor ink, atomic writes
   v
 editor
```

## Modules

| module | responsibility |
|---|---|
| `core.py` | Pencil Layer schema parsing (`parse_ink`), `hash_line` and `resolve_anchor` ported from the plugin, layout (Chromium measurement or the browserless estimate), PNG and SVG rendering, crops, `anchored.json`, queue and pending scan |
| `loop.py` | `watch_once`, rounds, `reply`, `reply_many`, `edit_note`, re-anchoring (`reanchor`, `line_map`), approval, delivery and the outbox, state, the agent prompt |
| `adapters/base.py` | `EditorAdapter` and `DeliveryAdapter` protocols, `FileSidecarAdapter` |
| `adapters/pencil_layer.py`, `markdown_sidecar.py` | built-in editors |
| `adapters/hooks.py` | shell, webhook (HMAC), file-drop and Python hooks; target strings for the outbox |
| `adapters/registry.py` | editor lookup: built-ins, `package.module:Class`, `inkback.editors` entry points |
| `config.py` | layered `inkback.toml` (`docs/CONFIGURATION.md`) |
| `rounds.py` | rounds on disk, `inspect` (read-only diagnosis of one note) and `replay` (re-send a stored event) |
| `mcp.py` | stdio MCP server (`docs/MCP.md`) |
| `scaffold.py`, `doctor.py`, `service.py` | `init`, `doctor`, `service` |
| `cli.py` | argument parsing; most commands also take `--json` |

The package imports only the standard library. Chromium is an optional external binary, found on the usual install paths or through `INKBACK_CHROME`.

## A round

1. **Detect.** Each pass lists ink candidates from the adapter and stats each sidecar. A changed size or modification time leads to a fingerprint of the ink with every line number removed, so a re-anchoring write (by inkback or the plugin) never counts as new ink.
2. **Debounce.** A new fingerprint starts a clock. The round starts once the sidecar has been quiet for `debounce_s` (default 15 s).
3. **Render.** The note and its ink are laid out to pages with 1-based line numbers in the gutter. Strokes whose padded bounding boxes touch are grouped into clusters; each cluster records the lines it covers, the words under it, highlighted text, and whether it holds strokes new in this round. Strokes from earlier rounds are drawn faded.
4. **Record.** The round folder `$INKBACK_STATE/rounds/<note key>/r<N>/` receives the pages, `anchored.json`, `note-snapshot.md` (the note exactly as rendered) and `event.json`. Frontmatter gets `review_status: routed` and `review_round: N`.
5. **Deliver.** The event goes to each target allowed by the note's route and the hook's `events`. A target that fails is queued in the outbox on its own; one that succeeded is never called again for that round.
6. **Answer.** `reply` maps each line number from `note-snapshot.md` to the current note, inserts the callout, and re-anchors the ink in the same edit.
7. **Approve.** `approve`, or the reviewer ticking the footer checkbox on any tracked note not yet approved, ticks the footer checkbox, sets `review_status: approved`, ticks the queue entry, and with `--archive-ink` moves the sidecar out of the vault.

Ink drawn after step 2 starts round N+1. Its event counts only strokes whose ids were not in round N.

## Anchoring

Pencil Layer anchors each stroke to a 0-based line and an FNV-1a hash of that line's trimmed text; some strokes also carry a character offset (`char`) or a highlighted range (`text`). When the plugin opens a note it accepts the saved line when the hash matches, else searches outward up to 200 lines for the hash, else clamps. A blank line has no distinctive hash and never searches.

Inserting a callout above a stroke shifts every line below it, so an edit made without the ink can land strokes on the wrong words. `edit_note`:

1. reads the note and the ink through the adapter;
2. computes the new text and a line map from a diff of old and new lines;
3. rewrites `anchor.line`, `char.line`, `text.endLine` and drawing-space anchors through the map; a hash changes only where a line was replaced in place, such as a ticked checkbox;
4. writes the note atomically, then writes the ink only if the sidecar's bytes are unchanged and it has been quiet for `debounce_s`, waiting up to `wait_s`;
5. resolves every anchor against the new text and reports `exact`, `moved`, `clamped` and `displaced` counts.

`displaced` counts strokes that would not resolve to the line the map expects. Non-zero makes `reply` exit 4. The port of `hash_line`, `resolve_anchor`, `parse_ink` and the SVG path functions is pinned to outputs of the plugin's own TypeScript in `tests/testdata/golden_model.json` and `golden_paths.json`.

## Concurrency

- `watch_once`, `reply` and `approve` hold an exclusive lock on `$INKBACK_STATE/lock` while they read and write `state.json`, so a watcher, an MCP server and CLI calls can run at the same time.
- Every file write is atomic: a temporary file in the same folder, then `os.replace`.
- inkback records the hash of each sidecar it writes and the ink fingerprint the write replaced (`own-writes.json`). A re-anchor can re-hash a stroke whose line was edited in place; when the stored bytes are inkback's own write of ink already routed, the watcher takes the new fingerprint as routed instead of starting a round.
- A sidecar that disappears keeps its routed fingerprint in state, so a file that sync removes and restores does not start a round.
- A sidecar the plugin wrote within `debounce_s` is not overwritten; the note edit still lands and the plugin's hash search keeps strokes on their words.

## State

`$INKBACK_STATE`, default `$XDG_STATE_HOME/inkback`, else `~/.local/state/inkback`:

| path | content |
|---|---|
| `state.json` | per-sidecar fingerprints and debounce clocks, per-note status, round and stroke ids, the outbox |
| `rounds/<note key>/r<N>/` | one folder per round |
| `log.jsonl` | one JSON line per engine event: `route`, `send-failed`, `delivered-late`, `dropped`, `approve`, `orphan`, `route-error` |
| `seen.json` | sidecar hashes marked seen by `inkback pending --mark-seen` |
| `own-writes.json` | per sidecar: hash of inkback's last write and the fingerprint it replaced |
| `archive/` | sidecars moved by `approve --archive-ink`, unless `[approve] archive_dir` is set |
| `lock` | the state lock |
| `OFF` | present: every pass is skipped |

`<note key>` is the note path slug plus six hex digits of its SHA-1, so two notes never share a folder.

## Retries

An undelivered event stays in the outbox under its target string and is retried from the next pass on, once per pass, without re-rendering; a late success marks the round `delivered` in state. A hook that raises counts as a failed delivery. After 40 attempts (about 10 minutes at the default interval) it is dropped and logged. Target strings are reversible: `https://...`, `file:<dir>`, `python:<module:function>`, `plugin:<name>`, or a shell command. A webhook's secret is looked up again from its `secret_env` at retry time and never written to state.

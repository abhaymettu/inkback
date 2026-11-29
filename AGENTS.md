# AGENTS.md

Instructions for a coding agent that answers inkback review rounds, wires inkback into a harness, or changes this repository.

inkback turns handwriting on a Markdown note into a numbered review round. A watcher waits until the ink is quiet, renders the note with its strokes to line-numbered pages, writes an anchored index of every stroke cluster with the words under it, and hands one event to your hooks. An agent answers with callouts under the inked lines. The reviewer inks again or ticks Approve. Ink lives in a sidecar file beside the note; each stroke is anchored to a line by `(line, hash)`.

## Invariants

1. **Never edit a note that has ink with a generic file tool.** Inserting or deleting a line moves every stroke below it. Write through `inkback reply`, `inkback approve`, the MCP tools, or `inkback.edit_note(vault, note, fn)` in Python. Each of these re-anchors every stroke in the same atomic write and reports `displaced` strokes (non-zero is exit 4).
2. **Line numbers come from the round.** The page gutter and `anchored.json` use 1-based numbers of the note as rendered for round N, saved as `note-snapshot.md` in the round folder. Pass `--round N` and inkback maps those numbers past callouts inserted since.
3. **Transcribe, then interpret.** Quote the handwriting verbatim first and keep your reading of it separate. Ask (a `question` callout) before acting on an ambiguous arrow or mark.
4. **Approve on the reviewer's signal only**: the word "go", the Approve checkbox, or an explicit instruction.
5. **The core has no runtime dependencies.** `pyproject.toml` keeps `dependencies = []`; Python 3.11+ standard library only.

## Round lifecycle

`review_status` in the note's frontmatter:

| State | Set by | Meaning |
|---|---|---|
| `waiting_for_ink` | `inkback queue` | listed on `Review/Review-Queue.md`, no round yet |
| `routed` | `inkback watch` | round N rendered and delivered; `review_round: N` |
| `answered` | `inkback reply` | callouts written for round N |
| `approved` | `inkback approve` or the checkbox | done; `--archive-ink` moves the sidecar out of the vault |

`review_owner` (frontmatter) names who answers. It wins over a `[[routes]]` owner in `inkback.toml`.

## Contracts

**Event** (`event.json` in the round folder, stdin of shell hooks, body of webhooks, argument of Python hooks):

```
event, id, vault, note, note_path, round, owner, editor, strokes, new_strokes, erased_strokes,
lines, highlighted, pngs, svgs, images, crops, new_clusters, anchored, render_error, round_dir, prompt
```

`event` is `ink` or `approved`. `id` is stable per round (`inkback:<note key>:r<N>`), so receivers can deduplicate retries. `prompt` is a complete instruction an agent can follow unmodified. Undelivered events stay in an outbox and are retried each pass.

**Shell hook environment**: `INKBACK_EVENT`, `INKBACK_EVENT_ID`, `INKBACK_NOTE` (absolute), `INKBACK_NOTE_REL`, `INKBACK_ROUND`, `INKBACK_ROUND_DIR`, `INKBACK_PROMPT`, `INKBACK_ANCHORED`, `INKBACK_IMAGES`, `INKBACK_PNGS`, `INKBACK_SVGS`, `INKBACK_OWNER`, `INKBACK_VAULT`. Exit 0 means delivered.

**Webhook**: JSON POST. With `secret_env` set, `X-Inkback-Signature-256: sha256=<hex HMAC-SHA256 of the body>`; `inkback.adapters.verify(secret, body, header)` checks it on the receiving side. Any 2xx means delivered.

**anchored.json**: pages, clusters, lines, words under each cluster, highlighted text, new-ink flags, crop bands. Field reference: `docs/SCHEMA.md`.

**Exit codes**: 0 success; 1 `watch --once` with errors, `doctor` with a failed check, `inspect` with a problem, or `replay` with a failed hook; 2 usage, config or review error; 3 `resolve` found no ink; 4 `reply` displaced a stroke.

**MCP** (`inkback mcp`, JSON-RPC 2.0, newline-delimited over stdio): tools `inkback_status`, `inkback_pending`, `inkback_queue`, `inkback_render`, `inkback_read_round`, `inkback_reply`, `inkback_approve`, `inkback_inspect`, `inkback_replay`, `inkback_watch_once`; resources `inkback://queue` and `inkback://round/{note}/{round}`. `inkback_read_round` and `inkback_render` return page images inline.

## Answering a round

```sh
inkback render "$INKBACK_NOTE" --json            # or read the event's images and anchored.json
inkback reply "$INKBACK_NOTE" --round "$INKBACK_ROUND" --after-line 9 --kind answer --body "2e-5 stays: ..."
inkback reply "$INKBACK_NOTE" --round "$INKBACK_ROUND" --batch-json replies.json   # several, one atomic edit
inkback reply "$INKBACK_NOTE" --round "$INKBACK_ROUND" --after-line 9 --body "..." --dry-run   # diff only
inkback approve "$INKBACK_NOTE" --archive-ink
```

Kinds: `answer`, `proposal`, `question`, `note`. One callout per inked line answered. `--batch-json` takes `[{"after_line": N, "kind": "...", "body": "..."}]`.

## Extension seams

| Seam | Where | Use it to |
|---|---|---|
| `EditorAdapter` protocol | `src/inkback/adapters/base.py` | read ink from another editor or sidecar format; `FileSidecarAdapter` is a base class for any "sidecar file per note" layout |
| editor entry point | `[project.entry-points."inkback.editors"]` | ship an adapter as a package; select with `editor = "name"` or `--editor pkg.module:Class` |
| hooks | `[[hooks]]` in `inkback.toml` | `shell`, `webhook` (HMAC, headers, timeout), `file` (drop `<event id>.json` into a queue folder), `python` (`pkg.module:fn` or an `inkback.hooks` entry point) |
| routes | `[[routes]] glob, owner, hooks` | send folders to different owners and hooks |
| prompt template | `[prompt] template` | rewrap the event prompt (`$default`, `$note`, `$round`, `$images`, `$anchored`, `$lines`, `$reply_cmd`, `$approve_cmd`) |
| callout template | `[reply] template` | change the reply block format; `callout` also takes `github` or `blockquote` |
| renderer | `watch_once(renderer=fn)` | replace rendering; `fn(rel, out_dir, vault, prior_strokes=None) -> dict` |
| Python SDK | `import inkback` | `Context`, `watch_once`, `render`, `reply`, `reply_many`, `approve`, `edit_note`, `get_editor` |

Configuration layers, lowest first: defaults, `~/.config/inkback/inkback.toml`, the project `inkback.toml`, `INKBACK_*` variables, command-line flags. `inkback config` prints the result and its sources; `inkback doctor` checks it.

## Recipes

**Driver and worker agents.** Give each note an owner (`inkback queue NOTE --owner research`, or a `[[routes]]` glob). Point one shell hook at a router that dispatches on `$INKBACK_OWNER`:

```sh
#!/bin/sh
case "$INKBACK_OWNER" in
  research) exec research-agent --prompt "$INKBACK_PROMPT" ;;
  *)        exec claude -p "$INKBACK_PROMPT" --allowedTools "Read,Bash(inkback:*)" ;;
esac
```

**Scheduled runs.** `inkback watch --once` from cron, or `inkback service --kind systemd|launchd -o FILE` for a unit that runs `inkback watch` continuously.

**Task trackers.** A `python` hook receives the event dict; return `False` to have it retried. A Linear, GitHub Issues, Notion, Slack or Discord integration is one HTTP call from that function, or a `webhook` hook pointed at the service's incoming URL.

**Queue workers.** A `file` hook drops `<event id>.json` into a folder; any process in any language drains it.

**Machines without a browser.** `[render] layout = "estimate"` lays text out without Chromium and writes SVG pages. Anchors and line numbers are identical; only page geometry is approximate.

**Harness setup.** `inkback init --harness claude-code` (also `cursor`, `vscode`, `gemini`, `opencode`; `codex`, `windsurf`, `zed` print their snippet). Templates for each harness: `examples/harnesses/`.

## Working on this repository

```sh
PYTHONPATH=src python3 -m unittest discover -s tests    # Chromium tests skip when no browser is found
ruff check src scripts tests
ty check src
```

- `src/inkback/core.py`: sidecar parsing, anchoring, layout, rendering, `anchored.json`. `resolve_anchor`, `hash_line`, `parse_ink` and the SVG path functions mirror the Pencil Layer plugin; `tests/testdata/golden_model.json` and `golden_paths.json` hold the plugin's own outputs, and those tests must stay exact.
- `src/inkback/loop.py`: watch, rounds, replies, re-anchoring, approval, delivery, state.
- `src/inkback/adapters/`: editor and hook adapters, registry. `config.py`: layered TOML. `mcp.py`: MCP server. `scaffold.py`, `doctor.py`: `init`, `doctor`.
- Leave `docs/demo.mp4` and `docs/demo.gif` alone unless replacing them with a better recording.

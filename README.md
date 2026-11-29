# inkback

Mark up your agent's plan on an iPad with Apple Pencil, and the agent answers right under each mark.

<p align="center">
  <img src="docs/demo.gif" alt="An ML training spec in Obsidian on an iPad. Pencil circles the learning rate, strikes out LoRA and highlights a contamination risk. After sync, agent replies appear under each marked line, and tapping Approve settles the final spec." width="800">
</p>

You write a plan in Markdown, open it in Obsidian on the iPad, and circle, strike and scribble on it with the
[Pencil Layer](https://github.com/standw7/pencil-layer) plugin. When the ink syncs back, `inkback` renders the note with
your strokes on it, hands that to Claude Code, Codex, OpenCode or any command you give it, and the agent writes its
answers as callouts under the lines you marked. Your strokes stay on the words you drew them on. Tick Approve when the
plan is right.

[Full video (MP4)](docs/demo.mp4)

## Setup

1. In Obsidian, install the Pencil Layer community plugin. If you use Obsidian Sync, turn on
   **Sync → All other file types** so the ink files (`Attachments/Ink/*.md.json`) reach your computer.
2. Install inkback (Python 3.11+, no dependencies) and point it at your vault:

   ```sh
   git clone https://github.com/abhaymettu/inkback.git && pip install ./inkback
   export INKBACK_VAULT=~/Notes
   ```

   Rendering uses Chrome or Chromium in headless mode. It finds the usual installs; set `INKBACK_CHROME` to use another.
3. Queue a note and start the watcher with a hook for your agent:

   ```sh
   inkback queue specs/run-04.md --owner claude-code
   inkback watch --on-ink examples/hooks/claude-code.sh
   ```

Now ink the note on the iPad. About 15 seconds after your last stroke, the round goes to the agent.

## What happens in a round

| Step | Who | What changes |
|---|---|---|
| Ink | you, on the iPad | Pencil Layer writes strokes to `Attachments/Ink/<note>.md.json`, each anchored to a line by a hash of its text |
| Route | `inkback watch` | waits for the ink to settle, stamps `review_status: routed` and `review_round: N`, renders line-numbered PNG pages plus an `anchored.json` that lists each cluster of strokes with the words under it, then calls your hooks |
| Reply | the agent | runs `inkback reply <note> --after-line N --body "..."` once per marked line; each call inserts a callout and rewrites the ink anchors so no stroke moves |
| Approve | you or the agent | tick `- [ ] Approve` in the note's footer, or run `inkback approve <note> --archive-ink` |

Ink again on the agent's callouts and the next round starts with only your new strokes counted as new.

## Hooks

`inkback watch` sends every event to each hook you give it.

```sh
inkback watch --on-ink examples/hooks/claude-code.sh   # claude -p "$INKBACK_PROMPT"
inkback watch --on-ink examples/hooks/codex.sh         # codex exec "$INKBACK_PROMPT"
inkback watch --on-ink examples/hooks/opencode.sh      # opencode run "$INKBACK_PROMPT"
inkback watch --webhook https://example.com/ink        # JSON POST
```

A shell hook gets the event as JSON on stdin and these variables: `INKBACK_EVENT` (`ink` or `approved`),
`INKBACK_NOTE`, `INKBACK_ROUND`, `INKBACK_PROMPT`, `INKBACK_PNGS`, `INKBACK_ANCHORED`, `INKBACK_OWNER`.
`INKBACK_PROMPT` is a complete instruction any agent can follow: which PNGs to read, what changed since the last
round and the exact `inkback reply` and `inkback approve` commands to run. Exit 0 means delivered. A failed hook or
webhook is retried on the next pass without re-rendering, and a hook that already succeeded is never called twice for
the same round. Every round also writes `event.json` into its round folder, so you can run without hooks and pick
events up yourself.

```json
{
  "event": "ink", "note": "specs/run-04.md", "round": 1, "owner": "claude-code",
  "strokes": 60, "new_strokes": 60, "lines": [9, 11, 16, 17],
  "highlighted": ["not been deduped against MATH-500"],
  "pngs": [".../r1/run-04.p1.png"], "anchored": ".../r1/run-04.anchored.json",
  "prompt": "New Apple Pencil ink on specs/run-04.md (round r1): ..."
}
```

`--once` runs a single pass for cron or a systemd or launchd timer. `--dry-run` reports what would route and touches
nothing. `touch ~/.local/state/inkback/OFF` pauses everything (state lives in `$INKBACK_STATE`, else
`$XDG_STATE_HOME/inkback`).

## Commands

| Command | Does |
|---|---|
| `inkback queue <note> [--owner NAME]` | stamps review frontmatter and lists the note on `Review/Review-Queue.md`; a file from outside the vault is copied in |
| `inkback watch` | the loop above |
| `inkback render <note>` | PNG pages with ink and line numbers, plus `anchored.json` |
| `inkback reply <note> --after-line N --body TEXT [--kind answer\|proposal\|question\|note] [--round N]` | one callout under line N; during a round, N is the PNG's line number even after earlier replies shifted the note |
| `inkback approve <note> [--archive-ink]` | ticks Approve, sets `review_status: approved`, optionally moves the ink out of the vault |
| `inkback pending` | notes with new or changed ink (read-only) |
| `inkback resolve <note>` | the note's sidecar path |
| `inkback status` | tracked notes, rounds and undelivered events |

## How strokes stay on their words

Pencil Layer anchors each stroke to a line number plus a hash of that line's text, and some strokes also to a
character offset or a highlighted text range. When the plugin opens a note, it looks for the hashed line near the
saved number. A callout inserted above a stroke shifts every line below it, and a blank line has no unique hash, so a
naive edit can drop ink onto the wrong line.

`inkback reply` diffs the note before and after the edit, maps every anchor line, character line and highlight end
line to its new position, and writes the sidecar back atomically. It refuses to touch a sidecar the plugin wrote in
the last few seconds, so it never overwrites ink you are still drawing. Each reply prints a check
(`ink check: 60 anchors, after edit exact 60, moved 0, clamped 0, displaced 0`). [docs/SCHEMA.md](docs/SCHEMA.md)
documents the sidecar format with line references into the plugin's source, and the tests pin the Python port to
golden values produced by the plugin's own TypeScript.

## Architecture

The engine (rounds, debounce, rendering, hooks, retries) talks to the editor only through an `EditorAdapter`, and to
your agent only through hooks. Both are small Python protocols in `inkback.adapters`:

- `pencil-layer` (default): Obsidian with the Pencil Layer plugin, ink in `Attachments/Ink/<note>.md.json`.
- `markdown-sidecar`: any Markdown file with a `<note>.ink.json` beside it, for a web canvas, a tablet app with an
  export step, or your own tool. The whole adapter is about 40 lines.
- Your own: subclass one, then pick it with `editor = "my_pkg.adapter:MyEditor"` in `inkback.toml` or publish it as
  an `inkback.editors` entry point.

Ink always crosses the boundary in the Pencil Layer v2 schema ([docs/SCHEMA.md](docs/SCHEMA.md)), so a new editor
converts its format in `read_ink` and `write_ink` and gets rendering and anchoring for free.

## Configuration

Every setting has a default, so a config file is optional. `inkback.toml` (or `.inkback.toml`) is found walking up
from the current folder or at the vault root, on top of `~/.config/inkback/inkback.toml`; `INKBACK_*` variables and
flags win over both. `inkback config` prints what is in effect.

```toml
vault = "~/Notes"
editor = "pencil-layer"

[watch]
debounce_s = 15
include = ["specs/**", "plans/**"]

[reply]
callout = "obsidian"   # or "github", "blockquote", or "template" with template = "callout.md"

[[hooks]]
name = "codex"
command = "codex exec \"$INKBACK_PROMPT\""

[[hooks]]
url = "https://example.com/ink"
secret_env = "INKBACK_WEBHOOK_SECRET"   # signs each POST: X-Inkback-Signature-256

[[routes]]
glob = "specs/**"
owner = "codex"
hooks = ["codex"]
```

Hooks can also be a folder (`dir = "outbox"`, one JSON file per event) or a Python function
(`entry = "my_pkg.hooks:on_ink"`, or an installed `inkback.hooks` entry point).

## Demo

`docs/demo.mp4` and the stills are rendered from `examples/vault`, a real note and a real Pencil Layer sidecar, by
`scripts/render_demo.py`: the replies come from `inkback reply` and the approval from `inkback approve`, with
handwriting from Hershey stroke fonts.

```sh
pip install '.[demo]' && playwright install chromium
python scripts/render_demo.py --out build/demo
```

## Tests

The tests run on plain Python and skip the render tests when no Chrome is found. The code is MIT licensed
([LICENSE](LICENSE)).

```sh
python -m unittest discover -s tests
```

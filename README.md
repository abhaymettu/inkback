# inkback

Handwritten review for agent-written Markdown: ink a note with Apple Pencil, and the agent answers in place, under each mark, without moving a stroke.

<p align="center">
  <img src="docs/demo.gif" alt="An ML training spec in Obsidian on an iPad. Pencil circles the learning rate, strikes out LoRA and highlights a contamination risk. After sync, agent replies appear under each marked line, and tapping Approve settles the final spec." width="800">
</p>

[Full video (MP4)](docs/demo.mp4)

A watcher waits until the ink on a note is quiet, renders the note with its strokes to line-numbered pages, indexes every cluster of strokes with the words under it, and hands one event to your agent. The agent replies with `inkback reply`, which inserts a callout under the marked line and re-anchors every stroke in the same atomic write. You ink again on the replies, or tick Approve.

## Quickstart

1. In Obsidian, install the [Pencil Layer](https://github.com/standw7/pencil-layer) plugin. With Obsidian Sync, enable **Sync → All other file types** so the ink files reach the computer that runs inkback.
2. Install (Python 3.11+, no dependencies) and set up a vault:

   ```sh
   pip install git+https://github.com/abhaymettu/inkback
   inkback --vault ~/Notes init --harness claude-code   # inkback.toml, plus the MCP entry in .mcp.json
   inkback doctor                                       # config, vault, ink files, renderer, hooks
   ```

3. Queue a note and start the watcher with a hook for your agent, or let the agent pull rounds over MCP:

   ```sh
   inkback queue specs/run-04.md --owner claude-code
   inkback watch --on-ink 'claude -p "$INKBACK_PROMPT" --allowedTools "Read,Bash(inkback:*)"'
   ```

About 15 seconds after the last stroke, the round goes to the agent. PNG pages need Chrome or Chromium; without one, inkback writes SVG pages from a text layout estimate.

## A base layer for your own setup

inkback is meant to be wired into whatever already runs your agents. Point your coding agent at [AGENTS.md](AGENTS.md) or [skills/inkback/SKILL.md](skills/inkback/SKILL.md) and ask it to connect inkback to a driver and worker lanes, a cron routine, a task tracker, a phone shortcut, or another editor. The seams:

| seam | what it takes |
|---|---|
| hooks | shell commands, signed webhooks, a drop folder, or Python functions, filtered per event and per folder |
| MCP | `inkback mcp`: status, pending ink, rounds with inline page images, replies and approval for any MCP client |
| editors | an `EditorAdapter` protocol; a new ink format converts to the Pencil Layer schema in two methods |
| config | one layered `inkback.toml`: debounce, globs, callout style, prompt and callout templates, routes, hooks |
| Python | `import inkback`: `watch_once`, `render`, `reply_many`, `approve`, `edit_note` |

## Commands

| command | does |
|---|---|
| `inkback init [--harness NAME]` | writes a commented `inkback.toml` into the current folder; registers the MCP server with Claude Code, Cursor, VS Code, Gemini CLI or OpenCode |
| `inkback doctor` | checks install, config, vault, ink files, renderer, state and hooks; exit 1 on a failure |
| `inkback queue <note> [--owner NAME]` | stamps review frontmatter and lists the note on `Review/Review-Queue.md` |
| `inkback watch [--once] [--on-ink CMD] [--webhook URL]` | turns settled ink into rounds and delivers them |
| `inkback render <note> [--format png\|svg\|both] [--crops]` | pages with ink and line numbers, plus `anchored.json` |
| `inkback reply <note> --round N --after-line L --body TEXT` | one callout under line L, every stroke kept on its words; `--batch-json` for several, `--dry-run` for the diff |
| `inkback approve <note> [--archive-ink]` | ticks Approve and sets `review_status: approved` |
| `inkback pending`, `status`, `resolve <note>` | new ink, tracked rounds and undelivered events, a note's ink file |
| `inkback inspect <note>` | one note's ink health, anchor check, rounds, outbox and hooks; exit 1 when it lists a problem |
| `inkback replay <note> [--round N] [--on-ink CMD]` | sends a stored round to hooks again, for testing an integration without a tablet |
| `inkback mcp` | MCP server on stdio |
| `inkback config` | effective settings and the files they came from |
| `inkback service --kind systemd\|launchd` | a unit that keeps `inkback watch` running |

`--vault`, `--config` and `--editor` go before the command; most commands take `--json`.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): modules, the steps of a round, anchoring, concurrency, state, retries
- [docs/CONFIGURATION.md](docs/CONFIGURATION.md): every `inkback.toml` key, environment variable and flag
- [docs/HARNESS-INTEGRATION.md](docs/HARNESS-INTEGRATION.md): Claude Code, Codex, OpenCode, Cursor, Gemini CLI, Aider, webhooks, custom loops
- [docs/MCP.md](docs/MCP.md): tools, resources and client configs
- [docs/CUSTOM-ADAPTERS.md](docs/CUSTOM-ADAPTERS.md): editor adapters and delivery hooks
- [docs/SCHEMA.md](docs/SCHEMA.md): the Pencil Layer sidecar format with line references into the plugin's source, render outputs, `anchored.json`

## Tests

```sh
PYTHONPATH=src python -m unittest discover -s tests
```

The suite needs no network. Render tests that need Chromium skip without it. The anchoring port is pinned to outputs of the Pencil Layer plugin's own TypeScript. CI runs the suite, a wheel install, `ruff` and `ty` on Linux and macOS for Python 3.11 to 3.13.

The demo video and stills are rendered from `examples/vault` by `scripts/render_demo.py`: the replies come from `inkback reply`, the approval from `inkback approve`, and the handwriting from Hershey stroke fonts. The code is MIT licensed ([LICENSE](LICENSE)).

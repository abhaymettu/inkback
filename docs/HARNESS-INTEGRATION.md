# Harness integration

inkback reaches an agent in one of three ways. Pick by who starts the work.

| mode | who starts | mechanism | use when |
|---|---|---|---|
| push | the watcher | a `[[hooks]]` entry runs once per settled round | the agent can run headless (`claude -p`, `codex exec`, `opencode run`, a script) |
| pull | the agent | `inkback mcp`, or the CLI (`inkback pending`, `inkback render`, `inkback reply`) | an interactive session asks for the latest round |
| embed | your code | `import inkback`, a `python` hook, or a `file` hook drained by a worker | a custom agent loop or a queue already exists |

All three converge on the same writes: `inkback reply` (or `inkback_reply`, or `inkback.reply_many`) and `inkback approve`. None of them edits the note with a generic file tool; see invariant 1 in `AGENTS.md`.

## Setup

```sh
inkback --vault ~/Notes init --harness claude-code     # writes ./inkback.toml and ./.mcp.json
inkback doctor                                          # checks config, vault, sidecars, Chromium, hooks
inkback watch                                           # push mode; or let the harness call inkback mcp
```

Run it in the folder the agent works in. `inkback.toml` records the vault, so later commands from that folder or below find it. `--harness` repeats. `claude-code`, `cursor`, `vscode`, `gemini` and `opencode` are written into the project; `codex`, `windsurf` and `zed` are printed for you to paste into the home-folder config.

## Per harness

Templates live in `examples/harnesses/<name>/`. Each hook script reads the `INKBACK_*` environment described in `docs/CONFIGURATION.md`.

| harness | push hook | pull config | notes |
|---|---|---|---|
| Claude Code | `claude -p "$INKBACK_PROMPT" --allowedTools "Read,Bash(inkback:*)"` | `.mcp.json` | `inkback.md` is a slash command that answers the newest round through the MCP tools |
| Codex CLI | `codex exec --full-auto "$INKBACK_PROMPT"` | `~/.codex/config.toml` | |
| OpenCode | `opencode run "$INKBACK_PROMPT"` | `opencode.json` | |
| Cursor | none (interactive) | `.cursor/mcp.json` | |
| Windsurf | none (interactive) | `~/.codeium/windsurf/mcp_config.json` | |
| Zed | none (interactive) | `~/.config/zed/settings.json` | |
| Gemini CLI | `gemini --yolo -p "$INKBACK_PROMPT"` | `.gemini/settings.json` | |
| Aider | writes `replies.json`, then `inkback reply --batch-json` applies it | none | aider edits files rather than running commands, so the note stays read-only to it |
| Python loop | `examples/harnesses/python/custom_loop.py` | none | `on_ink(event)` doubles as a `python` hook |
| Webhook | `examples/harnesses/webhook/inkback.toml` | none | `receiver.py` verifies the HMAC signature and forwards a summary |

A harness not listed works the same way when it can run a shell command with a prompt argument (push) or launch a stdio MCP server (pull).

## Push mode in detail

```toml
[[hooks]]
name = "agent"
command = "examples/harnesses/claude-code/hook.sh"
events = ["ink"]
timeout_s = 600
```

1. The watcher renders round N and writes `event.json` into the round folder.
2. Each matching hook gets the event; a shell hook gets it on stdin with `INKBACK_PROMPT` set.
3. `INKBACK_PROMPT` names the page images, the anchored index, what changed since round N-1, and the exact `inkback reply` and `inkback approve` commands. An agent can follow it unmodified; `[prompt] template` rewraps it.
4. Exit 0 marks the hook delivered for that round. A non-zero exit or a timeout leaves the event in the outbox, and the next pass retries it without re-rendering. A delivered hook is never called twice for the same round.

## Pull mode in detail

```sh
inkback pending --json                         # which notes have new ink
inkback render specs/run-04.md --json          # pages + anchored.json, without starting a round
inkback reply specs/run-04.md --round 1 --after-line 9 --body "..."
```

Over MCP the same sequence is `inkback_pending`, `inkback_read_round` (or `inkback_render`), `inkback_reply`, `inkback_approve`. `docs/MCP.md` lists arguments and results.

## Routing to several agents

Each note has an owner: frontmatter `review_owner` (set by `inkback queue NOTE --owner NAME`), else the first matching `[[routes]]` entry. The owner is in the event and in `INKBACK_OWNER`.

Two ways to split work:

- Routes with `hooks`: each folder goes to its own named hooks.

  ```toml
  [[routes]]
  glob = "research/**"
  owner = "research"
  hooks = ["research-agent"]
  ```

- One router hook that dispatches on `$INKBACK_OWNER`, shown in `AGENTS.md` under Recipes.

## Running continuously

| need | command |
|---|---|
| foreground loop | `inkback watch` |
| one pass from cron or a timer | `inkback watch --once` (exit 1 when a pass had errors) |
| systemd user unit | `inkback service --kind systemd -o ~/.config/systemd/user/inkback.service` |
| macOS LaunchAgent | `inkback service --kind launchd -o ~/Library/LaunchAgents/inkback.plist` |
| pause everything | `touch $INKBACK_STATE/OFF`; remove the file to resume |

## Testing an integration without a tablet

- `inkback watch --once --dry-run` reports what would route and writes nothing.
- `inkback replay <note> [--round N]` sends a stored round's `event.json` to the configured hooks again, or to `--on-ink CMD` / `--webhook URL` instead. The copy carries `"replay": true` and the original `id`. State and the outbox are not written.
- `inkback inspect <note>` prints the note's ink state, anchor check, rounds, outbox entries and the hooks its rounds go to, and exits 1 when something needs attention.
- A `file` hook (`dir = "outbox"`) captures each event as `<event id>.json` for inspection.
- `examples/hooks/log-event.sh` appends every event it receives to a log.
- `examples/vault` holds a real note and a real Pencil Layer sidecar. `inkback --vault examples/vault render specs/qwen3-8b-sft-r4.md` renders it.

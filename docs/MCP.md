# MCP server

`inkback mcp` is a Model Context Protocol server on stdin and stdout. It is part of the core package and has no dependencies.

## Transport

- JSON-RPC 2.0, one message per line (the MCP stdio transport). Stdout carries protocol messages only; diagnostics go to stderr.
- Protocol versions `2025-11-25`, `2025-06-18`, `2025-03-26` and `2024-11-05`. The server answers with the client's version when it is one of these, else the newest.
- Capabilities: `tools` and `resources`, both with `listChanged: false`. Also `ping` and `logging/setLevel`.
- Requests are handled in order, one at a time. The engine's file locks make it safe to run beside `inkback watch`.
- The vault and config come from the same layers as the CLI (`docs/CONFIGURATION.md`): `inkback --vault ~/Notes mcp`, or `INKBACK_VAULT` in the client's server entry.

## Tools

| tool | arguments | returns |
|---|---|---|
| `inkback_status` | none | tracked notes with status and round, queued notes, undelivered events, pause state |
| `inkback_pending` | `all` | notes whose ink is new or changed since last seen; `all` includes seen ink |
| `inkback_queue` | `note`, `owner`, `title` | stamps review frontmatter and lists the note on `Review/Review-Queue.md` |
| `inkback_render` | `note`, `format`, `layout`, `crops`, `images` | page images with line numbers and the `anchored.json` index; images inline unless `images` is false |
| `inkback_read_round` | `note`, `round`, `images` | the round's event, anchored index and page images; latest round when `round` is omitted |
| `inkback_reply` | `note`, `after_line` + `body` + `kind`, or `replies`; `round`, `author`, `summary`, `dry_run` | inserts callouts and re-anchors the ink in one atomic write; `dry_run` returns the diff and writes nothing |
| `inkback_approve` | `note`, `archive_ink`, `message`, `by` | ticks Approve, sets `review_status: approved`, ticks the queue entry, optionally archives the ink |
| `inkback_inspect` | `note` | one note's state, read-only: frontmatter, owner and route, ink health and stroke count, anchor check, rounds on disk, outbox entries, hooks, `problems` and `notes` |
| `inkback_replay` | `note`, `round`, `dry_run` | sends a stored round's `event.json` to the configured hooks again with `"replay": true`; state and outbox unchanged |
| `inkback_watch_once` | `dry_run` | one watcher pass; reports what routed |

`note` accepts a vault-relative path, an absolute path, or a path relative to the server's working directory. `after_line` is the 1-based number from the page gutter of the round; with `round` set, numbers are mapped past callouts inserted earlier in the same round. `kind` is `answer`, `proposal`, `question` or `note`. `replies` is an array of `{after_line, body, kind}`.

Every result has a text block with the JSON result; object results also carry it as `structuredContent`. A review error (missing note, invalid line) is a tool result with `isError: true` and a message starting `inkback:`. A reply that displaced a stroke is written, and its result also carries `isError: true`, an `inkback:` message first and the full result after it. A missing required argument or an unknown tool is a JSON-RPC error `-32602`.

### Images

PNG pages are `image` content blocks (`image/png`, base64). SVG pages are embedded `resource` blocks (`image/svg+xml`, text). A file over 8 MiB is replaced by a text block naming its path.

## Resources

| URI | content |
|---|---|
| `inkback://queue` | the same JSON as `inkback_status` |
| `inkback://round/{note}/{round}` | event and anchored index for one round; `{note}` is the URL-encoded vault-relative path |

`resources/list` lists the queue and the latest round of every tracked note. `resources/templates/list` returns the round template. An unknown URI is error `-32002`.

## Client configuration

`inkback init --harness NAME` writes the entry for `claude-code`, `cursor`, `vscode`, `gemini` and `opencode` into the project's config file, replacing only the `inkback` entry. For `codex`, `windsurf` and `zed`, whose configs live in the home folder, it prints the snippet. Templates: `examples/harnesses/`.

Claude Code, `.mcp.json`:

```json
{
  "mcpServers": {
    "inkback": {
      "type": "stdio",
      "command": "inkback",
      "args": ["mcp"],
      "env": { "INKBACK_VAULT": "${HOME}/Notes" }
    }
  }
}
```

Codex, `~/.codex/config.toml`:

```toml
[mcp_servers.inkback]
command = "inkback"
args = ["mcp"]
env = { INKBACK_VAULT = "/path/to/Notes" }
```

Cursor (`.cursor/mcp.json`), Windsurf (`~/.codeium/windsurf/mcp_config.json`) and Gemini CLI (`.gemini/settings.json`) use the same `mcpServers` shape as Claude Code. VS Code (`.vscode/mcp.json`) uses `servers`, OpenCode (`opencode.json`) uses `mcp` with `"type": "local"`, and Zed uses `context_servers`.

## Session sketch

```
-> {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"c","version":"0"}}}
<- {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{...},"serverInfo":{"name":"inkback",...}}}
-> {"jsonrpc":"2.0","method":"notifications/initialized"}
-> {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"inkback_read_round","arguments":{"note":"specs/run-04.md"}}}
<- {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{...}"},{"type":"image","mimeType":"image/png","data":"..."}],"structuredContent":{...}}}
-> {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"inkback_reply","arguments":{"note":"specs/run-04.md","round":1,"replies":[{"after_line":9,"body":"2e-5 stays."}]}}}
```

`tests/test_mcp.py` drives the server through real subprocess pipes: the handshake, tool listing, a full pending, read, reply and approve round, resources, malformed input and error codes.

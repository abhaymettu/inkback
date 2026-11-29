# Configuration

inkback reads one optional TOML file, `inkback.toml`, with the stdlib `tomllib`. Every key is optional; an absent file means the defaults below. `inkback init` writes a commented starter file, and `inkback config` prints the merged result, the files it read, and any warnings.

## Layers

Later layers override earlier ones, key by key:

1. built-in defaults
2. user file: `$XDG_CONFIG_HOME/inkback/inkback.toml`, else `~/.config/inkback/inkback.toml`
3. project file: `$INKBACK_CONFIG` if set, else the first `inkback.toml` or `.inkback.toml` found walking up from the current directory, else one at the vault root
4. `INKBACK_*` environment variables
5. command-line flags (`--vault`, `--editor`, and the per-command flags listed below)

`[[hooks]]` accumulate across files: the project file's hooks run after the user file's. Two entries with one `name` or one target (command, url, dir or entry), in one file or across files, are an error that names both. `[[routes]]` from the project file are tried before the user file's. Relative paths in a file resolve against that file's folder. An unknown key is a warning, printed by `inkback config` and `inkback doctor`; a wrong type, a negative number or an unknown enum value is an error that names the file (or the environment variable) and the key. `inkback.config.load(env=...)` takes the `INKBACK_*` settings from that mapping only; `INKBACK_CONFIG` and `XDG_CONFIG_HOME` come from it when present, else from the process environment.

## Keys

### Top level

| key | default | meaning |
|---|---|---|
| `vault` | `$INKBACK_VAULT`, else the current directory | root folder of the notes |
| `editor` | `"pencil-layer"` | editor adapter: `pencil-layer`, `markdown-sidecar`, an installed `inkback.editors` entry point name, or `package.module:Class` |

`editor` may also be a table:

```toml
[editor]
name = "markdown-sidecar"
options = { suffix = ".ink.json", note_ext = ".md" }
```

`options` is passed to the adapter's constructor as keyword arguments. Built-in options:

| adapter | option | default | meaning |
|---|---|---|---|
| `pencil-layer` | `ink_folder` | the plugin's `inkFolder` setting, else `Attachments/Ink` | folder holding `<note path>.json` sidecars |
| `markdown-sidecar` | `suffix` | `".ink.json"` | sidecar file name suffix, placed beside the note |
| `markdown-sidecar` | `note_ext` | `".md"` | note extension replaced by `suffix`; `watch`, `queue` and `approve` accept notes with this extension (queue links keep a non-`.md` extension) |

### `[watch]`

| key | default | meaning |
|---|---|---|
| `debounce_s` | `15` | seconds a sidecar must stay unchanged before a round starts; `reply` and `approve` also leave ink younger than this to the plugin |
| `interval_s` | `15` | seconds between watch passes; values below 0.1 run every 0.1 s |
| `include` | `[]` (all notes) | globs; when set, only matching notes are watched |
| `exclude` | `[]` | globs; matching notes are skipped |

Globs are vault-relative POSIX paths. `*` and `?` stay inside one folder; `**` crosses folders, and `**/` also matches zero folders.

### `[reply]`

| key | default | meaning |
|---|---|---|
| `callout` | `"obsidian"` | `obsidian` (`> [!type]`), `github` (`> [!NOTE]` alerts), `blockquote`, or `template` |
| `template` | none | path to a callout template; setting it implies `callout = "template"` |
| `wait_s` | `60` | seconds `reply` waits for fresh ink to settle before it edits the note |

A callout template is a `str.format` string. Placeholders:

| placeholder | value |
|---|---|
| `{type}` | Obsidian callout type for the reply kind |
| `{label}` | label for the kind (`Agent reply`, `Proposed edit`, `Agent question`, `Agent note`) |
| `{kind}` | `answer`, `proposal`, `question` or `note` |
| `{round}` | round number |
| `{author}` | `--author` value, or empty |
| `{by}` | ` from <author>`, or empty |
| `{body}` | reply body, unquoted |
| `{quoted_body}` | reply body, each line prefixed with `> ` |

Literal braces are written `{{` and `}}`. An unknown placeholder fails the reply with an error that names the template.

### `[prompt]`

| key | default | meaning |
|---|---|---|
| `template` | none | path to a `string.Template` file that rewraps the agent prompt sent in each event |

Variables: `$default` (the built-in prompt), `$note`, `$note_path`, `$round`, `$images`, `$pngs`, `$svgs`, `$anchored`, `$lines`, `$reply_cmd`, `$approve_cmd`, `$strokes`, `$new_strokes`, `$erased_strokes`. Unknown variables are left as written (`safe_substitute`).

### `[approve]`

| key | default | meaning |
|---|---|---|
| `text` | `"Approve and go forward"` | label of the footer checkbox; ticking it approves the note. A box matches when its label starts with `Approve` or with this text's first word, as a whole word |
| `archive_dir` | `$INKBACK_STATE/archive` | where `approve --archive-ink` moves a note's sidecar, as `<archive_dir>/<note key>/r<N>` |

### `[render]`

| key | default | meaning |
|---|---|---|
| `format` | `"auto"` | `png`, `svg`, `both`, or `auto` (PNG when Chromium is found, else SVG) |
| `layout` | `"auto"` | line geometry source: `chromium` (measured), `estimate` (text metrics, no browser), or `auto` |
| `crops` | `false` | also write one close-up image per ink cluster |

### `[frontmatter]`

Names of the review keys in note frontmatter, for vaults whose notes follow a fixed schema.

| key | default | meaning |
|---|---|---|
| `status` | `"review_status"` | key holding the review status |
| `round` | `"review_round"` | key holding the round number |
| `owner` | `"review_owner"` | key holding the owner label passed to hooks |
| `status_values` | none | table from a status (`waiting_for_ink`, `routed`, `answered`, `approved`) to the text stored for it |

```toml
[frontmatter]
status = "state"
round = "pass"
owner = "assignee"
status_values = { waiting_for_ink = "in-review", routed = "with-agent", answered = "replied", approved = "done" }
```

The engine works on the canonical names and translates at the note boundary. A key is renamed on its own line, so the line count and every ink anchor are unchanged. A note's own literal `review_status`, `review_round` or `review_owner` key is left as written. The three keys must differ and each status must map to its own text. Events, `inspect` output and the MCP tools report canonical names and statuses. A note's `review_owner` in the rest of this file means the configured `owner` key.

### `[[hooks]]`

Each table is one delivery target for round events. `type` selects the adapter; when it is omitted it is inferred from `url`, `dir`, `entry`, else `command`.

| key | applies to | meaning |
|---|---|---|
| `type` | all | `shell`, `webhook`, `file` or `python` |
| `name` | all | label referenced by `[[routes]].hooks` |
| `events` | all | subset of `["ink", "approved"]`; default both |
| `timeout_s` | shell, webhook | seconds, greater than 0; default 120 for shell, 30 for webhook |
| `command` | shell | run through the shell, event JSON on stdin, `INKBACK_*` variables set; exit 0 means delivered. A command starting `./` or `../` resolves against the config file's folder |
| `url` | webhook | `http://` or `https://` endpoint; receives the event as a JSON POST; 2xx means delivered |
| `secret_env` | webhook | name of the environment variable that holds the HMAC secret; the secret itself never appears in the file |
| `headers` | webhook | table of extra request headers |
| `dir` | file | folder that receives one JSON file per event, written atomically; the name is the event id with every run of characters outside `A-Z a-z 0-9 . _ -` replaced by `_` |
| `entry` | python | `package.module:function`, or the name of an installed `inkback.hooks` entry point; called with the event dict, and a return of `False` or an exception means not delivered |

Webhook requests carry `Content-Type: application/json`, `X-Inkback-Event`, `X-Inkback-Delivery` (event id) and `X-Inkback-Timestamp`. With a secret, `X-Inkback-Signature-256` is `sha256=` followed by the hex HMAC-SHA256 of the raw body; `inkback.adapters.hooks.verify(secret, body, header)` checks it in constant time. A failed delivery goes to the retry outbox under its target string, so retries survive a restart without writing a secret to disk.

Shell hooks receive `INKBACK_EVENT`, `INKBACK_EVENT_ID`, `INKBACK_NOTE` (absolute path), `INKBACK_NOTE_REL`, `INKBACK_ROUND`, `INKBACK_ROUND_DIR`, `INKBACK_PROMPT`, `INKBACK_ANCHORED`, `INKBACK_PNGS`, `INKBACK_SVGS`, `INKBACK_IMAGES`, `INKBACK_OWNER` and `INKBACK_VAULT`. `docs/SCHEMA.md` describes the event JSON.

### `[[routes]]`

| key | meaning |
|---|---|
| `glob` | vault-relative glob; the first matching route wins |
| `owner` | owner written into the event when the note's frontmatter has no `review_owner` |
| `hooks` | names of `[[hooks]]` entries this note's events go to; omitted means all |

Frontmatter `review_owner` always takes precedence over a route's `owner`.

## Environment variables

| variable | sets |
|---|---|
| `INKBACK_VAULT` | `vault` |
| `INKBACK_CONFIG` | project file path (must exist) |
| `INKBACK_EDITOR` | `editor`; `[editor] options` written for a different editor are dropped, as with `--editor` |
| `INKBACK_DEBOUNCE_S` | `watch.debounce_s` |
| `INKBACK_INTERVAL_S` | `watch.interval_s` |
| `INKBACK_WAIT_S` | `reply.wait_s` |
| `INKBACK_CALLOUT` | `reply.callout` (`obsidian`, `github` or `blockquote`) |
| `INKBACK_FORMAT` | `render.format` |
| `INKBACK_LAYOUT` | `render.layout` |
| `INKBACK_CROPS` | `render.crops` (`1`, `true`, `yes`, `on`) |
| `INKBACK_ON_INK` | one extra shell hook |
| `INKBACK_WEBHOOK` | one extra webhook |
| `INKBACK_WEBHOOK_SECRET` | HMAC secret for `INKBACK_WEBHOOK` |
| `INKBACK_STATE` | state folder (default `$XDG_STATE_HOME/inkback`, else `~/.local/state/inkback`) |
| `INKBACK_CHROME` | Chromium or Chrome binary used for measured layout and PNG pages |
| `INKBACK_CHROME_TIMEOUT_S` | seconds one Chromium call may run (default 120); a call past it is an error, and `layout = "auto"` then falls back to the estimate when no PNG is asked for |

## Command-line flags

| flag | command | sets |
|---|---|---|
| `--vault` | all | `vault` |
| `--config` | all | project file path |
| `--editor` | all | `editor` |
| `--interval` | `watch` | `watch.interval_s` |
| `--debounce-s` | `watch` | `watch.debounce_s` |
| `--on-ink`, `--webhook` | `watch` | extra hooks, repeatable |
| `--wait-s` | `reply` | `reply.wait_s` |
| `--format`, `--layout`, `--crops` | `render` | `render.*` |

## Example

```toml
vault = "."
editor = "pencil-layer"

[watch]
debounce_s = 20
exclude = ["Templates/**", "Archive/**"]

[reply]
callout = "github"

[render]
format = "both"
crops = true

[[hooks]]
name = "agent"
type = "shell"
command = "./on-ink.sh"
events = ["ink"]

[[hooks]]
name = "tracker"
type = "webhook"
url = "https://example.com/inkback"
secret_env = "INKBACK_WEBHOOK_SECRET"
headers = { "X-Team" = "docs" }

[[routes]]
glob = "research/**"
owner = "research-agent"
hooks = ["agent"]
```

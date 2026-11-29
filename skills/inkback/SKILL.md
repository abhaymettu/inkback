---
name: inkback
description: Answer an inkback review round (handwriting on a Markdown note) with callouts under the inked lines, or set inkback up in a project. Use when an event, prompt or hook mentions inkback, a round, anchored.json or a note with Apple Pencil ink, when asked to reply to or approve a reviewed note, or when asked to connect inkback to a harness, routine, tracker or editor.
---

# inkback

A reviewer writes on a Markdown note with a stylus. inkback renders the note with the ink to line-numbered pages, indexes every cluster of strokes with the words under it in `anchored.json`, and gives you one event per round. You answer in the note, under each inked line, through inkback only.

## Rules

- Write to the note only through `inkback reply`, `inkback approve` or the `inkback_*` MCP tools. A direct edit moves every stroke below the edit off its line.
- Use the round's line numbers (page gutter, `anchored.json`) and pass `--round N`. inkback maps them past callouts added since.
- Quote the handwriting verbatim before interpreting it. Ask with `--kind question` when a mark or arrow is ambiguous.
- Approve only when the reviewer writes "go", ticks Approve, or says so.
- When a round looks wrong (no event, strokes off their words, a hook that never fired), run `inkback inspect <note>` before changing anything; `inkback replay <note>` re-sends the round to hooks.

## Answer a round

1. Read the event: `$INKBACK_PROMPT`, or `event.json` in `$INKBACK_ROUND_DIR`, or MCP `inkback_read_round`.
2. Look at every page image (`images`) and close-up (`crops`). Read `anchored.json`: per cluster, `lines`, `words_under`, `highlighted_text`, `hints`, `position`, and `new` (ink added this round; earlier ink is drawn faded).
3. For each cluster, write down the transcription, then what it asks.
4. Reply, one callout per inked line:

```sh
inkback reply "$INKBACK_NOTE" --round "$INKBACK_ROUND" --after-line 9 --kind answer --body "Transcribed: \"1e-5?\". Keeping 2e-5: ..."
```

Several answers in one atomic edit:

```sh
echo '[{"after_line": 9, "kind": "answer", "body": "..."}, {"after_line": 17, "kind": "proposal", "body": "..."}]' \
  | inkback reply "$INKBACK_NOTE" --round "$INKBACK_ROUND" --batch-json -
```

Kinds: `answer` (a direct answer), `proposal` (a concrete edit you suggest), `question` (you need the reviewer), `note` (context). `--dry-run` prints the diff and writes nothing. Exit 4 means a stroke was displaced: report it.

5. When the reviewer approves: `inkback approve "$INKBACK_NOTE" [--archive-ink]`.

## Set inkback up

```sh
pip install git+https://github.com/abhaymettu/inkback
inkback init --harness claude-code      # or cursor, vscode, gemini, opencode; codex, windsurf, zed print a snippet
inkback doctor                          # every check ok or warn
inkback watch --on-ink 'claude -p "$INKBACK_PROMPT" --allowedTools "Read,Bash(inkback:*)"'
```

Routing to several agents, scheduled runs, trackers, queue folders, custom editors and the full event contract: `AGENTS.md` at the repository root. Configuration keys: `docs/CONFIGURATION.md`. `anchored.json` fields: `docs/SCHEMA.md`.

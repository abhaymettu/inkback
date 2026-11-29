#!/bin/sh
# inkback watch --on-ink examples/hooks/claude-code.sh
# Runs Claude Code headless on each ink round. The prompt tells it which PNGs to read
# and which `inkback reply` / `inkback approve` commands to run.
exec claude -p "$INKBACK_PROMPT" --allowedTools "Read,Bash(inkback:*)"

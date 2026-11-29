#!/bin/sh
# inkback.toml:  [[hooks]] command = "examples/harnesses/claude-code/hook.sh"
# Headless Claude Code per round. It reads the page PNGs and answers with `inkback reply`.
# With the MCP server registered (.mcp.json here), swap the allowed tools for "mcp__inkback__*".
exec claude -p "$INKBACK_PROMPT" --allowedTools "Read,Bash(inkback:*)"

#!/bin/sh
# inkback.toml:  [[hooks]] command = "examples/harnesses/codex/hook.sh"
# Codex CLI, non-interactive, allowed to run commands in the vault.
exec codex exec --full-auto "$INKBACK_PROMPT"

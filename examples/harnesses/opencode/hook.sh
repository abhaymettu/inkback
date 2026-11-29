#!/bin/sh
# inkback.toml:  [[hooks]] command = "examples/harnesses/opencode/hook.sh"
exec opencode run "$INKBACK_PROMPT"

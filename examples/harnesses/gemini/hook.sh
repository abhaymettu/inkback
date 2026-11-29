#!/bin/sh
# inkback.toml:  [[hooks]] command = "examples/harnesses/gemini/hook.sh"
# Gemini CLI, non-interactive. --yolo lets it run `inkback reply` without a confirmation prompt.
exec gemini --yolo -p "$INKBACK_PROMPT"

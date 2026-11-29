#!/bin/sh
# inkback watch --on-ink examples/hooks/log-event.sh
# The full event arrives as JSON on stdin; a non-zero exit puts it in the outbox for retry.
cat >> "${TMPDIR:-/tmp}/inkback-events.jsonl"
echo >> "${TMPDIR:-/tmp}/inkback-events.jsonl"

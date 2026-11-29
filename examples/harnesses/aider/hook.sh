#!/bin/sh
# inkback.toml:  [[hooks]] command = "examples/harnesses/aider/hook.sh"
# Aider edits files rather than running commands, so it writes its replies to a JSON file and inkback applies
# them in one atomic edit that keeps every stroke on its words. The note itself is read-only for aider.
set -e
out="$INKBACK_ROUND_DIR/replies.json"
reads=""
for img in $INKBACK_IMAGES; do reads="$reads --read $img"; done
# shellcheck disable=SC2086
aider --yes-always --no-auto-commits --no-git --read "$INKBACK_NOTE" --read "$INKBACK_ANCHORED" $reads "$out" \
  --message "$INKBACK_PROMPT

Do not edit the note. Instead write $out as a JSON list, one object per inked line you answer:
[{\"after_line\": 12, \"kind\": \"answer\", \"body\": \"...\"}]  (kind: answer, proposal, question or note)"
[ -s "$out" ] && exec inkback reply "$INKBACK_NOTE" --round "$INKBACK_ROUND" --batch-json "$out"

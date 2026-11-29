---
description: Answer the newest Apple Pencil review round on a note
argument-hint: [note path]
---
Answer the latest inkback round on $ARGUMENTS (if empty, call inkback_pending and take the first note with ink).

1. Call `inkback_read_round` for the note. Look at every page image and read the `anchored` index.
2. Transcribe each cluster of handwriting verbatim before you interpret it. Ask about an arrow you cannot place.
3. Reply once per inked line with `inkback_reply`, using `replies=[...]` for several lines at once. Line numbers
   come from the page gutter.
4. If the reviewer wrote "go" or ticked Approve, call `inkback_approve`.

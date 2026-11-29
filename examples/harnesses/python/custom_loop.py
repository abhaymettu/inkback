"""Drive inkback from your own Python agent loop (LangGraph, CrewAI, PydanticAI, or plain code).

    python examples/harnesses/python/custom_loop.py ~/Notes

Each pass turns settled ink into rounds; `answer` stands in for your model call. The same function also works as
a hook: `[[hooks]] entry = "custom_loop:on_ink"` with this folder on PYTHONPATH.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import inkback


def answer(event: dict, anchored: dict) -> list[dict]:
    """Your model goes here. Return one reply per inked line: {"after_line": N, "kind": "answer", "body": "..."}."""
    return [{"after_line": line, "kind": "question", "body": "Seen. What should change here?"} for line in event["lines"]]


def on_ink(event: dict) -> bool:
    if event.get("event") != "ink":
        return True
    anchored = json.loads(Path(event["anchored"]).read_text()) if event.get("anchored") else {}
    replies = answer(event, anchored)
    if replies:
        inkback.loop.reply_many(event["note"], replies, rnd=event["round"], vault=Path(event["vault"]))
    return True


def main(vault: Path) -> None:
    ctx = inkback.Context(vault)
    hook = inkback.PythonHook(on_ink)
    while True:
        inkback.watch_once(ctx=ctx, targets=[hook.target], sender=lambda target, event: hook.send(event))
        time.sleep(ctx.config.interval_s)


if __name__ == "__main__":
    main(Path(sys.argv[1]).expanduser())

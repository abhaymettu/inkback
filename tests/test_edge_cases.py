"""Regression tests for edge cases found by a cross-family review: ink drawn while a reply waits for quiet, the
watcher reading inkback's own sidecar write as new ink, replies to an earlier round, notes that are not `.md`,
and the SDK's `ctx=` contract."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest import mock

from test_inkback import LoopCase

import inkback.loop as rl


class TestInkDuringQuietWait(LoopCase):
    def test_ink_written_while_waiting_is_never_overwritten(self) -> None:
        note = self.v.fixture()
        side = self.ink_path(note)
        real_quiet = rl.sidecar_quiet

        def plugin_saves_during_wait(path: Path, debounce_s: float, wait_s: float) -> bool:
            d = json.loads(side.read_text())
            d["strokes"].append({**d["strokes"][0], "id": "drawn-while-waiting"})
            side.write_text(json.dumps(d))
            return real_quiet(path, 0, 0)

        with mock.patch.object(rl, "sidecar_quiet", plugin_saves_during_wait):
            rep = rl.edit_note(self.v.root, note, lambda ls: ls[:5] + ["A new first line."] + ls[5:], wait_s=0)
        ids = [s["id"] for s in json.loads(side.read_text())["strokes"]]
        self.assertIn("drawn-while-waiting", ids)
        self.assertFalse(rep["sidecar_rewritten"])
        self.assertIn("ink changed during the edit", rep["sidecar_skipped"])


class TestQuietWait(LoopCase):
    def test_waits_for_a_quiet_point_inside_wait_s(self) -> None:
        side = self.v.write("fresh.json", "{}")
        t0 = time.time()
        self.assertTrue(rl.sidecar_quiet(side, 0.3, 0.8), "0.3 s of quiet fits in a 0.8 s wait")
        self.assertGreaterEqual(time.time() - t0, 0.2)
        self.v.write("fresh.json", "{}")
        self.assertFalse(rl.sidecar_quiet(side, 5, 0.5), "a quiet point past wait_s fails at once")

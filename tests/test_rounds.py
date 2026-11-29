"""`inkback inspect` and `inkback replay`: read-only diagnosis of one note, and re-sending a stored round."""

from __future__ import annotations

import contextlib
import io
import json
import os

from test_inkback import HOOK, LR, ROOT, LoopCase, Sent, at
from test_mcp import MCP

import inkback.loop as rl
from inkback import cli, rounds


class TestInspect(LoopCase):
    def test_before_any_round(self) -> None:
        note = self.v.fixture()
        r = rounds.inspect(note, rl.Context(self.v.root))
        self.assertEqual((r["note"], r["note_exists"], r["ink"]["state"]), (note, True, "new"))
        self.assertGreater(r["ink"]["strokes"], 0)
        self.assertEqual(r["anchors"]["exact"], r["anchors"]["total"])
        self.assertEqual((r["rounds"], r["outbox"], r["problems"]), ([], [], []))
        self.assertIsNone(r["state"])

    def test_after_a_round_and_a_reply(self) -> None:
        sent, _ = self.routed()
        note = sent.calls[0][1]["note"]
        r = rounds.inspect(note, rl.Context(self.v.root))
        self.assertEqual(r["ink"]["state"], "routed")
        self.assertEqual([(x["round"], x["event"], x["images"]) for x in r["rounds"]], [(1, True, 1)])
        self.assertEqual(r["state"]["round"], 1)
        self.assertEqual(r["state"]["stroke_ids"], r["ink"]["strokes"], "ids are summarised as a count")
        self.assertEqual(r["frontmatter"]["review_status"], "routed")
        rl.reply(note, "ok", self.ln(note, LR), vault=self.v.root, wait_s=0)
        r = rounds.inspect(note, rl.Context(self.v.root))
        self.assertEqual(r["frontmatter"]["review_status"], "answered")
        self.assertEqual(r["anchors"]["clamped"], 0)

    def test_problems_are_named(self) -> None:
        sent, _ = self.routed(ok=False)  # the hook fails: the event waits in the outbox
        note = sent.calls[0][1]["note"]
        p = self.ink_path(note)
        d = json.loads(p.read_text())
        d["strokes"][0]["anchor"] = {"line": 3, "hash": "deadbeef"}  # a line that no longer exists anywhere
        p.write_text(json.dumps(d))
        (self.v.root / "inkback.toml").write_text('[watch]\nexclude = ["specs/**"]\n')
        r = rounds.inspect(note, rl.Context(self.v.root))
        text = " | ".join(r["problems"])
        self.assertIn("excluded", text)
        self.assertIn("1 stroke(s) clamped", text)
        self.assertIn("undelivered", text)
        self.assertEqual(r["ink"]["state"], "changed")
        self.assertEqual(len(r["outbox"]), 1)

    def test_malformed_ink_and_missing_note(self) -> None:
        note = self.v.fixture()
        self.ink_path(note).write_text("{nope")
        r = rounds.inspect(note, rl.Context(self.v.root))
        self.assertEqual(r["ink"]["state"], "malformed")
        self.assertIsNone(r["anchors"])
        self.assertIn("ink file is not valid JSON", r["problems"])
        gone = rounds.inspect("specs/none.md", rl.Context(self.v.root))
        self.assertFalse(gone["note_exists"])
        self.assertTrue(any("note not found" in p for p in gone["problems"]))

    def test_no_hooks_is_a_note_not_a_problem(self) -> None:
        note = self.v.fixture()
        r = rounds.inspect(note, rl.Context(self.v.root))
        self.assertEqual(r["hooks"], [])
        self.assertEqual(r["problems"], [])
        self.assertTrue(any("event.json" in n for n in r["notes"]))

    def test_cli_exit_codes(self) -> None:
        note = self.v.fixture()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--vault", str(self.v.root), "inspect", note, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["note"], note)
        self.ink_path(note).write_text("{nope")
        with contextlib.redirect_stdout(io.StringIO()) as text:
            self.assertEqual(cli.main(["--vault", str(self.v.root), "inspect", note]), 1)
        self.assertIn("problem  ink file is not valid JSON", text.getvalue())


class TestReplay(LoopCase):
    def test_replays_the_latest_round_to_the_routed_targets(self) -> None:
        sent, _ = self.routed()
        note = sent.calls[0][1]["note"]
        original = sent.calls[0][1]
        again = Sent()
        res = rounds.replay(note, ctx=rl.Context(self.v.root), targets=[HOOK], sender=again)
        self.assertEqual((res["round"], res["delivered"], res["failed"]), (1, [HOOK], []))
        ev = again.calls[0][1]
        self.assertTrue(ev["replay"])
        self.assertEqual(ev["id"], original["id"])
        self.assertEqual({k: v for k, v in ev.items() if k != "replay"}, original)

    def test_state_and_outbox_are_untouched(self) -> None:
        sent, _ = self.routed()
        note = sent.calls[0][1]["note"]
        before = rl.state_file().read_text()
        res = rounds.replay(note, 1, rl.Context(self.v.root), targets=[HOOK, "other"], sender=Sent([True, False]))
        self.assertEqual((res["delivered"], res["failed"]), ([HOOK], ["other"]))
        self.assertEqual(rl.state_file().read_text(), before)

    def test_dry_run_and_missing_rounds(self) -> None:
        sent, _ = self.routed()
        note = sent.calls[0][1]["note"]
        never = Sent()
        res = rounds.replay(note, ctx=rl.Context(self.v.root), targets=[HOOK], sender=never, dry_run=True)
        self.assertEqual((res["targets"], never.calls), ([HOOK], []))
        with self.assertRaises(LookupError):
            rounds.replay(note, 7, rl.Context(self.v.root), targets=[HOOK], sender=never)
        with self.assertRaises(LookupError):
            rounds.replay("specs/none.md", ctx=rl.Context(self.v.root), targets=[HOOK], sender=never)

    def test_default_targets_follow_routes(self) -> None:
        (self.v.root / "inkback.toml").write_text(
            '[[hooks]]\nname = "a"\ntype = "shell"\ncommand = "true"\n'
            '[[hooks]]\nname = "b"\ntype = "shell"\ncommand = "false"\n'
            '[[routes]]\nglob = "specs/**"\nhooks = ["a"]\n')
        sent, _ = self.routed(targets=["true", "false"])
        self.assertEqual([t for t, _ in sent.calls], ["true"], "the live round went to hook a only")
        note = sent.calls[0][1]["note"]
        res = rounds.replay(note, ctx=rl.Context(self.v.root), dry_run=True)
        self.assertEqual(res["targets"], ["true"], "the replay goes where the live round went")

    def test_cli_replay_runs_a_shell_hook(self) -> None:
        sent, _ = self.routed()
        note = sent.calls[0][1]["note"]
        got = self.v.tmp / "got.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["--vault", str(self.v.root), "replay", note, "--on-ink", f"cat > '{got}'"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(got.read_text())["replay"])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["--vault", str(self.v.root), "replay", note, "--on-ink", "false"]), 1)
        self.assertIn("FAILED", out.getvalue())


class TestOverMCP(LoopCase):
    def test_inspect_and_replay_tools(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        m = MCP(self.v.root, env)
        try:
            m.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
            r = m.tool("inkback_inspect", note=note)["structuredContent"]
            self.assertEqual([x["round"] for x in r["rounds"]], [1])
            rp = m.tool("inkback_replay", note=note, dry_run=True)["structuredContent"]
            self.assertEqual((rp["round"], rp["dry_run"]), (1, True))
            missing = m.tool("inkback_replay", note=note, round=5)
            self.assertTrue(missing["isError"])
            self.assertIn("no round r5", missing["content"][0]["text"])
        finally:
            self.assertEqual(m.close()[0], 0)

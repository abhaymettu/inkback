"""Regression tests for edge cases found by a cross-family review: ink drawn while a reply waits for quiet, the
watcher reading inkback's own sidecar write as new ink, replies to an earlier round, notes that are not `.md`,
and the SDK's `ctx=` contract."""

from __future__ import annotations

import inspect
import json
import os
import time
from pathlib import Path
from unittest import mock

from test_inkback import FIX_INK, FIX_MD, LR, RISK, LoopCase, Sent, VaultCase, at

import inkback
import inkback.core as pr
import inkback.loop as rl
from inkback import config as cf
from inkback import scaffold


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


class TestOwnWritesAreNotInk(LoopCase):
    def test_rehashed_anchor_on_a_replaced_line_is_not_a_new_round(self) -> None:
        note = self.v.fixture()
        self.add_stroke(note, "on-status", "review_status: waiting_for_ink")
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.assertEqual(self.watch(20, sent)["routed"][0]["round"], 1)
        before = ink.read_text()
        rep = rl.reply(note, "Noted.", self.ln(note), rnd=1, vault=self.v.root, wait_s=0)
        self.assertTrue(rep["check"]["sidecar_rewritten"])
        self.assertNotEqual(ink.read_text(), before, "the status line changed, so its stroke was re-hashed")
        self.set_mtime(ink, at(30))
        self.assertEqual(self.watch(40, sent)["routed"], [], "inkback's own rewrite is not new ink")
        self.assertEqual(self.watch(60, sent)["routed"], [])
        self.assertEqual(len(sent.calls), 1)

    def test_unrouted_ink_under_an_own_write_still_routes(self) -> None:
        note = self.v.fixture()
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        self.add_stroke(note, "fresh", RISK)  # drawn, not yet routed
        rl.reply(note, "Noted.", self.ln(note, LR), rnd=1, vault=self.v.root, wait_s=0, debounce_s=0)
        self.set_mtime(ink, at(30))
        self.watch(40, sent)
        self.assertEqual(self.watch(60, sent)["routed"][0]["round"], 2, "the new stroke still starts round 2")


class TestReplyToEarlierRound(LoopCase):
    def test_after_line_maps_through_that_rounds_snapshot(self) -> None:
        note = self.v.fixture()
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        r1 = (Path(rl.load_state()["notes"][note]["round_dir"]) / rl.SNAPSHOT).read_text().split("\n")
        rl.reply(note, "First answer.", r1.index(LR) + 1, rnd=1, vault=self.v.root, wait_s=0)
        self.add_stroke(note, "r2a", "  > First answer.")
        self.set_mtime(ink, at(70))
        self.watch(75, sent)
        self.assertEqual(self.watch(100, sent)["routed"][0]["round"], 2)
        n = r1.index(RISK) + 1
        res = rl.reply_many(note, [{"after_line": n, "body": "Late answer to round 1."}], rnd=1, vault=self.v.root,
                            wait_s=0)
        self.assertEqual(res["replies"][0]["mapped_from"], n, "round 1's PNG numbering was used")
        lines = self.lines(note)
        at_line = res["replies"][0]["inserted_at"]
        self.assertTrue(lines[at_line - 1].startswith("> [!"))
        self.assertGreater(at_line, lines.index(RISK) + 1, "the reply sits below the line it answers")


class TestNoteExtension(LoopCase):
    def test_markdown_sidecar_with_custom_note_ext_routes_queues_and_approves(self) -> None:
        note = "specs/plan.qmd"
        self.v.write(note, FIX_MD.read_text())
        self.v.write("specs/plan.ink.json", FIX_INK.read_text())
        ctx = rl.Context(self.v.root, cf.Config(editor="markdown-sidecar", editor_options={"note_ext": ".qmd"}))
        side = self.v.root / "specs/plan.ink.json"
        self.set_mtime(side, at(-60))
        q = pr.queue(note, None, self.v.root, note_exts=(".md", ".qmd"))
        self.assertIn("[[specs/plan.qmd|plan]]", (self.v.root / q["queue"]).read_text())
        self.assertEqual(rl.queued_notes(self.v.root), [note])
        sent = Sent()
        rl.watch_once(now=at(0), sender=sent, renderer=lambda *a, **k: {}, targets=["x"], ctx=ctx)
        res = rl.watch_once(now=at(20), sender=sent, renderer=lambda *a, **k: {}, targets=["x"], ctx=ctx)
        self.assertEqual([r["note"] for r in res["routed"]], [note])
        ap = rl.approve(note, ctx=ctx, wait_s=0)
        self.assertTrue(ap["queue_ticked"])

    def test_queue_still_rejects_a_non_note(self) -> None:
        self.v.write("specs/data.csv", "a,b\n")
        with self.assertRaises(pr.ReviewError):
            pr.queue("specs/data.csv", None, self.v.root)


class TestSDKContext(LoopCase):
    def test_every_documented_engine_function_takes_ctx(self) -> None:
        for name in ("watch_once", "render", "reply", "reply_many", "approve", "edit_note", "status", "resolve",
                     "pending_rows"):
            self.assertIn("ctx", inspect.signature(getattr(inkback, name)).parameters, name)

    def test_ctx_supplies_vault_and_editor(self) -> None:
        note = "specs/qwen3-8b-sft-r4.md"
        self.v.write(note, FIX_MD.read_text())
        self.v.write("specs/qwen3-8b-sft-r4.ink.json", FIX_INK.read_text())
        self.set_mtime(self.v.root / "specs/qwen3-8b-sft-r4.ink.json", at(-60))
        ctx = rl.Context(self.v.root, cf.Config(editor="markdown-sidecar"))
        self.assertEqual(inkback.resolve(note, ctx=ctx)["sidecar"], "specs/qwen3-8b-sft-r4.ink.json")
        self.assertEqual([r["note"] for r in inkback.pending_rows(ctx=ctx)], [note])
        rep = inkback.edit_note(self.v.root, note, lambda ls: ls[:5] + ["Added."] + ls[5:], ctx=ctx, wait_s=0)
        self.assertTrue(rep["sidecar_rewritten"])
        self.assertIn("notes", inkback.status(ctx=ctx))
        res = inkback.render(note, self.v.tmp / "out", ctx=ctx, fmt="svg", layout="estimate")
        self.assertTrue(res["svgs"])


class TestQuietWait(LoopCase):
    def test_waits_for_a_quiet_point_inside_wait_s(self) -> None:
        side = self.v.write("fresh.json", "{}")
        t0 = time.time()
        self.assertTrue(rl.sidecar_quiet(side, 0.3, 0.8), "0.3 s of quiet fits in a 0.8 s wait")
        self.assertGreaterEqual(time.time() - t0, 0.2)
        self.v.write("fresh.json", "{}")
        self.assertFalse(rl.sidecar_quiet(side, 5, 0.5), "a quiet point past wait_s fails at once")


class TestQueueUsesConfiguredEditor(LoopCase):
    def test_queue_keeps_markdown_sidecar_ink_anchored(self) -> None:
        note = "plain.md"
        self.v.write(note, f"# Plan\n\npara one\n\n{RISK}\n")
        ink = json.loads(FIX_INK.read_text())
        ink["strokes"] = [{"id": "s1", "tool": "pen", "color": "#0072B2", "size": 2, "style": "ball",
                           "anchor": {"line": 4, "hash": pr.hash_line(RISK)}, "xy": [100, 10, 30, 0]}]
        side = self.v.write("plain.ink.json", json.dumps(ink))
        self.set_mtime(side, at(-60))
        ctx = rl.Context(self.v.root, cf.Config(editor="markdown-sidecar"))
        pr.queue(note, None, self.v.root, editor=ctx.editor)
        lines = pr.split_lines((self.v.root / note).read_text())
        self.assertEqual(lines[0], "---")
        self.assertEqual(json.loads(side.read_text())["strokes"][0]["anchor"]["line"], lines.index(RISK))


class TestStateFollowsFrontmatter(LoopCase):
    def test_reply_to_round_1_keeps_state_on_round_2(self) -> None:
        note = self.v.fixture()
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        rl.reply(note, "First answer.", self.ln(note, LR), rnd=1, vault=self.v.root, wait_s=0)
        self.add_stroke(note, "r2a", "  > First answer.")
        self.set_mtime(ink, at(70))
        self.watch(75, sent)
        self.watch(100, sent)
        rl.reply(note, "Late answer.", self.ln(note), rnd=1, vault=self.v.root, wait_s=0)
        self.assertEqual(rl.load_state()["notes"][note]["round"], 2)

    def test_reply_after_approval_keeps_state_approved(self) -> None:
        note = self.v.fixture()
        rl.reply(note, "First answer.", self.ln(note), rnd=1, vault=self.v.root, wait_s=0)
        rl.approve(note, vault=self.v.root, wait_s=0)
        rl.reply(note, "A late note.", self.ln(note, LR), rnd=1, vault=self.v.root, wait_s=0)
        self.assertEqual(rl.fm_get(self.lines(note))["review_status"], "approved")
        self.assertEqual(rl.load_state()["notes"][note]["status"], "approved")


class TestTransientSidecar(LoopCase):
    def test_sidecar_that_disappears_and_returns_is_not_a_new_round(self) -> None:
        note = self.v.fixture()
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        held = ink.read_bytes()
        ink.unlink()
        self.watch(30, sent)
        ink.write_bytes(held)
        self.set_mtime(ink, at(35))
        self.watch(40, sent)
        self.assertEqual(self.watch(60, sent)["routed"], [])
        self.assertEqual(len(sent.calls), 1)


class TestWatchInterval(LoopCase):
    def test_sub_second_interval_is_honored(self) -> None:
        from inkback import cli

        slept: list[float] = []
        calls = {"n": 0}

        def once(*a: object, **k: object) -> dict:
            calls["n"] += 1
            if calls["n"] > 1:
                raise KeyboardInterrupt
            return {"off": False, "routed": [], "waiting": [], "approved": [], "retried": 0, "errors": []}

        self.v.fixture()
        with mock.patch.object(rl, "watch_once", once), mock.patch.object(cli.time, "sleep", slept.append):
            try:
                cli.main(["--vault", str(self.v.root), "watch", "--interval", "0.25", "--json"])
            except KeyboardInterrupt:
                pass
        self.assertEqual(slept, [0.25])


class TestChromeHang(LoopCase):
    """A Chrome that never exits (seen on a macOS CI runner with a full Chrome install) must not hang render or
    surface as a raw subprocess.TimeoutExpired."""

    def fake_chrome(self, body: str) -> Path:
        p = self.v.tmp / "fake-chrome"
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)
        return p

    def test_hung_measure_is_a_review_error_and_auto_falls_back_to_estimate(self) -> None:
        note = self.v.fixture()
        args_file = self.v.tmp / "args.txt"
        chrome = self.fake_chrome(f'echo "$@" > {args_file}\nsleep 30')
        env = {"INKBACK_CHROME": str(chrome), "INKBACK_CHROME_TIMEOUT_S": "1"}
        with mock.patch.dict("os.environ", env):
            with self.assertRaises(pr.ReviewError) as cm:
                pr.render(note, self.v.tmp / "o1", self.v.root, fmt="svg", layout="chromium")
            self.assertIn("did not finish", str(cm.exception))
            res = pr.render(note, self.v.tmp / "o2", self.v.root, fmt="svg", layout="auto")
        self.assertEqual(res["layout_engine"], "estimate")
        self.assertTrue(res["svgs"])
        args = args_file.read_text()
        self.assertIn("--user-data-dir=", args, "a throwaway profile keeps Chrome off the user's own profile")
        self.assertIn("--no-first-run", args)

    def test_timeout_error_carries_chrome_stderr(self) -> None:
        chrome = self.fake_chrome("echo GPU process is not usable >&2\nsleep 60")
        work = self.v.tmp / "work"
        work.mkdir()
        with mock.patch.dict("os.environ", {"INKBACK_CHROME_TIMEOUT_S": "1"}), self.assertRaises(pr.ReviewError) as cm:
            pr._run_chrome(str(chrome), [], work, "screenshot")
        self.assertIn("GPU process is not usable", str(cm.exception))

    def test_each_call_gets_its_own_profile(self) -> None:
        log = self.v.tmp / "profiles.txt"
        chrome = self.fake_chrome(f'for a in "$@"; do case "$a" in --user-data-dir=*) echo "$a" >> {log};; esac; done')
        work = self.v.tmp / "work"
        work.mkdir()
        for _ in range(2):
            pr._run_chrome(str(chrome), ["--dump-dom", "about:blank"], work, "test call")
        dirs = log.read_text().split()
        self.assertEqual(len(dirs), 2)
        self.assertNotEqual(dirs[0], dirs[1], "a Chrome still exiting must not own the next call's profile")

    def test_timeout_kills_chrome_helpers_too(self) -> None:
        pid_file = self.v.tmp / "helper.pid"
        out = self.v.tmp / "shot.png"
        chrome = self.fake_chrome(f"sleep 60 &\necho $! > {pid_file}\necho png > {out}\nsleep 60")
        work = self.v.tmp / "work"
        work.mkdir()
        with mock.patch.dict("os.environ", {"INKBACK_CHROME_TIMEOUT_S": "1"}):
            pr._run_chrome(str(chrome), [], work, "screenshot", done=lambda r: out.is_file())
        pid = int(pid_file.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(pid, 9)
            self.fail("a helper Chrome started survived the timeout and keeps the profile locked")


class TestHookConfigEdges(LoopCase):
    def test_two_hooks_with_one_name_or_target_is_an_error(self) -> None:
        cases = {
            "name": '[[hooks]]\nname = "a"\ncommand = "echo 1"\n[[hooks]]\nname = "a"\ncommand = "echo 2"\n',
            "target": '[[hooks]]\nurl = "https://x.test/h"\nevents = ["ink"]\n'
                      '[[hooks]]\nurl = "https://x.test/h"\nevents = ["approved"]\n',
        }
        for what, text in cases.items():
            with self.subTest(what):
                p = self.v.write("inkback.toml", text)
                with self.assertRaises(cf.ConfigError) as cm:
                    cf.load(path=p, env={})
                self.assertIn("hooks[1]", str(cm.exception))

    def test_same_hook_name_in_user_and_project_files_is_an_error(self) -> None:
        import os
        user = Path(os.environ["XDG_CONFIG_HOME"]) / "inkback" / "inkback.toml"
        user.parent.mkdir(parents=True, exist_ok=True)
        user.write_text('[[hooks]]\nname = "agent"\ncommand = "echo user"\n')
        p = self.v.write("inkback.toml", '[[hooks]]\nname = "agent"\ncommand = "echo project"\n')
        with self.assertRaises(cf.ConfigError) as cm:
            cf.load(path=p, env={})
        self.assertIn(str(user), str(cm.exception))

    def test_relative_hook_script_in_a_folder_with_spaces_runs(self) -> None:
        d = self.v.tmp / "my config dir"
        d.mkdir()
        out = self.v.tmp / "ran.txt"
        script = d / "hook.sh"
        script.write_text(f'#!/bin/sh\necho "$1 $INKBACK_EVENT" > "{out}"\n')
        script.chmod(0o755)
        p = d / "inkback.toml"
        p.write_text('[[hooks]]\nname = "s"\ncommand = "./hook.sh first"\n')
        c = cf.load(path=p, env={})
        from inkback.adapters.hooks import HookSet
        hs = HookSet.from_specs(c.hooks, env={})
        self.assertTrue(hs(hs.names["s"], {"event": "ink", "id": "x"}))
        self.assertEqual(out.read_text().strip(), "first ink")

    def test_spec_target_matches_the_adapter_target(self) -> None:
        from inkback.adapters.hooks import from_spec
        specs = [cf.HookSpec("shell", command="echo hi"), cf.HookSpec("webhook", url="https://x.test/h"),
                 cf.HookSpec("file", dir="/tmp/q"), cf.HookSpec("python", entry="pkg.mod:fn"),
                 cf.HookSpec("python", entry="named-plugin")]
        for s in specs:
            self.assertEqual(s.target, from_spec(s, env={}).target)

class TestSdkContextFindsProjectConfig(LoopCase):
    def test_context_reads_the_nearest_project_file_like_the_cli(self) -> None:
        import os
        proj = self.v.tmp / "proj" / "sub"
        proj.mkdir(parents=True)
        (self.v.tmp / "proj" / "inkback.toml").write_text("[watch]\ndebounce_s = 3\n")
        old = Path.cwd()
        os.chdir(proj)
        try:
            ctx = rl.Context(self.v.root)
        finally:
            os.chdir(old)
        self.assertEqual(ctx.config.debounce_s, 3.0)


class TestRenderSharedStem(LoopCase):
    """Two notes with one filename stem (a/plan.md, b/plan.md) must not delete or overwrite each other's renders."""

    def two_notes(self) -> tuple[str, str]:
        a = self.v.fixture("a/plan.md")
        b = self.v.fixture("b/plan.md")
        return a, b

    def test_shared_out_dir_keeps_both_notes(self) -> None:
        a, b = self.two_notes()
        out = self.v.tmp / "shared"
        ra = pr.render(a, out, self.v.root, fmt="svg", layout="estimate")
        rb = pr.render(b, out, self.v.root, fmt="svg", layout="estimate")
        for f in ra["svgs"]:
            self.assertTrue(Path(f).is_file(), f"{f} of a/plan.md was deleted by b/plan.md's render")
        self.assertNotEqual(ra["anchored"], rb["anchored"])
        self.assertEqual(json.loads(Path(ra["anchored"]).read_text())["note"], "a/plan.md")
        self.assertEqual(json.loads(Path(rb["anchored"]).read_text())["note"], "b/plan.md")

    def test_default_out_dir_differs_per_note(self) -> None:
        a, b = self.two_notes()
        ra = pr.render(a, None, self.v.root, fmt="svg", layout="estimate")
        rb = pr.render(b, None, self.v.root, fmt="svg", layout="estimate")
        self.assertNotEqual(ra["out"], rb["out"])

    def test_svg_only_pages_report_svg_pixel_size(self) -> None:
        note = self.v.fixture()
        res = pr.render(note, self.v.tmp / "o", self.v.root, fmt="svg", layout="estimate")
        page = json.loads(Path(res["anchored"]).read_text())["pages"][0]
        svg = Path(res["svgs"][0]).read_text()
        self.assertIn(f'width="{page["width_px"]}"', svg)


class TestDryRunDisplaced(LoopCase):
    def test_dry_run_counts_displaced_char_references_like_a_real_edit(self) -> None:
        from inkback.adapters.base import FileSidecarAdapter
        note = self.v.fixture()
        side = self.ink_path(note)
        d = json.loads(side.read_text())
        s = next(x for x in d["strokes"] if isinstance(x.get("anchor"), dict))
        al = int(s["anchor"]["line"])
        s["char"] = {"line": al + 2, "ch": 0}  # a reference two lines below the anchor
        side.write_text(json.dumps(d))
        real = FileSidecarAdapter.reanchor_ink

        def keeps_char_lines(self, old, new, data):  # an adapter that moves anchors only
            _, expected = real(self, old, new, data)
            return json.loads(json.dumps(data)), expected

        edit = lambda ls: ls[:al + 1] + ["An inserted line."] + ls[al + 1:]
        with mock.patch.object(FileSidecarAdapter, "reanchor_ink", keeps_char_lines):
            dry = rl.edit_note(self.v.root, note, edit, wait_s=0, debounce_s=0, dry_run=True)
            wet = rl.edit_note(self.v.root, note, edit, wait_s=0, debounce_s=0)
        self.assertGreater(wet["displaced"], 0)
        self.assertEqual(dry["displaced"], wet["displaced"])


class TestDeliveryFailures(LoopCase):
    def test_a_raising_hook_is_a_failed_delivery_queued_for_retry(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        calls: list[int] = []

        def sender(target: str, event: dict) -> bool:
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("network down")
            return True

        def watch(sec: float) -> dict:
            from test_inkback import fake_renderer
            return rl.watch_once(self.v.root, now=at(sec), sender=sender, renderer=fake_renderer, targets=["t"])

        watch(0)
        r = watch(20)
        self.assertEqual(r["errors"], [])
        self.assertEqual(len(r["routed"]), 1)
        self.assertEqual(len(rl.load_state()["outbox"]), 1)
        r2 = watch(40)  # the retry raises again: the watcher keeps going
        self.assertEqual(r2["retried"], 1)
        self.assertEqual(len(rl.load_state()["outbox"]), 1)
        watch(60)
        self.assertEqual(rl.load_state()["outbox"], [])
        self.assertTrue(rl.load_state()["notes"][note]["delivered"])

    def test_hookset_turns_an_adapter_exception_into_false(self) -> None:
        from inkback.adapters.hooks import HookSet

        class Boom:
            target = "boom"
            events = ("ink",)

            def send(self, event: dict) -> bool:
                raise RuntimeError("network down")

        self.assertFalse(HookSet([Boom()])("boom", {"event": "ink", "id": "x"}))


class TestApproveBox(LoopCase):
    def test_approve_text_ending_in_punctuation_matches_its_own_box(self) -> None:
        for text in ("Go!", "LGTM!", "Ship it."):
            with self.subTest(text):
                self.assertTrue(rl.checkbox_re(text).match(f"- [x] {text}"))
        self.assertFalse(rl.checkbox_re().match("- [x] Approved earlier"))

    def test_ticked_box_on_a_routed_note_approves(self) -> None:
        sent, _ = self.routed()
        note = "specs/qwen3-8b-sft-r4.md"
        p = self.v.root / note
        text = p.read_text()
        self.assertIn("- [ ] Approve", text)
        p.write_text(text.replace("- [ ] Approve", "- [x] Approve", 1))  # the reviewer ticks the box
        r = self.watch(60, sent)
        self.assertEqual([a["note"] for a in r["approved"]], [note], r)


class TestStrokeIdsMatchParseInk(LoopCase):
    def test_empty_and_duplicate_strokes_are_counted_like_the_render(self) -> None:
        d = json.loads(FIX_INK.read_text())
        good = d["strokes"][0]
        d["strokes"] = [good, {**good, "id": "empty", "points": []}, dict(good)]
        text = json.dumps(d)
        self.assertEqual(rl.stroke_ids(text), [s.id for s in pr.parse_ink(text).strokes])


class TestConcurrentWrites(LoopCase):
    def test_atomic_write_from_many_threads_never_fails(self) -> None:
        import threading
        target = self.v.tmp / "shared.txt"
        errors: list[BaseException] = []

        def work(k: int) -> None:
            try:
                for i in range(40):
                    rl.atomic_write(target, f"{k}:{i}\n")
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        ts = [threading.Thread(target=work, args=(k,)) for k in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual([f for f in target.parent.iterdir() if "inkback-tmp" in f.name], [])

    def test_own_writes_from_many_threads_are_all_kept(self) -> None:
        import threading
        files = []
        for k in range(12):
            f = self.v.tmp / f"side{k}.json"
            f.write_text(str(k))
            files.append(f)
        ts = [threading.Thread(target=rl.record_own_write, args=(f,)) for f in files]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        for f in files:
            self.assertIsNotNone(rl.own_write_sha(f), f.name)


class TestMcpReplyDisplaced(LoopCase):
    def test_displaced_reply_is_an_error_result(self) -> None:
        from inkback import mcp
        srv = mcp.Server(rl.Context(self.v.root))
        fake = {"note": "a.md", "check": {"displaced": 1, "sidecar_rewritten": True}, "inserted_at": [3]}
        with mock.patch.object(rl, "reply_many", return_value=fake):
            res = srv.call_tool({"name": "inkback_reply", "arguments": {"note": "a.md", "after_line": 2, "body": "x"}})
        self.assertTrue(res.get("isError"))
        self.assertIn("displaced", res["content"][0]["text"])


class TestDryRunFreshInk(LoopCase):
    def test_dry_run_with_fresh_ink_predicts_the_skip(self) -> None:
        note = self.v.fixture()
        side = self.ink_path(note)
        side.write_text(side.read_text())  # the plugin just saved
        edit = lambda ls: ls[:5] + ["A new line."] + ls[5:]
        dry = rl.edit_note(self.v.root, note, edit, wait_s=0, debounce_s=60, dry_run=True)
        wet = rl.edit_note(self.v.root, note, edit, wait_s=0, debounce_s=60)
        self.assertIn("sidecar_skipped", wet)
        self.assertIn("sidecar_skipped", dry)
        self.assertEqual(dry["displaced"], wet["displaced"])
        self.assertEqual(dry["after"], wet["after"])


class TestConfigTypes(LoopCase):
    def test_wrong_types_name_the_key(self) -> None:
        cases = {
            "editor": "editor = 123\n",
            "editor.options": '[editor]\nname = "pencil-layer"\noptions = "bad"\n',
            "hooks[0].name": '[[hooks]]\nname = 123\ncommand = "echo"\n',
            "hooks[0].secret_env": '[[hooks]]\nurl = "https://x.test/h"\nsecret_env = 123\n',
            "hooks[0].timeout_s": '[[hooks]]\ncommand = "echo"\ntimeout_s = 0\n',
            "routes[0].owner": '[[routes]]\nglob = "**"\nowner = 123\n',
        }
        for key, text in cases.items():
            with self.subTest(key):
                p = self.v.write("inkback.toml", text)
                with self.assertRaises(cf.ConfigError) as cm:
                    cf.load(path=p, env={})
                self.assertIn(key, str(cm.exception))

    def test_env_argument_is_the_whole_environment(self) -> None:
        p = self.v.write("elsewhere.toml", "[watch]\ndebounce_s = 4\n")
        self.assertEqual(cf.load(env={"INKBACK_CONFIG": str(p)}).debounce_s, 4.0)
        xdg = self.v.tmp / "xdg2"
        (xdg / "inkback").mkdir(parents=True)
        (xdg / "inkback" / "inkback.toml").write_text("[watch]\ninterval_s = 9\n")
        self.assertEqual(cf.load(env={"XDG_CONFIG_HOME": str(xdg)}).interval_s, 9.0)

    def test_negative_env_numbers_are_errors(self) -> None:
        for var in ("INKBACK_DEBOUNCE_S", "INKBACK_INTERVAL_S", "INKBACK_WAIT_S"):
            with self.subTest(var), self.assertRaises(cf.ConfigError):
                cf.load(vault=self.v.root, env={var: "-1"})

    def test_editor_override_drops_options_meant_for_another_editor(self) -> None:
        p = self.v.write("inkback.toml", '[editor]\nname = "markdown-sidecar"\noptions = {suffix = ".ink.json"}\n')
        self.assertEqual(cf.load(path=p, env={}).editor_options, {"suffix": ".ink.json"})
        c = cf.load(path=p, env={"INKBACK_EDITOR": "pencil-layer"})
        self.assertEqual((c.editor, c.editor_options), ("pencil-layer", {}))


class TestHiddenFolders(LoopCase):
    def test_ink_inside_dot_folders_is_not_a_candidate(self) -> None:
        from inkback.adapters.registry import get_editor
        ed = get_editor(self.v.root, "markdown-sidecar", {})
        for rel in ("a.md", ".trash/b.md", ".obsidian/c.md"):
            self.v.write(rel, "# x\n")
            self.v.write(rel[:-3] + ed.suffix, json.dumps({"strokes": []}))
        self.assertEqual([c.note for c in ed.list_ink_candidates()], ["a.md"])


class TestChromeStallsAfterWriting(LoopCase):
    def test_output_written_before_a_stall_is_kept(self) -> None:
        out = self.v.tmp / "shot.png"
        chrome = self.v.tmp / "stall-chrome"
        args_file = self.v.tmp / "stall-args.txt"
        chrome.write_text(f'#!/bin/sh\necho "$@" > "{args_file}"\nprintf png > "{out}"\nsleep 30\n')
        chrome.chmod(0o755)
        with mock.patch.dict("os.environ", {"INKBACK_CHROME_TIMEOUT_S": "1"}):
            t0 = time.time()
            pr._run_chrome(str(chrome), [f"--screenshot={out}"], self.v.tmp, "screenshot", done=lambda r: out.is_file())
            self.assertLess(time.time() - t0, 10)
            out.unlink()
            with self.assertRaises(pr.ReviewError):
                pr._run_chrome(str(chrome), [], self.v.tmp, "screenshot", done=lambda r: False)
        args = args_file.read_text()
        self.assertIn("--use-mock-keychain", args, "a fresh profile on macOS must not wait on the keychain")
        self.assertIn("--password-store=basic", args)


class TestInterruptedWritesKeepFiles(VaultCase):
    """A crash between truncate and the last byte must never leave a half-written queue note, harness config,
    or inkback.toml: each goes through a temp file and os.replace, and a failed replace leaves no temp behind."""

    def _failing_replace(self, name: str):  # noqa: ANN202
        real = os.replace

        def replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            if Path(dst).name == name:
                raise OSError("disk full")
            real(src, dst)

        return mock.patch("os.replace", replace)

    def _no_temp_left(self, folder: Path) -> None:
        self.assertEqual([p.name for p in folder.iterdir() if p.name.endswith(".inkback-tmp")], [])

    def test_queue_note_survives_a_failed_write(self) -> None:
        self.v.write("a.md", "# A\n\nbody\n")
        pr.queue("a.md", vault=self.v.root)
        qp = self.v.root / pr.REVIEW_DIR / pr.QUEUE_NOTE
        before = qp.read_text()
        self.v.write("b.md", "# B\n\nbody\n")
        with self._failing_replace(pr.QUEUE_NOTE), self.assertRaises(OSError):
            pr.queue("b.md", vault=self.v.root)
        self.assertEqual(qp.read_text(), before)
        self._no_temp_left(qp.parent)

    def test_harness_config_survives_a_failed_write(self) -> None:
        mcp = self.v.root / ".mcp.json"
        mcp.write_text('{"mcpServers": {"other": {"command": "x"}}}\n')
        with self._failing_replace(".mcp.json"), self.assertRaises(OSError):
            scaffold.register("claude-code", self.v.root, self.v.root, ["inkback", "mcp"])
        self.assertEqual(json.loads(mcp.read_text()), {"mcpServers": {"other": {"command": "x"}}})
        self._no_temp_left(self.v.root)

    def test_inkback_toml_survives_a_failed_forced_write(self) -> None:
        scaffold.init(self.v.root, self.v.root)
        cfg = self.v.root / "inkback.toml"
        before = cfg.read_text()
        with self._failing_replace("inkback.toml"), self.assertRaises(OSError):
            scaffold.init(self.v.root, self.v.root, "markdown-sidecar", force=True)
        self.assertEqual(cfg.read_text(), before)
        self._no_temp_left(self.v.root)

"""Adapters, config layering, hooks and the public SDK."""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import unittest
from pathlib import Path

from test_inkback import FIX_INK, FIX_MD, HOOK, LR, LoopCase, Sent, at, fake_renderer

import inkback
import inkback.core as pr
import inkback.loop as rl
from inkback import cli
from inkback import config as cf
from inkback.adapters import (
    EditorAdapter,
    FileDropHook,
    HookSet,
    MarkdownSidecarAdapter,
    PencilLayerAdapter,
    PythonHook,
    WebhookHook,
    get_editor,
    sign,
    verify,
)

NOTE = "specs/qwen3-8b-sft-r4.md"
CAPTURED: list[dict] = []


def capture_hook(event: dict) -> bool:
    CAPTURED.append(event)
    return True


def two_passes(ctx: rl.Context, sent: Sent | None = None) -> dict:
    """First sight starts the debounce clock, the second pass routes."""
    sent = sent or Sent()
    rl.watch_once(now=at(0), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
    return rl.watch_once(now=at(30), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)


class Shout(MarkdownSidecarAdapter):
    """A custom editor loaded by `module:Class`: ink lives in `<note stem>.shout.json`."""

    name = "shout"

    def __init__(self, vault: Path, **options) -> None:
        super().__init__(vault, suffix=".shout.json", **options)


class TestConfig(LoopCase):
    def write_cfg(self, text: str, name: str = "inkback.toml") -> Path:
        return self.v.write(name, text)

    def test_defaults_without_any_file(self) -> None:
        c = cf.load(vault=self.v.root, env={})
        self.assertEqual((c.editor, c.debounce_s, c.callout, c.render_format), ("pencil-layer", 15.0, "obsidian", "auto"))
        self.assertEqual(c.sources, ())

    def test_layers_file_then_env_then_flag(self) -> None:
        user = Path(os.environ["XDG_CONFIG_HOME"]) / "inkback" / "inkback.toml"
        user.parent.mkdir(parents=True)
        user.write_text('[watch]\ndebounce_s = 5\ninterval_s = 7\n[reply]\ncallout = "github"\n')
        self.write_cfg('[watch]\ndebounce_s = 9\n[approve]\ntext = "Ship it"\n')
        c = cf.load(vault=self.v.root, env={})
        self.assertEqual((c.debounce_s, c.interval_s, c.callout, c.approve_text), (9.0, 7.0, "github", "Ship it"))
        self.assertEqual(len(c.sources), 2)
        c2 = cf.load(vault=self.v.root, env={"INKBACK_DEBOUNCE_S": "2", "INKBACK_CALLOUT": "blockquote"})
        self.assertEqual((c2.debounce_s, c2.callout), (2.0, "blockquote"))
        code, out = self.cli("--config", str(self.v.root / "inkback.toml"), "config", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["debounce_s"], 9.0)

    def cli(self, *args: str) -> tuple[int, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            code = cli.main(["--vault", str(self.v.root), *args])
        return code, buf.getvalue() + err.getvalue()

    def test_project_file_found_walking_up_and_vault_relative_to_it(self) -> None:
        self.write_cfg('vault = "."\neditor = "markdown-sidecar"\n', ".inkback.toml")
        sub = self.v.root / "a" / "b"
        sub.mkdir(parents=True)
        c = cf.load(start=sub, env={})
        assert c.vault is not None
        self.assertEqual(c.vault.resolve(), self.v.root.resolve())  # macOS: /var is a link to /private/var
        self.assertEqual(c.editor, "markdown-sidecar")

    def test_bad_values_fail_with_file_and_key(self) -> None:
        for text, needle in (('[watch]\ndebounce_s = "soon"\n', "watch.debounce_s"),
                             ('[reply]\ncallout = "comic"\n', "reply.callout"),
                             ('[[hooks]]\ntype = "webhook"\nurl = "ftp://x"\n', "http"),
                             ('[[hooks]]\ntype = "carrier-pigeon"\ncommand = "x"\n', "type must be"),
                             ('[[routes]]\nowner = "x"\n', "glob"),
                             ("this is = = not toml", "not valid TOML")):
            p = self.write_cfg(text)
            with self.assertRaises(cf.ConfigError) as cm:
                cf.load(path=p, env={})
            self.assertIn(needle, str(cm.exception))
            self.assertIsInstance(cm.exception, pr.ReviewError)

    def test_unknown_keys_warn_not_fail(self) -> None:
        p = self.write_cfg('colour = "red"\n[watch]\ndebounse_s = 3\n')
        c = cf.load(path=p, env={})
        self.assertEqual(len(c.warnings), 2)
        self.assertIn("debounse_s", c.warnings[1])

    def test_glob_match(self) -> None:
        for pat, path, want in (("specs/**", "specs/a/b.md", True), ("specs/*", "specs/a/b.md", False),
                                ("**/*.md", "x.md", True), ("**/*.md", "a/b/x.md", True), ("*.md", "a/x.md", False),
                                ("Archive/**", "Archive/old.md", True), ("plan-?.md", "plan-1.md", True)):
            self.assertEqual(cf.glob_match(pat, path), want, (pat, path))

    def test_hooks_and_routes_parse(self) -> None:
        p = self.write_cfg(
            '[[hooks]]\nname = "codex"\ncommand = "./hooks/codex.sh"\nevents = ["ink"]\n'
            '[[hooks]]\nurl = "https://example.com/x"\nsecret_env = "SECRET"\nheaders = { X-Team = "plans" }\n'
            '[[hooks]]\ndir = "outbox"\n[[routes]]\nglob = "specs/**"\nowner = "codex"\nhooks = ["codex"]\n')
        c = cf.load(path=p, env={})
        self.assertEqual([h.type for h in c.hooks], ["shell", "webhook", "file"])
        self.assertEqual(c.hooks[0].command, str(self.v.root / "hooks/codex.sh"))
        self.assertEqual(c.hooks[2].dir, str(self.v.root / "outbox"))
        r = c.route_for("specs/run.md")
        assert r is not None
        self.assertEqual((r.owner, r.hooks), ("codex", ("codex",)))
        self.assertIsNone(c.route_for("notes/run.md"))


class TestEditors(LoopCase):
    def test_builtins_implement_the_protocol(self) -> None:
        for name in ("pencil-layer", "markdown-sidecar", f"{__name__}:Shout"):
            ed = get_editor(self.v.root, name)
            self.assertIsInstance(ed, EditorAdapter)
        self.assertIn("markdown-sidecar", inkback.adapters.editor_names())
        with self.assertRaises(LookupError):
            get_editor(self.v.root, "no-such-editor")

    def test_pencil_layer_mapping_round_trips(self) -> None:
        ed = PencilLayerAdapter(self.v.root)
        side = ed.resolve_sidecar("Plans/Week 3.md")
        self.assertEqual(side, self.v.root / "Attachments/Ink/Plans/Week 3.md.json")
        self.assertEqual(ed.note_for_sidecar(side), "Plans/Week 3.md")
        self.assertEqual(PencilLayerAdapter(self.v.root, ink_folder="Ink").folder, "Ink")

    def test_markdown_sidecar_mapping_and_listing(self) -> None:
        ed = MarkdownSidecarAdapter(self.v.root)
        self.assertEqual(ed.resolve_sidecar("plans/week-3.md"), self.v.root / "plans/week-3.ink.json")
        self.v.write("plans/week-3.md", "# hi\n")
        self.v.write("plans/week-3.ink.json", '{"version":2,"strokes":[]}')
        self.v.write("plans/.hidden.ink.json", "{}")
        self.v.write("Attachments/Ink/plans/week-3.md.json", "{}")
        self.assertEqual([(c.note, c.key) for c in ed.list_ink_candidates()], [("plans/week-3.md", "plans/week-3.ink.json")])

    def run_loop(self, editor: str, side_rel: str) -> None:
        self.v.write(NOTE, FIX_MD.read_text())
        self.v.write(side_rel, FIX_INK.read_text())
        ctx = rl.Context(self.v.root, cf.Config(editor=editor))
        side = self.v.root / side_rel
        os.utime(side, (at(-60).timestamp(), at(-60).timestamp()))
        sent = Sent()
        rl.watch_once(now=at(0), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        res = rl.watch_once(now=at(20), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        self.assertEqual(len(res["routed"]), 1, res)
        ev = sent.calls[0][1]
        self.assertEqual((ev["note"], ev["editor"], ev["round"]), (NOTE, ctx.editor.name, 1))
        lines = (self.v.root / NOTE).read_text().split("\n")
        rep = rl.reply(NOTE, "2e-5 is fine for r=32.", lines.index(LR) + 1, ctx=ctx, wait_s=0)
        self.assertEqual(rep["check"]["displaced"], 0)
        self.assertTrue(rep["check"]["sidecar_rewritten"])
        self.assertEqual(rep["check"]["after"]["exact"], rep["check"]["anchors"])
        ap = rl.approve(NOTE, archive_ink=True, ctx=ctx, wait_s=0)
        self.assertFalse(side.exists())
        self.assertTrue(Path(ap["archived"]).is_file())

    def test_full_loop_on_markdown_sidecar(self) -> None:
        self.run_loop("markdown-sidecar", "specs/qwen3-8b-sft-r4.ink.json")

    def test_full_loop_on_custom_editor_by_module_path(self) -> None:
        self.run_loop(f"{__name__}:Shout", "specs/qwen3-8b-sft-r4.shout.json")

    def test_include_exclude_filters_notes(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        ctx = rl.Context(self.v.root, cf.Config(exclude=("specs/**",)))
        self.assertEqual(two_passes(ctx)["routed"], [])
        ctx = rl.Context(self.v.root, cf.Config(include=("specs/**",)))
        self.assertEqual(len(two_passes(ctx)["routed"]), 1)


class TestReplyStyles(LoopCase):
    def reply_with(self, **cfg) -> list[str]:
        note = self.v.fixture()
        ctx = rl.Context(self.v.root, cf.Config(**cfg))
        rl.reply(note, "line one\nline two", self.ln(note), kind="question", author="codex", ctx=ctx, wait_s=0)
        return self.lines(note)

    def test_github_alerts(self) -> None:
        lines = self.reply_with(callout="github")
        i = lines.index("> [!IMPORTANT]")
        self.assertEqual(lines[i + 1: i + 4], ["> **Agent question (r1)** from codex", "> line one", "> line two"])

    def test_blockquote(self) -> None:
        lines = self.reply_with(callout="blockquote")
        self.assertIn("> **Agent question (r1)** from codex", lines)

    def test_template_file(self) -> None:
        tpl = self.v.write("callout.md", "> [!{type}]- {label} r{round}{by}\n{quoted_body}\n")
        lines = self.reply_with(callout="template", callout_template=str(tpl))
        i = lines.index("> [!question]- Agent question r1 from codex")
        self.assertEqual(lines[i + 1: i + 3], ["> line one", "> line two"])

    def test_custom_approve_text_ticks_by_checkbox(self) -> None:
        note = "plans/p.md"
        self.v.write(note, "# Plan\n\nStep one.\n")
        ctx = rl.Context(self.v.root, cf.Config(approve_text="Ship it"))
        rl.reply(note, "ok", 3, ctx=ctx, wait_s=0)
        text = (self.v.root / note).read_text()
        self.assertTrue(text.endswith("- [ ] Ship it\n"))
        (self.v.root / note).write_text(text.replace("- [ ] Ship it", "- [x] Ship it"))
        st = rl.load_state()
        st["notes"][note] = {"status": "answered", "round": 1}
        rl.save_state(st)
        res = rl.watch_once(now=at(30), sender=Sent(), renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        self.assertEqual([r["note"] for r in res["approved"]], [note])
        self.assertIn("review_status: approved", (self.v.root / note).read_text())


class Receiver(http.server.BaseHTTPRequestHandler):
    got: list[tuple[dict, bytes]] = []

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Receiver.got.append(({k.lower(): v for k, v in self.headers.items()}, body))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a) -> None:
        pass


class TestHooks(LoopCase):
    def test_signed_webhook_verifies_on_the_receiving_end(self) -> None:
        srv = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            Receiver.got.clear()
            hook = WebhookHook(f"http://127.0.0.1:{srv.server_port}/ink", secret="s3cret", headers={"X-Team": "plans"})
            self.assertTrue(hook.send({"event": "ink", "id": "inkback:a:r1", "note": "a.md"}))
            headers, body = Receiver.got[0]
            self.assertTrue(verify("s3cret", body, headers["x-inkback-signature-256"]))
            self.assertFalse(verify("wrong", body, headers["x-inkback-signature-256"]))
            self.assertEqual((headers["x-team"], headers["x-inkback-event"], headers["x-inkback-delivery"]),
                             ("plans", "ink", "inkback:a:r1"))
            self.assertEqual(sign("k", b"x"), sign("k", b"x"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_file_drop_and_python_hooks(self) -> None:
        drop = self.v.tmp / "drop"
        self.assertTrue(FileDropHook(drop).send({"event": "ink", "id": "inkback:specs/a:r2"}))
        self.assertEqual(json.loads((drop / "inkback_specs_a_r2.json").read_text())["event"], "ink")
        CAPTURED.clear()
        h = PythonHook(f"{__name__}:capture_hook")
        self.assertTrue(h.send({"event": "ink"}))
        self.assertEqual(CAPTURED, [{"event": "ink"}])
        self.assertFalse(PythonHook("no_such_module_xyz:fn").send({}))
        self.assertTrue(PythonHook(capture_hook).send({"event": "approved"}))

    def test_routes_narrow_hooks_and_events_filter(self) -> None:
        drop_a, drop_b = self.v.tmp / "a", self.v.tmp / "b"
        cfg = cf.Config(
            hooks=(cf.HookSpec("file", name="a", dir=str(drop_a)), cf.HookSpec("file", name="b", dir=str(drop_b), events=("approved",))),
            routes=(cf.Route("specs/**", owner="codex", hooks=("a", "b")),),
        )
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        ctx = rl.Context(self.v.root, cfg)
        rl.watch_once(now=at(0), renderer=fake_renderer, ctx=ctx)
        rl.watch_once(now=at(30), renderer=fake_renderer, ctx=ctx)
        evs = [json.loads(p.read_text()) for p in drop_a.glob("*.json")]
        self.assertEqual([(e["event"], e["owner"]) for e in evs], [("ink", "claude-code")])  # frontmatter wins over the route
        self.assertFalse(drop_b.exists())  # b only takes approvals
        hs = HookSet.from_specs(cfg.hooks)
        self.assertEqual(rl.targets_for("notes/x.md", "ink", hs.targets, cfg), hs.targets[:1])
        cfg2 = cf.Config(hooks=cfg.hooks, routes=(cf.Route("specs/**", hooks=("b",)),))
        self.assertEqual(rl.targets_for(note, "ink", hs.targets, cfg2), [])
        self.assertEqual(rl.targets_for(note, "approved", hs.targets, cfg2), hs.targets[1:])

    def test_prompt_template(self) -> None:
        tpl = self.v.write("prompt.txt", "Team rules first.\n$default\nNote: $note r$round lines $lines\n")
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        two_passes(rl.Context(self.v.root, cf.Config(prompt_template=str(tpl))), sent)
        prompt = sent.calls[0][1]["prompt"]
        self.assertTrue(prompt.startswith("Team rules first.\nNew Apple Pencil ink on"))
        self.assertTrue(prompt.endswith(f"Note: {note} r1 lines 9, 11, 16, 17"))


class TestSDK(unittest.TestCase):
    def test_public_names(self) -> None:
        for name in inkback.__all__:
            self.assertTrue(hasattr(inkback, name), name)
        self.assertTrue((Path(inkback.__file__).parent / "py.typed").is_file())
        self.assertIn("inkback", sys.modules)


if __name__ == "__main__":
    unittest.main()


class ExampleAdapterTest(LoopCase):
    """examples/adapters/line_strokes.py: an editor with its own ink format runs the whole loop."""

    def setUp(self) -> None:
        super().setUp()
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "adapters"))
        self.addCleanup(sys.path.remove, sys.path[0])

    def test_converted_format_round_trips_through_a_reply(self) -> None:
        self.v.write(NOTE, FIX_MD.read_text())
        ctx = rl.Context(self.v.root, cf.Config(editor="line_strokes:LineStrokesAdapter"))
        ctx.editor.write_ink(NOTE, FIX_INK.read_text())
        side = self.v.root / "specs/qwen3-8b-sft-r4.strokes.json"
        own = json.loads(side.read_text())
        self.assertEqual(set(own), {"width", "marks"})
        self.assertNotIn("hash", json.dumps(own))
        self.assertEqual([c.note for c in ctx.editor.list_ink_candidates()], [NOTE])
        os.utime(side, (at(-60).timestamp(), at(-60).timestamp()))
        sent = Sent()
        rl.watch_once(now=at(0), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        res = rl.watch_once(now=at(20), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        self.assertEqual(len(res["routed"]), 1, res)
        self.assertEqual(sent.calls[0][1]["strokes"], 60)
        rows = pr.scan(self.v.root, ctx.editor)
        self.assertEqual([(r["note"], r["strokes"], r["malformed"]) for r in rows], [(NOTE, 60, False)])
        lines = (self.v.root / NOTE).read_text().split("\n")
        target = lines.index(LR)
        below = [s["line"] for s in own["marks"] if s["line"] > target]
        rep = rl.reply(NOTE, "2e-5 is fine for r=32.", target + 1, ctx=ctx, wait_s=0)
        self.assertEqual(rep["check"]["displaced"], 0)
        self.assertEqual(rep["check"]["after"]["exact"], rep["check"]["anchors"])
        moved = [s["line"] for s in json.loads(side.read_text())["marks"] if s["line"] > target]
        self.assertEqual(len(moved), len(below))
        self.assertTrue(all(m > b for m, b in zip(sorted(moved), sorted(below), strict=True)))
        new_lines = (self.v.root / NOTE).read_text().split("\n")
        words = {s["id"]: lines[s["line"]] for s in own["marks"]}
        for s in json.loads(side.read_text())["marks"]:
            self.assertEqual(new_lines[s["line"]], words[s["id"]], s["id"])

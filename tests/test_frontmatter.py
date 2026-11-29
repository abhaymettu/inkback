"""[frontmatter] key mapping: configured key names and status texts, translated at the note boundary."""

from __future__ import annotations

import json

from test_inkback import HOOK, LR, LoopCase, Sent, at, fake_renderer

import inkback.loop as rl
from inkback import config as cf
from inkback import core as pr
from inkback import rounds

TOML = ('[frontmatter]\nstatus = "state"\nround = "pass"\nowner = "assignee"\n'
        'status_values = { waiting_for_ink = "in-review", routed = "with-agent", answered = "replied", approved = "done" }\n')


class TestMap(LoopCase):
    def fm(self, note: str) -> dict:
        return rl.fm_get(self.lines(note))

    def schema_fixture(self) -> str:
        """The example note with its frontmatter in the vault's own schema."""
        note = self.v.fixture()
        p = self.v.root / note
        p.write_text(p.read_text().replace("review_status: waiting_for_ink", "state: in-review")
                     .replace("review_owner: claude-code", "assignee: claude-code").replace("review_round: 0", "pass: 0"))
        return note

    def ctx(self) -> rl.Context:
        (self.v.root / "inkback.toml").write_text(TOML)
        return rl.Context(self.v.root)

    def test_translation_is_line_preserving_and_invertible(self) -> None:
        fmap = self.ctx().config.frontmatter
        lines = ["---", "title: x", "state: replied", "pass: 2", "assignee: \"a: b\"", "review_status: other", "---", "body"]
        canon = rl.to_canonical(lines, fmap)
        self.assertEqual(len(canon), len(lines))
        self.assertEqual(canon[2:5], ["review_status: answered", "review_round: 2", 'review_owner: "a: b"'])
        self.assertNotEqual(canon[5].split(":")[0], "review_status", "a literal review_status is hidden")
        self.assertEqual(rl.fm_get(canon)["review_status"], "answered", "the mapped key wins over a literal one")
        self.assertEqual(rl.from_canonical(canon, fmap), lines)
        self.assertIs(rl.to_canonical(lines, cf.FrontmatterMap()), lines, "default mapping is the identity")

    def test_a_full_round_writes_only_the_configured_keys(self) -> None:
        ctx = self.ctx()
        note = self.schema_fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        for t in (0, 20):
            rl.watch_once(now=at(t), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        self.assertEqual(len(sent.calls), 1)
        fm = self.fm(note)
        self.assertEqual((fm.get("state"), fm.get("pass")), ("with-agent", "1"))
        self.assertFalse({"review_status", "review_round"} & set(fm))
        res = rl.reply(note, "ok", self.ln(note, LR), wait_s=0, ctx=ctx)
        self.assertEqual(res["check"]["displaced"], 0)
        self.assertEqual(self.fm(note)["state"], "replied")
        info = rounds.inspect(note, ctx)
        self.assertEqual(info["frontmatter"]["review_status"], "answered", "inspect reports canonical names")
        rl.approve(note, wait_s=0, ctx=ctx)
        fm = self.fm(note)
        self.assertEqual(fm["state"], "done")
        self.assertNotIn("review_status", fm)

    def test_queue_stamps_configured_keys_and_owner_routes(self) -> None:
        ctx = self.ctx()
        note = self.schema_fixture()
        pr.queue(note, vault=self.v.root, owner="research-agent", fmap=ctx.config.frontmatter)
        fm = self.fm(note)
        self.assertEqual((fm["state"], fm["pass"], fm["assignee"]), ("in-review", "0", "research-agent"))
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        for t in (0, 20):
            rl.watch_once(now=at(t), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        self.assertEqual(sent.calls[0][1]["owner"], "research-agent")

    def test_checkbox_approval_reads_the_mapped_status(self) -> None:
        ctx = self.ctx()
        note = self.schema_fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        for t in (0, 20):
            rl.watch_once(now=at(t), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        rl.reply(note, "ok", self.ln(note, LR), wait_s=0, ctx=ctx)
        p = self.v.root / note
        p.write_text(p.read_text().replace("- [ ] Approve", "- [x] Approve"))
        res = rl.watch_once(now=at(60), sender=sent, renderer=fake_renderer, targets=[HOOK], ctx=ctx)
        self.assertEqual(len(res["approved"]), 1)
        self.assertEqual(self.fm(note)["state"], "done")
        self.assertEqual(sent.calls[-1][1]["event"], "approved")

    def test_invalid_mappings_are_errors(self) -> None:
        for body, msg in (('status = "a b"', "YAML key"), ('status = "x"\nround = "x"', "three different"),
                          ('status_values = { routed = "answered" }', "its own text"),
                          ('status_values = { nope = "x" }', "not a status"), ('status_values = "x"', "table")):
            with self.subTest(body=body), self.assertRaisesRegex(cf.ConfigError, msg):
                cf.parse({"frontmatter": __import__("tomllib").loads(body)}, "t.toml", self.v.root)


class TestStarterFile(LoopCase):
    def test_init_template_parses_with_the_frontmatter_block_uncommented(self) -> None:
        from inkback import scaffold

        res = scaffold.init(self.v.tmp, self.v.root)
        text = (self.v.tmp / "inkback.toml").read_text()
        self.assertIn("# [frontmatter]", text, res)
        block = text[text.index("# [frontmatter]"):].split("\n\n")[0]
        uncommented = "\n".join(line.lstrip("# ").split("  #")[0] for line in block.splitlines())
        cfg = cf.parse(__import__("tomllib").loads(uncommented), "t.toml", self.v.root)
        self.assertEqual(cfg.frontmatter.store("approved"), "done")
        json.dumps(res, default=str)

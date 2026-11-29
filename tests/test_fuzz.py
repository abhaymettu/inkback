"""Property tests with seeded random inputs: re-anchoring through replies over generated notes, and every reader
of the ink file against corrupted sidecars. Seeds are fixed, so a failure names a reproducible case."""

from __future__ import annotations

import json
import math
import os
import random
import re

from test_inkback import FIX_INK, LoopCase, at

import inkback.core as pr
import inkback.loop as rl
from inkback import rounds

CASES = int(os.environ.get("INKBACK_FUZZ_CASES", "120"))
CJK = ["学習率は 2e-5 のまま", "評価セットを再確認", "데이터 중복 제거", "混合精度 bf16", "损失曲线 平滑"]
WORDS = "lr warmup cosine dedupe eval loss batch shard seed sweep ablation rank alpha gradient clip".split()


def sentence(r: random.Random) -> str:
    return " ".join(r.choice(WORDS) for _ in range(r.randint(1, 9))).capitalize() + r.choice([".", "", ":", "?"])


def gen_note(r: random.Random) -> list[str]:
    """Markdown with the shapes that break line anchoring: duplicates, blanks, fences, tables, lists, CJK."""
    out: list[str] = []
    if r.random() < 0.5:
        out += ["---", f"title: {r.choice(WORDS)}", "---"]
    while len(out) < r.randint(8, 60):
        k = r.random()
        if k < 0.12:
            out.append(f"{'#' * r.randint(1, 3)} {sentence(r)}")
        elif k < 0.30:
            out.append(sentence(r) + (" " * r.randint(0, 2) if r.random() < 0.2 else ""))
        elif k < 0.42:
            ind = "  " * r.randint(0, 2)
            out.append(f"{ind}{r.choice(['-', '*', '1.', '2)'])} {r.choice(['[ ] ', '[x] ', '']) }{sentence(r)}")
        elif k < 0.52:
            out.append("")
        elif k < 0.62 and out:
            out.append(r.choice([x for x in out if x != "---"] or ["dup"]))  # a duplicate line
        elif k < 0.70:
            body = [r.choice(["x = 1", "", "for i in range(3):", "    pass", "# comment", sentence(r)])
                    for _ in range(r.randint(0, 4))]
            out += ["```" + r.choice(["", "python", "yaml"]), *body, "```"]
        elif k < 0.78:
            out += ["| key | value |", "|---|---|"] + [f"| {r.choice(WORDS)} | {r.randint(0, 99)} |"
                                                     for _ in range(r.randint(1, 4))]
        elif k < 0.86:
            out.append(r.choice(CJK))
        elif k < 0.92:
            out += [f"> {sentence(r)}" for _ in range(r.randint(1, 3))]
        else:
            out.append("\t" + sentence(r))
    return out


def gen_ink(r: random.Random, lines: list[str]) -> dict:
    strokes = []
    for i in range(r.randint(1, 25)):
        ln = r.randrange(len(lines))
        strokes.append({"id": f"f{i}", "tool": r.choice(["pen", "highlighter"]), "color": "ink", "size": 2,
                        "anchor": {"line": ln, "hash": pr.hash_line(lines[ln])},
                        "xy": [r.randint(0, 700), r.randint(0, 20), r.randint(-30, 30), r.randint(-10, 10)]})
    return {"version": 2, "contentWidth": 700, "strokes": strokes}


def fences(lines: list[str]) -> list[bool]:
    """True for each line inside a fenced code block (fence lines included)."""
    inside, out = False, []
    for t in lines:
        if re.match(r"^\s*(```|~~~)", t):
            out.append(True)
            inside = not inside
        else:
            out.append(inside)
    return out


class TestReanchorProperties(LoopCase):
    def write_case(self, seed: int) -> tuple[str, list[str], dict, random.Random]:
        r = random.Random(seed)
        lines = gen_note(r)
        nl = r.choice(["\n", "\r\n"])
        text = nl.join(lines) + (nl if r.random() < 0.7 else "")
        note = f"fuzz/n{seed}.md"
        p = self.v.root / note
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
        cm = pr.split_lines(text)
        ink = gen_ink(r, cm)
        side = self.v.root / pr.DEFAULT_INK_FOLDER / f"{note}.json"
        side.parent.mkdir(parents=True, exist_ok=True)
        side.write_text(json.dumps(ink))
        self.set_mtime(side, at(-120))
        return note, cm, ink, r

    def check_round(self, seed: int, note: str, r: random.Random, rnd: int) -> None:
        p = self.v.root / note
        side = self.v.root / pr.DEFAULT_INK_FOLDER / f"{note}.json"
        before_text = p.read_bytes().decode("utf-8")
        before = pr.split_lines(before_text)
        ink = json.loads(side.read_text())
        texts = {s["id"]: pr.js_trim(before[rl._resolve_all(before, {"strokes": [s]})[0][0]]) for s in ink["strokes"]}
        n = len(rl.split_note(before_text)[0])
        items = [{"after_line": r.randint(1, n), "body": sentence(r) + ("\n" + sentence(r) if r.random() < 0.3 else ""),
                  "kind": r.choice(list(rl.KINDS))} for _ in range(r.randint(1, 4))]
        res = rl.reply_many(note, items, rnd=rnd, vault=self.v.root, wait_s=0)
        chk = res["check"]
        where = f"seed {seed} round {rnd} items {items}"
        self.assertEqual(chk["displaced"], 0, where)
        self.assertTrue(chk["sidecar_rewritten"] or chk["anchors"] == chk["after"]["exact"], where)
        after_text = p.read_bytes().decode("utf-8")
        after = pr.split_lines(after_text)
        self.assertEqual("\r\n" in after_text, "\r\n" in before_text, f"{where}: newline style kept")
        new_ink = json.loads(side.read_text())
        for s, (i, status) in zip(new_ink["strokes"], rl._resolve_all(after, new_ink)):
            self.assertEqual(status, "exact", f"{where}: stroke {s['id']}")
            self.assertEqual(pr.js_trim(after[i]), texts[s["id"]], f"{where}: stroke {s['id']} kept its words")
        inside = fences(after)
        for rep in res["replies"]:
            at_line = rep["inserted_at"]
            self.assertIsNotNone(at_line, where)
            self.assertFalse(inside[at_line - 1], f"{where}: reply at {at_line} landed inside a code fence")
            if at_line >= 2 and at_line < len(after):
                above, below = after[at_line - 2], after[at_line]
                self.assertFalse(above.lstrip().startswith("|") and below.lstrip().startswith("|")
                                 and not after[at_line - 1].lstrip().startswith("|"),
                                 f"{where}: reply at {at_line} split a table")

    def test_replies_over_generated_notes_keep_every_stroke(self) -> None:
        for seed in range(CASES):
            with self.subTest(seed=seed):
                note, _, _, r = self.write_case(seed)
                self.check_round(seed, note, r, 1)

    def test_four_rounds_stay_exact(self) -> None:
        for seed in range(1000, 1000 + max(4, CASES // 6)):
            with self.subTest(seed=seed):
                note, _, _, r = self.write_case(seed)
                for rnd in range(1, 5):
                    self.check_round(seed, note, r, rnd)

    def test_reanchor_is_a_no_op_on_an_unchanged_note(self) -> None:
        for seed in range(2000, 2000 + CASES):
            r = random.Random(seed)
            cm = pr.split_lines("\n".join(gen_note(r)))
            ink = gen_ink(r, cm)
            new, expected = rl.reanchor(cm, cm, ink)
            self.assertEqual(new, ink, f"seed {seed}")
            self.assertEqual(expected, [a["anchor"]["line"] for a in ink["strokes"]], f"seed {seed}")


def mutate(r: random.Random, data: object, depth: int = 0) -> object:
    """One random structural corruption somewhere in a JSON value."""
    junk = [None, True, -1, 0, 1e308, -1e308, float("nan"), float("inf"), "", "x" * 50, [], {}, [None], {"a": None}]
    if isinstance(data, dict) and data and r.random() < 0.8:
        k = r.choice(list(data))
        d = dict(data)
        op = r.random()
        if op < 0.25:
            d.pop(k)
        elif op < 0.5 or depth > 4:
            d[k] = r.choice(junk)
        else:
            d[k] = mutate(r, d[k], depth + 1)
        return d
    if isinstance(data, list) and data and r.random() < 0.8:
        lst = list(data)
        i = r.randrange(len(lst))
        op = r.random()
        if op < 0.2:
            lst.pop(i)
        elif op < 0.4 or depth > 4:
            lst[i] = r.choice(junk)
        elif op < 0.5:
            lst = lst[: i]
        else:
            lst[i] = mutate(r, lst[i], depth + 1)
        return lst
    return r.choice(junk)


class TestCorruptInk(LoopCase):
    def test_every_reader_survives_corrupt_ink(self) -> None:
        base = json.loads(FIX_INK.read_text())
        note = self.v.fixture()
        side = self.ink_path(note)
        ctx = rl.Context(self.v.root)
        for seed in range(CASES):
            r = random.Random(seed)
            data = base
            for _ in range(r.randint(1, 6)):
                data = mutate(r, data)
            text = json.dumps(data, allow_nan=True)
            if r.random() < 0.15:
                text = text[: r.randrange(max(1, len(text)))]  # a truncated write
            with self.subTest(seed=seed):
                side.write_text(text)
                self.set_mtime(side, at(-120))
                ink = pr.parse_ink(text)
                for s in ink.strokes:
                    self.assertTrue(all(math.isfinite(c) for pt in s.points for c in pt), f"seed {seed}: {s.id}")
                pr.scan(self.v.root)
                rounds.inspect(note, ctx)
                before = side.read_text()
                try:
                    res = rl.reply(note, "ok", 10, vault=self.v.root, wait_s=0)
                except pr.ReviewError:
                    res = None
                after = side.read_text()
                if after != before:
                    json.loads(after)  # a rewrite is always valid JSON
                if res is not None:
                    self.assertEqual(res["check"]["displaced"], 0, f"seed {seed}")
                self.v.fixture()  # fresh note for the next case

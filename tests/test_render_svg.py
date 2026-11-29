"""SVG pages, the browserless layout estimate, per-cluster crops and new-ink highlighting."""

from __future__ import annotations

import io
import json
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from test_inkback import HAVE_CHROME, HOOK, LR, RISK, LoopCase, Sent, VaultCase, at, png_size

import inkback.core as pr
import inkback.loop as rl
from inkback import cli
from inkback import config as cf

NOTE = "specs/qwen3-8b-sft-r4.md"
SVG = "{http://www.w3.org/2000/svg}"


def svg_box(path: str) -> tuple[float, float, list[float]]:
    root = ET.parse(path).getroot()
    return float(root.get("width") or 0), float(root.get("height") or 0), [float(x) for x in root.get("viewBox", "").split()]


class TestEstimateRender(VaultCase):
    def render(self, **kw) -> tuple[dict, dict]:
        note = self.v.fixture()
        res = pr.render(note, self.v.tmp / "out", self.v.root, layout="estimate", **{"fmt": "svg", **kw})
        return res, json.loads(Path(res["anchored"]).read_text())

    def test_fixture_anchors_match_the_chromium_render(self) -> None:
        res, aj = self.render()
        self.assertEqual((res["layout_engine"], res["pngs"], len(res["svgs"]), res["pages"]), ("estimate", [], 1, 1))
        self.assertEqual((aj["layout_engine"], aj["formats"]), ("estimate", ["svg"]))
        self.assertEqual(sum(len(c["stroke_ids"]) for c in aj["clusters"]), 60)

        def by(*words: str) -> dict:
            hits = [c for c in aj["clusters"] if set(words) <= {w["word"] for w in c["words_under"]}]
            self.assertEqual(len(hits), 1, words)
            return hits[0]

        circle = by("lr:", "2e-5")
        self.assertEqual((circle["anchor_lines"], circle["lines"]), ([9], [9]))
        strike = by("LoRA", "r=32")
        self.assertEqual((strike["lines"], strike["hints"]), ([11], ["horizontal line"]))
        hl = by("deduped", "MATH-500")
        self.assertEqual(hl["highlighted_text"], ["not been deduped against MATH-500"])

    def test_every_svg_is_well_formed_with_a_viewbox_per_page(self) -> None:
        note = self.v.fixture()
        res = pr.render(note, self.v.tmp / "out", self.v.root, fmt="svg", layout="estimate", page_h=300, crops=True)
        aj = json.loads(Path(res["anchored"]).read_text())
        self.assertGreaterEqual(res["pages"], 3)
        for pm, path in zip(aj["pages"], res["svgs"], strict=True):
            self.assertEqual(Path(path).name, pm["svg"])
            self.assertIsNone(pm["png"])
            w, h, vb = svg_box(path)
            self.assertEqual(vb[1], pm["y"][0] - pr.HEADER_H)
            self.assertAlmostEqual(h, pr.HEADER_H + pm["y"][1] - pm["y"][0], places=1)
            self.assertEqual(w, vb[2])
        texts = "".join(t.text or "" for p in res["svgs"] for t in ET.parse(p).getroot().iter(f"{SVG}text"))
        self.assertIn("Synthetic-CoT-v1", texts)
        self.assertNotIn("##", texts, "heading markers are hidden, as in the HTML view")

    def test_crops_one_per_cluster_framing_its_band(self) -> None:
        res, aj = self.render(crops=True)
        self.assertEqual(len(res["crops"]), res["clusters"])
        for c, path in zip(aj["clusters"], res["crops"], strict=True):
            self.assertEqual(Path(path).name, c["crop"]["svg"])
            _, h, vb = svg_box(path)
            y0, y1 = c["crop"]["y"]
            self.assertEqual((vb[1], round(h, 1)), (y0, round(y1 - y0, 1)))
            self.assertGreaterEqual(y1 - y0, c["bbox"][3], "the band holds the whole cluster")
            self.assertTrue(0 <= y0 < y1 <= aj["pages"][-1]["y"][1])

    def test_no_crops_unless_asked_and_stale_outputs_removed(self) -> None:
        res, aj = self.render(crops=True)
        out = Path(res["out"])
        self.assertTrue(list(out.glob("*.c1.svg")))
        res, aj = self.render()
        self.assertEqual(res["crops"], [])
        self.assertFalse(list(out.glob("*.c*.svg")))
        self.assertTrue(all(c["crop"]["svg"] is None for c in aj["clusters"]))

    def test_prior_strokes_fade_and_mark_new_clusters(self) -> None:
        res, aj = self.render()
        self.assertTrue(all(c["new"] for c in aj["clusters"]))
        self.assertIsNone(aj["prior_strokes"])
        self.assertNotIn('class="prior"', Path(res["svgs"][0]).read_text())
        old = [f"s{i:02d}" for i in range(1, 61)]
        res, aj = self.render(prior_strokes=old)
        self.assertEqual((res["new_clusters"], aj["prior_strokes"]), (0, 60))
        self.assertTrue(all(c["new_strokes"] == 0 for c in aj["clusters"]))
        res, aj = self.render(prior_strokes=old[:59])
        self.assertEqual(res["new_clusters"], 1)
        fresh = [c for c in aj["clusters"] if c["new"]]
        self.assertEqual((len(fresh), fresh[0]["new_strokes"]), (1, 1))
        self.assertIn("s60", fresh[0]["stroke_ids"])
        root = ET.parse(res["svgs"][0]).getroot()
        prior = [g for g in root.iter(f"{SVG}g") if g.get("class") == "prior"]
        self.assertEqual(prior[0].get("opacity"), str(pr.PRIOR_OPACITY))
        new_ids = {e.get("data-id") for g in root.iter(f"{SVG}g") if g.get("class") == "new" for e in g.iter()}
        self.assertEqual(new_ids - {None}, {"s60"})

    def test_auto_falls_back_to_svg_without_chromium(self) -> None:
        note = self.v.fixture()
        with mock.patch.object(pr, "find_chrome", return_value=None):
            res = pr.render(note, self.v.tmp / "out", self.v.root)
            self.assertEqual((res["layout_engine"], res["pngs"], len(res["svgs"])), ("estimate", [], 1))
            with self.assertRaisesRegex(pr.ReviewError, "format svg"):
                pr.render(note, self.v.tmp / "out", self.v.root, fmt="png")
            with self.assertRaisesRegex(pr.ReviewError, "no Chromium"):
                pr.render(note, self.v.tmp / "out", self.v.root, fmt="svg", layout="chromium")

    def test_bad_format_and_layout(self) -> None:
        note = self.v.fixture()
        with self.assertRaisesRegex(pr.ReviewError, "format"):
            pr.render(note, self.v.tmp / "out", self.v.root, fmt="jpeg")
        with self.assertRaisesRegex(pr.ReviewError, "layout"):
            pr.render(note, self.v.tmp / "out", self.v.root, layout="guess")

    def test_cli_render_svg_crops(self) -> None:
        note = self.v.fixture()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--vault", str(self.v.root), "render", note, "--format", "svg", "--layout", "estimate",
                           "--crops", "--out", str(self.v.tmp / "o"), "--json"])
        self.assertEqual(rc, 0)
        res = json.loads(out.getvalue())
        self.assertEqual((len(res["svgs"]), len(res["crops"]), res["layout_engine"]), (1, 6, "estimate"))


class TestEstimateLayout(unittest.TestCase):
    def doc(self, lines: list[str]) -> pr.Doc:
        return pr.build_doc(lines, pr.parse_ink(None))

    def test_long_lines_wrap_and_chars_advance(self) -> None:
        long = " ".join(["word"] * 80)
        raw = pr.estimate_layout(self.doc(["# Title", long, "", "```", "x = 1", "```"]))
        tops = [raw["lines"][str(i)][0] for i in range(6)]
        self.assertEqual(tops, sorted(tops))
        self.assertEqual(raw["lines"]["0"][1], 36)
        self.assertGreater(raw["lines"]["1"][1], 24 * 3, "80 words wrap to several rows")
        self.assertEqual(raw["lines"]["4"][1], 22)
        ws = raw["words"]["1"]
        self.assertEqual(len(ws), 80)
        self.assertTrue(all(w[2] + w[4] <= pr.DEFAULT_CONTENT_WIDTH + 0.01 for w in ws), "no word runs past the column")
        self.assertEqual([w[0] for w in raw["words"]["0"]], ["Title"])
        self.assertEqual(raw["height"], sum(raw["lines"][str(i)][1] for i in range(6)))

    def test_range_rects_split_across_rows(self) -> None:
        long = " ".join(["word"] * 80)
        ink = pr.parse_ink(json.dumps({"version": 1, "strokes": [{
            "id": "h", "tool": "highlighter", "color": "#ffd400", "size": 12, "style": "ink",
            "anchor": {"line": 0, "hash": pr.hash_line(long)}, "text": {"ch": 0, "endLine": 0, "endCh": len(long)}, "xy": [0, 0, 1, 1]}]}))
        doc = pr.build_doc([long], ink)
        raw = pr.estimate_layout(doc)
        rects = next(iter(raw["ranges"].values()))
        self.assertGreater(len(rects), 1)
        self.assertEqual([r[1] for r in rects], sorted(r[1] for r in rects))


class TestRenderConfig(LoopCase):
    def test_render_section_and_env(self) -> None:
        self.v.write("inkback.toml", '[render]\nformat = "svg"\nlayout = "estimate"\ncrops = true\n')
        c = cf.load(vault=self.v.root, env={})
        self.assertEqual((c.render_format, c.render_layout, c.render_crops), ("svg", "estimate", True))
        c = cf.load(vault=self.v.root, env={"INKBACK_LAYOUT": "chromium", "INKBACK_CROPS": "0"})
        self.assertEqual((c.render_layout, c.render_crops), ("chromium", False))
        self.v.write("inkback.toml", '[render]\nlayout = "guess"\n')
        with self.assertRaisesRegex(cf.ConfigError, "render.layout"):
            cf.load(vault=self.v.root, env={})
        self.v.write("inkback.toml", '[render]\ncrops = "yes"\n')
        with self.assertRaisesRegex(cf.ConfigError, "render.crops"):
            cf.load(vault=self.v.root, env={})

    def test_watch_renders_with_config_and_passes_prior_strokes(self) -> None:
        self.v.write("inkback.toml", '[render]\nformat = "svg"\nlayout = "estimate"\ncrops = true\n')
        ctx = rl.Context(self.v.root, cf.load(vault=self.v.root, env={}))
        note = self.v.fixture()
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        rl.watch_once(now=at(0), sender=sent, targets=[HOOK], ctx=ctx)
        r = rl.watch_once(now=at(20), sender=sent, targets=[HOOK], ctx=ctx)
        self.assertEqual(r["routed"][0]["round"], 1, r)
        ev = sent.calls[-1][1]
        self.assertEqual((ev["pngs"], len(ev["svgs"]), len(ev["crops"]), ev["new_clusters"]), ([], 1, 6, 6))
        self.assertIn("Close-ups of each cluster", ev["prompt"])
        rl.reply(note, "`lr: 1e-5` with full FT.", self.ln(note, LR), rnd=1, vault=self.v.root, wait_s=0, ctx=ctx)
        self.add_stroke(note, "r2a", RISK)
        self.set_mtime(ink, at(70))
        rl.watch_once(now=at(75), sender=sent, targets=[HOOK], ctx=ctx)
        r = rl.watch_once(now=at(100), sender=sent, targets=[HOOK], ctx=ctx)
        self.assertEqual(r["routed"][0]["round"], 2, r)
        ev = sent.calls[-1][1]
        self.assertEqual(ev["new_clusters"], 1)
        aj = json.loads(Path(ev["anchored"]).read_text())
        self.assertEqual(aj["prior_strokes"], 60)
        fresh = [c for c in aj["clusters"] if c["new"]]
        self.assertEqual([c["stroke_ids"] for c in fresh], [["r2a"]])

    def test_plain_renderers_still_work(self) -> None:
        calls: list[tuple] = []

        def three(rel: str, out: Path, vault: Path) -> dict:
            calls.append((rel,))
            return {}

        def four(rel: str, out: Path, vault: Path, prior_strokes: list[str] | None = None) -> dict:
            calls.append((rel, prior_strokes))
            return {}

        rl._call_renderer(three, "a.md", self.v.tmp, self.v.root, ["x"])
        rl._call_renderer(four, "a.md", self.v.tmp, self.v.root, ["x"])
        self.assertEqual(calls, [("a.md",), ("a.md", ["x"])])


@unittest.skipUnless(HAVE_CHROME, "no Chromium")
class TestChromiumBoth(VaultCase):
    def test_both_formats_and_png_crops(self) -> None:
        note = self.v.fixture()
        res = pr.render(note, self.v.tmp / "out", self.v.root, fmt="both", crops=True)
        aj = json.loads(Path(res["anchored"]).read_text())
        self.assertEqual((res["layout_engine"], len(res["pngs"]), len(res["svgs"])), ("chromium", 1, 1))
        self.assertEqual(aj["formats"], ["png", "svg"])
        self.assertEqual(len(res["crops"]), res["clusters"])
        for c, path in zip(aj["clusters"], res["crops"], strict=True):
            self.assertTrue(path.endswith(".png"))
            w, h = png_size(Path(path))
            self.assertEqual(w, aj["pages"][0]["width_px"])
            self.assertAlmostEqual(h / pr.SCALE, c["crop"]["y"][1] - c["crop"]["y"][0], delta=1.5)
        w, _, _ = svg_box(res["svgs"][0])
        self.assertEqual(w * pr.SCALE, aj["pages"][0]["width_px"])


if __name__ == "__main__":
    unittest.main()

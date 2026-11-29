"""Tests for inkback. Golden values in testdata/ were produced by running the plugin's own
TypeScript (standw7/pencil-layer@849a182: model.ts hashLine/resolveAnchor/serializeInkFile/parseInkFile,
smoothing.ts curvePath/polylinePath/thinPoints) under node, so these tests pin the port to the real code.

Run: python3 -m unittest discover -s tests
"""

from __future__ import annotations

import datetime as _dt
import http.server
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import inkback.core as pr  # noqa: E402
import inkback.loop as rl  # noqa: E402
from inkback import cli  # noqa: E402

TD = HERE / "testdata"
GOLD = json.loads((TD / "golden_model.json").read_text())
GOLD_PATHS = json.loads((TD / "golden_paths.json").read_text())
FIX_MD = ROOT / "examples" / "vault" / "specs" / "qwen3-8b-sft-r4.md"
FIX_INK = ROOT / "examples" / "vault" / "Attachments" / "Ink" / "specs" / "qwen3-8b-sft-r4.md.json"
HAVE_CHROME = pr.find_chrome() is not None


def png_size(p: Path) -> tuple[int, int]:
    with p.open("rb") as f:
        head = f.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", head[16:24])
    return w, h


class Vault:
    """A throwaway vault  with its own state dir."""

    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pr-test-")).resolve()  # macOS: /var links to /private/var
        self.root = self.tmp / "vault"
        self.root.mkdir()
        self.state = self.tmp / "state"
        self._old = os.environ.get("INKBACK_STATE")
        os.environ["INKBACK_STATE"] = str(self.state)
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg")

    def write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def fixture(self, note_rel: str = "specs/qwen3-8b-sft-r4.md", folder: str = pr.DEFAULT_INK_FOLDER) -> str:
        self.write(note_rel, FIX_MD.read_text())
        self.write(f"{folder}/{note_rel}.json", FIX_INK.read_text())
        return note_rel

    def close(self) -> None:
        if self._old is None:
            os.environ.pop("INKBACK_STATE", None)
        else:
            os.environ["INKBACK_STATE"] = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)


class VaultCase(unittest.TestCase):
    def setUp(self) -> None:
        self.v = Vault()

    def tearDown(self) -> None:
        self.v.close()


# ---------------------------------------------------------------------------------------------
# Port fidelity against the plugin's own code
# ---------------------------------------------------------------------------------------------


class TestHashAndAnchors(unittest.TestCase):
    def test_hash_line_matches_plugin(self) -> None:
        for text, want in GOLD["hashes"].items():
            self.assertEqual(pr.hash_line(text), want, repr(text))

    def test_resolve_anchor_matches_plugin(self) -> None:
        for a, want in zip(GOLD["anchors"], GOLD["resolved"], strict=True):
            got, _ = pr.resolve_anchor(GOLD["doc"], a["line"], a["hash"])
            self.assertEqual(got, want, a)

    def test_anchor_status(self) -> None:
        doc = GOLD["doc"]
        self.assertEqual(pr.resolve_anchor(doc, 2, pr.hash_line("alpha"))[1], "exact")
        self.assertEqual(pr.resolve_anchor(doc, 4, pr.hash_line("alpha"))[1], "moved")
        self.assertEqual(pr.resolve_anchor(doc, 50, pr.hash_line("nope")), (6, "clamped"))
        self.assertEqual(pr.resolve_anchor([], 3, "x"), (0, "clamped"))

    def test_line_split_like_codemirror(self) -> None:
        self.assertEqual(pr.split_lines("a\r\nb\rc\n"), ["a", "b", "c", ""])


class TestParse(unittest.TestCase):
    def test_v2_decode_matches_plugin(self) -> None:
        ink = pr.parse_ink(json.dumps(GOLD["disk"]))
        want = GOLD["reparsed"]
        self.assertFalse(ink.malformed)
        self.assertEqual(len(ink.strokes), len(want["strokes"]))
        for s, w in zip(ink.strokes, want["strokes"], strict=True):
            self.assertEqual(s.id, w["id"])
            self.assertEqual(s.tool, w["tool"])
            self.assertEqual(s.style, w.get("style"))
            self.assertEqual(s.shape, w.get("shape"))
            self.assertEqual(s.text, w.get("text"))
            self.assertEqual(s.char, w.get("char"))
            self.assertEqual(s.space, w.get("space"))
            self.assertEqual(len(s.points), len(w["points"]))
            for p, q in zip(s.points, w["points"], strict=True):
                for a, b in zip(p, q, strict=True):
                    self.assertAlmostEqual(a, b, places=9)
        self.assertEqual([(sp.id, sp.height) for sp in ink.spaces], [(sp["id"], sp["height"]) for sp in want["spaces"]])

    def test_v1_points_and_defaults(self) -> None:
        ink = pr.parse_ink(json.dumps({"version": 1, "strokes": [{"tool": "marker", "points": [[1, 2], [3, 4, 0.9], ["x", 1]], "anchor": {"line": 0, "hash": "z"}}]}))
        s = ink.strokes[0]
        self.assertEqual(s.tool, "pen")
        self.assertEqual(s.style, "ball")
        self.assertEqual(s.color, "ink")
        self.assertEqual(s.size, pr.DEFAULT_PEN_SIZE)
        self.assertEqual(s.points, [(1.0, 2.0, 0.5), (3.0, 4.0, 0.9)])

    def test_malformed_and_empty(self) -> None:
        for bad in ("{not json", "[]", '"x"', '{"strokes": 3}'):
            self.assertTrue(pr.parse_ink(bad).malformed, bad)
        self.assertFalse(pr.parse_ink("").malformed)
        self.assertEqual(pr.parse_ink(None).strokes, [])
        ink = pr.parse_ink(json.dumps({"strokes": [{"xy": []}, 5, {"xy": [10, 10]}]}))
        self.assertEqual((len(ink.strokes), ink.dropped), (1, 2))

    def test_space_grows_to_hold_ink(self) -> None:
        ink = pr.parse_ink(json.dumps({"strokes": [{"id": "a", "xy": [0, 0, 0, 2000], "size": 4, "space": "s"}],
                                       "spaces": [{"id": "s", "after": "end", "height": 10}]}))
        self.assertEqual(ink.spaces[0].height, 200 + 2 + 8)

    def test_fixture_sidecar_parses(self) -> None:
        ink = pr.parse_ink(FIX_INK.read_text())
        self.assertFalse(ink.malformed)
        self.assertEqual(ink.version, 2)
        self.assertEqual(len(ink.strokes), 60)
        kinds = {(s.tool, s.style) for s in ink.strokes}
        self.assertEqual(kinds, {("pen", "notes"), ("highlighter", None)})
        self.assertTrue(all(s.points and len(s.points[0]) == 3 for s in ink.strokes if s.tool == "pen"), "pen strokes carry pressure")
        hl = [s for s in ink.strokes if s.text]
        self.assertEqual(len(hl), 1)


class TestPaths(unittest.TestCase):
    def test_curve_path_matches_plugin(self) -> None:
        pts = [tuple(p) for p in GOLD_PATHS["pts"]]
        self.assertEqual(pr.curve_path(pts), GOLD_PATHS["curve"])
        self.assertEqual(pr.polyline_path(pts), GOLD_PATHS["poly"])
        self.assertEqual(pr.polyline_path([(3, 4, 0.5)]), GOLD_PATHS["one"])
        self.assertEqual([list(p) for p in pr.thin_points(pts, 1.5)], GOLD_PATHS["thin"])

    def test_dash_array_formula(self) -> None:
        s = pr.Stroke("a", "pen", "ink", 1.6, 0, "", [(0, 0, 0.5)], style="dashed")
        self.assertEqual(pr.dash_array(s), "5.4 6.6")
        s.size = 3.2  # k = 2: 14 - 3.2, 10 + 3.2
        self.assertEqual(pr.dash_array(s), "10.8 13.2")
        s.style = "ball"
        self.assertIsNone(pr.dash_array(s))

    def test_paper_colors(self) -> None:
        self.assertEqual(pr.paper_color("ink", "pen"), pr.PAPER_INK)
        self.assertEqual(pr.paper_color("#ffffff", "pen"), pr.PAPER_INK)
        self.assertEqual(pr.paper_color("#FF0000", "pen"), "#FF0000")
        self.assertEqual(pr.paper_color("#FFF01F", "highlighter"), "#FFF01F")


# ---------------------------------------------------------------------------------------------
# Sidecar resolution (src/store.ts:200-203, src/settings.ts:183-199)
# ---------------------------------------------------------------------------------------------


class TestResolve(VaultCase):
    def test_default_folder_keeps_md_extension(self) -> None:
        self.v.write("Courses/Physics/Week 3.md", "x")
        r = pr.resolve("Courses/Physics/Week 3.md", self.v.root)
        self.assertEqual(r["sidecar"], "Attachments/Ink/Courses/Physics/Week 3.md.json")
        self.assertFalse(r["exists"])

    def test_custom_ink_folder_from_plugin_data(self) -> None:
        self.v.write("n.md", "x")
        self.v.write(".obsidian/plugins/pencil-layer/data.json", json.dumps({"inkFolder": " Ink\\\\Sidecars/ "}))
        self.assertEqual(pr.resolve("n.md", self.v.root)["sidecar"], "Ink/Sidecars/n.md.json")
        self.v.write(".obsidian/plugins/pencil-layer/data.json", json.dumps({"inkFolder": ".hidden/ink"}))
        self.assertEqual(pr.resolve("n.md", self.v.root)["ink_folder"], pr.DEFAULT_INK_FOLDER)
        self.v.write(".obsidian/plugins/pencil-layer/data.json", "{broken")
        self.assertEqual(pr.resolve("n.md", self.v.root)["ink_folder"], pr.DEFAULT_INK_FOLDER)

    def test_absolute_path_and_outside_vault(self) -> None:
        p = self.v.write("a/b.md", "x")
        self.assertEqual(pr.resolve(str(p), self.v.root)["note"], "a/b.md")
        with self.assertRaises(pr.ReviewError):
            pr.resolve(str(self.v.tmp / "elsewhere.md"), self.v.root)
        with self.assertRaises(pr.ReviewError):
            pr.resolve("missing.md", self.v.root)

    def test_cli_exit_codes(self) -> None:
        self.v.fixture()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--vault", str(self.v.root), "resolve", "specs/qwen3-8b-sft-r4.md"])
        self.assertEqual(rc, 0)
        self.assertTrue(out.getvalue().strip().endswith("Attachments/Ink/specs/qwen3-8b-sft-r4.md.json"))
        self.v.write("plain.md", "x")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "resolve", "plain.md"]), 3)
            self.assertEqual(cli.main(["--vault", str(self.v.root), "resolve", "nope.md"]), 2)


# ---------------------------------------------------------------------------------------------
# Blocks, spaces, placement (with a fake layout: no browser)
# ---------------------------------------------------------------------------------------------


def fake_measure(doc: pr.Doc, line_h: float = 24.0, char_w: float = 8.0) -> dict:
    """Deterministic layout: every line one row, monospace-ish, spaces stacked after their lines."""
    after: dict[int, list[pr.Space]] = {}
    for sp, d in doc.slots:
        after.setdefault(d, []).append(sp)
    y = 0.0
    lines, spaces, words = {}, {}, {}
    for i, t in enumerate(doc.note_lines):
        lines[str(i)] = [y, line_h]
        ws = []
        k = 0
        for part in t.split(" "):
            if part:
                ws.append([part, k, k * char_w, y + 2, len(part) * char_w, 19])
            k += len(part) + 1
        words[str(i)] = ws
        y += line_h
        for sp in after.get(i, []):
            spaces[sp.id] = y
            y += sp.height
    chars = {c["key"]: [c["ch"] * char_w, lines[str(c["line"])][0] + 2] for c in doc.char_reqs}
    ranges = {q["key"]: [[q["from"] * char_w, lines[str(q["line"])][0] + 2, (q["to"] - q["from"]) * char_w, 19]] if q["to"] > q["from"] else []
              for q in doc.range_reqs}
    return {"lines": lines, "spaces": spaces, "chars": chars, "ranges": ranges, "words": words, "height": y}


class TestBlocksAndPlacement(unittest.TestCase):
    def test_block_ends_like_plugin(self) -> None:
        lines = ["---", "a: 1", "---", "# H", "para one", "para two", "", "- item", "  cont", "- item2", "```", "code", "```", "> q1", "> q2"]
        self.assertEqual(pr.block_ends(lines), [2, 2, 2, 3, 5, 5, 6, 8, 8, 9, 12, 12, 12, 14, 14])

    def test_space_after_paragraph_line_shows_after_whole_paragraph(self) -> None:
        lines = ["a", "b"]
        sps = [pr.Space("s", (0, pr.hash_line("a")), 100)]
        self.assertEqual([d for _, d in pr.space_slots(lines, sps)], [1])

    def test_space_slots_follow_block_end_and_end_last(self) -> None:
        lines = ["p1", "p2", "", "x"]
        sps = [pr.Space("e", None, 50), pr.Space("a", (0, pr.hash_line("p1")), 60)]
        self.assertEqual([(s.id, d) for s, d in pr.space_slots(lines, sps)], [("a", 1), ("e", 3)])

    def _doc(self, strokes: list[dict], lines: list[str], spaces: list | None = None) -> tuple[pr.Doc, pr.Layout, list[pr.Item]]:
        ink = pr.parse_ink(json.dumps({"version": 2, "contentWidth": 700, "strokes": strokes, "spaces": spaces or []}))
        doc = pr.build_doc(lines, ink)
        lay = pr.layout_from_raw(fake_measure(doc))
        return doc, lay, pr.place_items(doc, lay)

    def test_line_anchor_offsets_points_by_line_top(self) -> None:
        lines = ["zero", "one", "two"]
        _, _, items = self._doc([{"id": "a", "xy": [100, 50], "anchor": {"line": 2, "hash": pr.hash_line("two")}}], lines)
        self.assertEqual(items[0].abs_points[0][:2], (10.0, 48 + 5.0))
        self.assertEqual(items[0].placed.status, "exact")

    def test_moved_line_follows_its_text(self) -> None:
        lines = ["new line", "zero", "one", "two"]
        _, _, items = self._doc([{"id": "a", "xy": [0, 0], "anchor": {"line": 2, "hash": pr.hash_line("two")}}], lines)
        self.assertEqual((items[0].placed.line, items[0].placed.status), (3, "moved"))
        self.assertEqual(items[0].abs_points[0][1], 72.0)

    def test_char_anchor_relative_line_and_offsets(self) -> None:
        lines = ["inserted", "alpha beta gamma", "second"]
        st = {"id": "c", "xy": [0, 0], "anchor": {"line": 0, "hash": pr.hash_line("alpha beta gamma")}, "char": {"line": 1, "ch": 6, "dx": -2, "dy": 3}}
        _, _, items = self._doc([st], lines)
        # anchor moved 0 -> 1, char line 1 is relative: 1 + (1 - 0) = 2
        self.assertEqual(items[0].abs_points[0][:2], (min(6, len("second")) * 8.0 - 2, 48 + 2 + 3.0))

    def test_text_highlight_uses_text_range(self) -> None:
        lines = ["Risk: three nights per person"]
        st = {"id": "h", "tool": "highlighter", "color": "#FFF01F", "size": 12, "xy": [0, 0, 50, 0], "anchor": {"line": 0, "hash": pr.hash_line(lines[0])},
              "text": {"ch": 6, "endLine": 0, "endCh": 18}}
        doc, _, items = self._doc([st], lines)
        self.assertEqual(items[0].rects, [(48.0, 2.0, 96.0, 19.0)])
        self.assertIn('opacity="0.35"', pr.stroke_svg(items[0]))
        self.assertEqual(doc.range_reqs[0]["to"], 18)

    def test_space_ink_relative_to_space_top_and_unknown_space_falls_back(self) -> None:
        lines = ["a", "", "b"]
        sps = [{"id": "s", "after": {"line": 0, "hash": pr.hash_line("a")}, "height": 100}]
        strokes = [{"id": "in", "xy": [0, 100], "anchor": {"line": 0, "hash": pr.hash_line("a")}, "space": "s"},
                   {"id": "lost", "xy": [0, 0], "anchor": {"line": 2, "hash": pr.hash_line("b")}, "space": "gone"}]
        _, lay, items = self._doc(strokes, lines, sps)
        self.assertEqual(lay.spaces["s"], 24.0)
        self.assertEqual(items[0].abs_points[0][1], 34.0)
        self.assertEqual(items[1].placed.base, "line")
        self.assertEqual(items[1].abs_points[0][1], 148.0)

    def test_svg_kinds(self) -> None:
        lines = ["x"]
        h = pr.hash_line("x")
        strokes = [
            {"id": "shape", "xy": [0, 0, 100, 0, 0, 100], "anchor": {"line": 0, "hash": h}, "shape": "triangle"},
            {"id": "free", "xy": [0, 0, 10, 10, 10, -5], "anchor": {"line": 0, "hash": h}},
            {"id": "notes", "style": "notes", "xy": [0, 0, 10, 10, 10, 0], "p": [20, 30, 30], "anchor": {"line": 0, "hash": h}},
            {"id": "dash", "style": "dashed", "xy": [0, 0, 100, 0], "anchor": {"line": 0, "hash": h}},
            {"id": "hl", "tool": "highlighter", "color": "#39FF14", "xy": [0, 0, 100, 0], "anchor": {"line": 0, "hash": h}},
        ]
        _, _, items = self._doc(strokes, lines)
        svg = {i.placed.stroke.id: pr.stroke_svg(i) for i in items}
        self.assertNotIn(" Q", svg["shape"])
        self.assertIn(" Q", svg["free"])
        self.assertIn("<line", svg["notes"])
        self.assertIn('stroke-dasharray="5.4 6.6"', svg["dash"])
        self.assertIn('opacity="0.35"', svg["hl"])
        whole = pr.ink_svg(items, 700, 100)
        self.assertLess(whole.index('data-id="hl"'), whole.index('data-id="shape"'), "highlighters draw beneath pens")


class TestClustersAndPages(unittest.TestCase):
    def test_paginate_respects_max_and_avoids_ink(self) -> None:
        pages = pr.paginate(3000, [500, 900, 1000, 1250, 2000, 2400], [(950, 1300)], page_h=1300)
        for a, b in pages:
            self.assertLessEqual(b - a, 1300)
        self.assertEqual(pages[0], (0.0, 900))
        self.assertEqual(pages[-1][1], 3000)

    def test_paginate_hard_cut_without_boundaries(self) -> None:
        self.assertEqual(pr.paginate(2500, [], [], page_h=1000), [(0.0, 1000.0), (1000.0, 2000.0), (2000.0, 2500)])

    def test_cluster_groups_touching_strokes_only(self) -> None:
        def it(sid: str, bbox: tuple, space: str | None = None) -> pr.Item:
            s = pr.Stroke(sid, "pen", "ink", 2, 0, "", [(0, 0, 0.5)], space=space)
            return pr.Item(pr.Placed(s, "space" if space else "line", 0, "exact"), [], [], bbox)
        items = [it("a", (0, 0, 10, 10)), it("b", (15, 0, 30, 10)), it("c", (200, 200, 210, 210)), it("d", (0, 0, 10, 10), space="s")]
        groups = pr.cluster_items(items)
        self.assertEqual(sorted(sorted(items[i].placed.stroke.id for i in g) for g in groups), [["a", "b"], ["c"], ["d"]])


# ---------------------------------------------------------------------------------------------
# render (needs Chromium headless shell)
# ---------------------------------------------------------------------------------------------


@unittest.skipUnless(HAVE_CHROME, "no Chromium")
class TestRender(VaultCase):
    def test_fixture_end_to_end(self) -> None:
        note = self.v.fixture()
        out = self.v.tmp / "out"
        res = pr.render(note, out, self.v.root)
        self.assertEqual(res["strokes"], 60)
        self.assertEqual(res["pages"], 1)
        w, h = png_size(Path(res["pngs"][0]))
        self.assertGreater(w, 1600)
        self.assertGreater(h, 700)
        aj = json.loads(Path(res["anchored"]).read_text())
        # subset match: words under a mark depend on the fallback font
        def by(*words: str) -> dict:
            hits = [c for c in aj["clusters"] if set(words) <= {w["word"] for w in c["words_under"]}]
            self.assertEqual(len(hits), 1, words)
            return hits[0]

        circle = by("lr:", "2e-5")
        self.assertEqual((circle["anchor_lines"], circle["anchor_status"]), ([9], ["exact"]))
        strike = by("LoRA", "r=32")
        self.assertEqual((strike["lines"], strike["hints"]), ([11], ["horizontal line"]))
        hl = by("deduped", "MATH-500")
        self.assertEqual(hl["highlighted_text"], ["not been deduped against MATH-500"])
        self.assertIn("text highlight", hl["hints"])
        self.assertEqual(sum(len(c["stroke_ids"]) for c in aj["clusters"]), 60)
        self.assertEqual(aj["spaces"], [])

    def test_tall_note_splits_into_pages_between_lines(self) -> None:
        note = self.v.fixture()
        res = pr.render(note, self.v.tmp / "out", self.v.root, page_h=300)
        self.assertGreaterEqual(res["pages"], 3)
        aj = json.loads(Path(res["anchored"]).read_text())
        for pm in aj["pages"]:
            self.assertLessEqual(pm["y"][1] - pm["y"][0], 500)
            self.assertEqual(png_size(Path(res["out"]) / pm["png"]), (pm["width_px"], pm["height_px"]))
        # every line lands on some page, pages in order
        firsts = [pm["lines"][0] for pm in aj["pages"] if pm["lines"]]
        self.assertEqual(firsts, sorted(firsts))
        self.assertEqual(aj["pages"][-1]["lines"][1], len(FIX_MD.read_text().split("\n")))
        self.assertTrue(all(pm["lines"] for pm in aj["pages"]), "no line-less sliver pages")

    def test_paginate_avoids_sliver_last_page(self) -> None:
        # Mac layout that produced a 36px padding-only last page before the fix
        bounds = [24.0 * k for k in range(1, 40)] + [958.0]
        pages = pr.paginate(994.0, bounds, [], 500)
        self.assertGreater(pages[-1][1] - pages[-1][0], 500 * 0.15)
        self.assertTrue(all(b - a <= 500 for a, b in pages))

    def test_missing_empty_and_malformed_sidecars(self) -> None:
        self.v.write("plain.md", "# Just text\n\nNo ink here.\n")
        res = pr.render("plain.md", self.v.tmp / "o1", self.v.root)
        self.assertEqual((res["sidecar_exists"], res["strokes"], res["malformed"], len(res["pngs"])), (False, 0, False, 1))
        self.v.write("Attachments/Ink/plain.md.json", "")
        self.assertEqual(pr.render("plain.md", self.v.tmp / "o2", self.v.root)["strokes"], 0)
        self.v.write("Attachments/Ink/plain.md.json", "{oops")
        res = pr.render("plain.md", self.v.tmp / "o3", self.v.root)
        self.assertTrue(res["malformed"])
        self.assertTrue(json.loads(Path(res["anchored"]).read_text())["sidecar_malformed"])

    def test_cli_render(self) -> None:
        note = self.v.fixture()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--vault", str(self.v.root), "render", note, "--out", str(self.v.tmp / "cli")])
        self.assertEqual(rc, 0)
        lines = out.getvalue().split()
        self.assertTrue(lines[0].endswith(".p1.png") and lines[-1].endswith(".anchored.json"))


# ---------------------------------------------------------------------------------------------
# pending / mark-seen
# ---------------------------------------------------------------------------------------------


class TestPending(VaultCase):
    def statuses(self) -> dict:
        return {r["note"]: r["status"] for r in pr.scan(self.v.root)}

    def test_state_transitions(self) -> None:
        self.assertEqual(pr.scan(self.v.root), [])  # no ink folder yet
        note = self.v.fixture()
        self.assertEqual(self.statuses(), {note: "new"})
        pr.mark_seen([note], self.v.root)
        self.assertEqual(self.statuses(), {note: "seen"})
        side = self.v.root / pr.resolve(note, self.v.root)["sidecar"]
        side.write_text(side.read_text().replace('"#0072B2"', '"#D55E00"', 1))
        self.assertEqual(self.statuses(), {note: "modified"})
        pr.mark_seen([note], self.v.root)
        self.assertEqual(self.statuses(), {note: "seen"})

    def test_orphans_malformed_and_bak_ignored(self) -> None:
        self.v.write("Attachments/Ink/gone.md.json", '{"version":2,"strokes":[]}')
        self.v.write("Attachments/Ink/bad.md.json", "{nope")
        self.v.write("Attachments/Ink/bad.md.json.bak", "{}")
        self.v.write("bad.md", "x")
        rows = {r["note"]: r for r in pr.scan(self.v.root)}
        self.assertEqual(set(rows), {"gone.md", "bad.md"})
        self.assertFalse(rows["gone.md"]["note_exists"])
        self.assertTrue(rows["bad.md"]["malformed"])

    def test_cli_pending_and_mark_seen(self) -> None:
        note = self.v.fixture()
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--vault", str(self.v.root), "pending"])
        self.assertIn("new", out.getvalue())
        self.assertIn(note, out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "pending", "--mark-seen", note]), 0)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["--vault", str(self.v.root), "pending"])
        self.assertEqual(out.getvalue().strip(), "no new or changed ink")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.v.write("noink.md", "x")
            self.assertEqual(cli.main(["--vault", str(self.v.root), "pending", "--mark-seen", "noink.md"]), 2)

    def test_pending_is_read_only(self) -> None:
        self.v.fixture()
        pr.scan(self.v.root)
        self.assertFalse((self.v.state / "seen.json").exists())


# ---------------------------------------------------------------------------------------------
# queue
# ---------------------------------------------------------------------------------------------


class TestQueue(VaultCase):
    def test_register_existing_note_idempotent(self) -> None:
        note = self.v.fixture()
        r1 = pr.queue(note, "Run 04", self.v.root)
        r2 = pr.queue(note, "Run 04", self.v.root)
        self.assertEqual((r1["added"], r1["copied"], r2["added"]), (True, False, False))
        q = (self.v.root / "Review/Review-Queue.md").read_text()
        self.assertEqual(q.count("[[specs/qwen3-8b-sft-r4|Run 04]]"), 1)

    def test_copy_outside_note_and_newest_first(self) -> None:
        outside = self.v.tmp / "plan-a.md"
        outside.write_text("# A\n")
        r = pr.queue(str(outside), None, self.v.root)
        self.assertEqual((r["note"], r["copied"]), ("Review/plan-a.md", True))
        self.v.write("b.md", "# B")
        pr.queue("b.md", None, self.v.root)
        q = (self.v.root / "Review/Review-Queue.md").read_text()
        self.assertLess(q.index("[[b|b]]"), q.index("[[Review/plan-a|plan-a]]"))
        outside.write_text("# A changed\n")
        r2 = pr.queue(str(outside), None, self.v.root)
        self.assertNotEqual(r2["note"], "Review/plan-a.md", "a different file of the same name is never overwritten")

    def test_rejects_non_markdown(self) -> None:
        self.v.write("x.txt", "x")
        with self.assertRaises(pr.ReviewError):
            pr.queue("x.txt", None, self.v.root)


# ---------------------------------------------------------------------------------------------
# review loop: watch, route, reply, approve
# ---------------------------------------------------------------------------------------------
# ---------------------------------------------------------------------------------------------

NOTE = "specs/qwen3-8b-sft-r4.md"
RISK = "Synthetic-CoT-v1 has not been deduped against MATH-500 test prompts."
LORA = "- `LoRA r=32` on q/k/v/o"
LR = "- `lr: 2e-5` cosine, 3% warmup"
T0 = (_dt.datetime.now() - _dt.timedelta(hours=1)).astimezone().replace(microsecond=0)  # real past: reply reads real mtimes
HOOK = "agent"  # the target name the fake sender sees


def at(sec: float) -> _dt.datetime:
    return T0 + _dt.timedelta(seconds=sec)


class Sent:
    """A fake hook: records (target, event) and answers ok (or pops answers from a list)."""

    def __init__(self, ok: bool | list[bool] = True) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.ok = ok

    def __call__(self, target: str, event: dict) -> bool:
        self.calls.append((target, event))
        if isinstance(self.ok, list):
            return self.ok.pop(0) if self.ok else True
        return self.ok


def fake_renderer(rel: str, out: Path, vault: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    png = out / "p1.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    aj = out / "x.anchored.json"
    aj.write_text(json.dumps({"clusters": [{"lines": [9]}, {"lines": [11]}, {"lines": [16, 17],
                                                                            "highlighted_text": ["not been deduped"]}]}))
    return {"pngs": [str(png)], "anchored": str(aj)}


class LoopCase(VaultCase):
    def ink_path(self, note: str) -> Path:
        return self.v.root / pr.resolve(note, self.v.root)["sidecar"]

    def set_mtime(self, p: Path, when: _dt.datetime) -> None:
        os.utime(p, (when.timestamp(), when.timestamp()))

    def watch(self, sec: float, sent: Sent, targets: list[str] | None = None, **kw) -> dict:
        return rl.watch_once(self.v.root, now=at(sec), sender=sent, renderer=fake_renderer,
                             targets=[HOOK] if targets is None else targets, **kw)

    def routed(self, ok: bool | list[bool] = True, targets: list[str] | None = None) -> tuple[Sent, dict]:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent(ok)
        self.watch(0, sent, targets)
        return sent, self.watch(20, sent, targets)

    def ln(self, note: str, text: str = RISK) -> int:
        return self.lines(note).index(text) + 1

    def lines(self, note: str) -> list[str]:
        return (self.v.root / note).read_text().split("\n")

    def resolved_texts(self, note: str) -> list[str]:
        lines = pr.split_lines((self.v.root / note).read_text())
        data = json.loads(self.ink_path(note).read_text())
        return [lines[r] for r, _ in rl._resolve_all(lines, data)]

    def add_stroke(self, note: str, sid: str, line_text: str, **extra) -> None:
        p = self.ink_path(note)
        d = json.loads(p.read_text())
        lines = pr.split_lines((self.v.root / note).read_text())
        i = lines.index(line_text)
        d["strokes"].append({"id": sid, "tool": "pen", "color": "#0072B2", "size": 2, "style": "ball",
                             "anchor": {"line": i, "hash": pr.hash_line(line_text)}, "xy": [100, 10, 30, 0], **extra})
        p.write_text(json.dumps(d, separators=(",", ":")))


class TestWatchDebounce(LoopCase):
    def test_corrupt_strokes_never_stop_the_watcher(self) -> None:
        bad = '{"version": 2, "strokes": 5, "spaces": "x"}'
        self.assertEqual(rl.stroke_ids(bad), [])
        rl.ink_fingerprint(bad)
        rl.reanchor(["a"], ["b", "a"], json.loads(bad))
        note = self.v.fixture()
        self.v.write("specs/broken.md", "# Broken\n")
        self.v.write(f"{pr.DEFAULT_INK_FOLDER}/specs/broken.md.json", bad)
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent(True)
        self.watch(0, sent)
        self.watch(20, sent)
        self.assertTrue(sent.calls, "the good note still routes next to a corrupt one")

    def test_fresh_skipped_settled_routes_once_unchanged_never_again(self) -> None:
        note = self.v.fixture()
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-5))
        sent = Sent()
        r = self.watch(0, sent)
        self.assertEqual((r["routed"], r["waiting"]), ([], [note]), "first sight starts the quiet clock")
        self.assertEqual(self.watch(10, sent)["routed"], [])
        r = self.watch(16, sent)
        self.assertEqual(len(r["routed"]), 1)
        self.assertEqual(len(sent.calls), 1)
        self.assertEqual(r["routed"][0]["round"], 1)
        for sec in (31, 46, 61):
            self.assertEqual(self.watch(sec, sent)["routed"], [])
        os.utime(ink, None)  # touched, same content: never a new round
        self.assertEqual(self.watch(80, sent)["routed"], [])
        self.assertEqual(self.watch(100, sent)["routed"], [])
        self.assertEqual(len(sent.calls), 1)

    def test_mid_stroke_writes_keep_waiting(self) -> None:
        note = self.v.fixture()
        ink = self.ink_path(note)
        sent = Sent()
        for k, sec in enumerate((0, 8, 16, 24)):  # a stroke lands every 8 s
            self.add_stroke(note, f"live{k}", RISK)
            self.set_mtime(ink, at(sec))
            self.assertEqual(self.watch(sec + 1, sent)["routed"], [], f"stroke {k} still fresh")
        self.assertEqual(len(self.watch(40, sent)["routed"]), 1, "quiet 16 s after the last stroke")
        self.assertEqual(len(sent.calls), 1)

    def test_restart_keeps_state(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        sent2 = Sent()  # a new process: state comes from state.json
        self.assertEqual(self.watch(40, sent2)["routed"], [])
        self.assertEqual(sent2.calls, [])

    def test_off_switch_suppresses_everything(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        self.v.state.mkdir(parents=True, exist_ok=True)
        (self.v.state / "OFF").touch()
        sent = Sent()
        for sec in (0, 20, 40):
            self.assertTrue(self.watch(sec, sent)["off"])
        self.assertEqual(sent.calls, [])
        self.assertFalse((self.v.state / "state.json").exists())
        (self.v.state / "OFF").unlink()
        self.watch(60, sent)
        self.assertEqual(len(self.watch(80, sent)["routed"]), 1)

    def test_empty_vault_is_silent(self) -> None:
        sent = Sent()
        r = self.watch(0, sent)
        self.assertEqual((r["routed"], r["approved"], r["errors"], sent.calls), ([], [], [], []))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "watch", "--once"]), 0)
        self.assertEqual(out.getvalue(), "inkback watch: nothing to route (0 waiting to settle)\n", "--once says so; the loop stays quiet")

    def test_orphan_sidecar_never_routes(self) -> None:
        self.v.write("Attachments/Ink/gone.md.json", json.dumps({"version": 2, "strokes": [{"id": "a"}]}))
        sent = Sent()
        for sec in (0, 20, 40):
            self.watch(sec, sent)
        self.assertEqual(sent.calls, [])

    def test_dry_run_reports_without_routing(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        r = self.watch(20, sent, dry_run=True, debounce_s=0)
        self.assertEqual(r["routed"], [{"note": note, "dry_run": True}])
        self.assertEqual(sent.calls, [])
        self.assertEqual(rl.fm_get(self.lines(note))["review_status"], "waiting_for_ink")


class TestEvents(LoopCase):
    def test_ink_event_carries_everything_an_agent_needs(self) -> None:
        sent, r = self.routed()
        target, ev = sent.calls[0]
        self.assertEqual(target, HOOK)
        self.assertEqual((ev["event"], ev["note"], ev["round"], ev["owner"]), ("ink", NOTE, 1, "claude-code"))
        self.assertEqual((ev["strokes"], ev["new_strokes"], ev["erased_strokes"]), (60, 60, 0))
        self.assertEqual(ev["lines"], [9, 11, 16, 17])
        self.assertEqual(ev["highlighted"], ["not been deduped"])
        self.assertTrue(ev["id"].endswith(":r1"))
        self.assertTrue(ev["pngs"][0].endswith("p1.png") and ev["anchored"].endswith("anchored.json"))
        p = ev["prompt"]
        self.assertTrue(p.startswith(f"New Apple Pencil ink on {NOTE} (round r1): 60 strokes (first round) on lines 9, 11, 16, 17."))
        self.assertIn(f'inkback --vault "{self.v.root}" reply', p)
        self.assertIn("--round 1", p)
        self.assertIn("approve", p)
        on_disk = json.loads((Path(ev["round_dir"]) / "event.json").read_text())
        self.assertEqual(on_disk, ev)
        self.assertTrue(r["routed"][0]["delivered"])
        fm = rl.fm_get(self.lines(NOTE))
        self.assertEqual((fm["review_status"], fm["review_round"]), ("routed", "1"))

    def test_no_targets_still_writes_the_event_file(self) -> None:
        sent, r = self.routed(targets=[])
        self.assertEqual(sent.calls, [])
        rec = r["routed"][0]
        self.assertTrue(rec["delivered"])
        self.assertEqual(json.loads(Path(rec["event_file"]).read_text())["event"], "ink")
        self.assertEqual(rl.load_state()["outbox"], [])

    def test_failed_target_retries_alone_without_rerender(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        answers = {"a": [True], "b": [False, False, True]}
        calls: list[str] = []

        def sender(target: str, event: dict) -> bool:
            calls.append(target)
            return answers[target].pop(0)

        renders: list[str] = []

        def renderer(rel: str, out: Path, vault: Path) -> dict:
            renders.append(rel)
            return fake_renderer(rel, out, vault)

        def watch(sec: float) -> dict:
            return rl.watch_once(self.v.root, now=at(sec), sender=sender, renderer=renderer, targets=["a", "b"])

        watch(0)
        r = watch(20)
        self.assertFalse(r["routed"][0]["delivered"])
        self.assertEqual(calls, ["a", "b"], "a failure waits for the next pass")
        self.assertEqual([i["target"] for i in rl.load_state()["outbox"]], ["b"])
        r2 = watch(40)
        self.assertEqual((r2["routed"], r2["retried"]), ([], 1))
        self.assertEqual(rl.load_state()["notes"][note]["delivered"], False)
        r3 = watch(60)
        self.assertEqual((r3["routed"], r3["retried"]), ([], 1))
        self.assertEqual(calls, ["a", "b", "b", "b"], "a success is never repeated")
        self.assertEqual(rl.load_state()["outbox"], [])
        self.assertEqual(rl.load_state()["notes"][note]["delivered"], True, "a late delivery marks the round delivered")
        self.assertEqual(renders, [note], "retries reuse the rendered round")

    def test_undeliverable_event_is_dropped_after_max_attempts(self) -> None:
        sent, _ = self.routed(ok=False)
        for k in range(rl.MAX_ATTEMPTS + 2):
            self.watch(40 + 20 * k, sent)
        self.assertEqual(rl.load_state()["outbox"], [])
        self.assertEqual(len(sent.calls), rl.MAX_ATTEMPTS)

    def test_shell_hook_gets_json_on_stdin_and_env(self) -> None:
        out = self.v.tmp / "hook-out"
        cmd = f'cat > "{out}.json"; printf "%s|%s|%s" "$INKBACK_EVENT" "$INKBACK_ROUND" "$INKBACK_NOTE" > "{out}.env"'
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        rl.watch_once(self.v.root, now=at(0), renderer=fake_renderer, targets=[cmd])
        r = rl.watch_once(self.v.root, now=at(20), renderer=fake_renderer, targets=[cmd])
        self.assertTrue(r["routed"][0]["delivered"])
        ev = json.loads(Path(f"{out}.json").read_text())
        self.assertEqual((ev["event"], ev["note"], ev["round"]), ("ink", NOTE, 1))
        self.assertEqual(Path(f"{out}.env").read_text(), f"ink|1|{self.v.root / NOTE}")

    def test_failing_shell_hook_goes_to_the_outbox(self) -> None:
        self.assertFalse(rl.default_sender("exit 3", {"event": "ink"}))
        self.assertTrue(rl.default_sender("cat > /dev/null", {"event": "ink"}))

    def test_webhook_gets_a_json_post(self) -> None:
        got: list[dict] = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204 if len(got) == 1 else 500)
                self.end_headers()

            def log_message(self, *a) -> None:
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/ink"
        self.assertTrue(rl.default_sender(url, {"event": "ink", "round": 1}))
        self.assertFalse(rl.default_sender(url, {"event": "ink", "round": 2}), "a 5xx is a failed delivery")
        self.assertEqual([g["round"] for g in got], [1, 2])

    def test_env_vars_add_targets(self) -> None:
        old = {k: os.environ.get(k) for k in ("INKBACK_ON_INK", "INKBACK_WEBHOOK")}
        os.environ["INKBACK_ON_INK"] = "./hook.sh"
        os.environ["INKBACK_WEBHOOK"] = "https://example.invalid/x"
        try:
            self.assertEqual(rl.hook_targets(["./hook.sh"], None), ["./hook.sh", "https://example.invalid/x"])
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_queue_stamps_owner(self) -> None:
        self.v.write("plan.md", "# Plan\n\nship it\n")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "queue", "plan.md", "--owner", "codex"]), 0)
        fm = rl.fm_get(self.lines("plan.md"))
        self.assertEqual((fm["review_owner"], fm["review_status"], fm["review_round"]), ("codex", "waiting_for_ink", "0"))


class TestReplyInPlace(LoopCase):
    def test_callout_under_the_risk_line_keeps_every_stroke_exact(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        before = self.resolved_texts(note)
        res = rl.reply(note, "13-gram dry run: 19 of 4,750 prompts hit MATH-500 (0.4%).", self.ln(note),
                       vault=self.v.root, wait_s=0)
        chk = res["check"]
        self.assertEqual(chk["displaced"], 0)
        self.assertEqual(chk["after"], {"exact": chk["anchors"], "moved": 0, "clamped": 0}, "100% exact after the reply")
        self.assertEqual(chk["anchors"], 60)
        self.assertEqual(self.resolved_texts(note), before, "every stroke still sits on the same text")
        lines = self.lines(note)
        i = lines.index(RISK)
        self.assertEqual(lines[i + 1], "")
        self.assertEqual(lines[i + 2], "> [!note] Agent reply (r1)")
        self.assertEqual(lines[i + 3], "> 13-gram dry run: 19 of 4,750 prompts hit MATH-500 (0.4%).")
        self.assertEqual(lines[i + 4], "")
        self.assertEqual(lines[i + 5], "## Review status")
        self.assertIn("- [ ] Approve and launch run", lines)
        orig = FIX_MD.read_text().split("\n")
        self.assertEqual([t for t in lines if t in orig and t and not t.startswith("review_")],
                         [t for t in orig if t and not t.startswith("review_")], "no original line changed")
        self.assertEqual(rl.fm_get(lines)["review_status"], "answered")

    def test_char_and_text_ink_follow_their_words_through_edits(self) -> None:
        note = self.v.fixture()
        lines0 = pr.split_lines((self.v.root / note).read_text())
        i = lines0.index(LORA)
        self.add_stroke(note, "char1", LORA, char={"line": i, "ch": 3, "dx": 1.5, "dy": -2})
        self.set_mtime(self.ink_path(note), at(-60))
        old = json.loads(self.ink_path(note).read_text())

        def targets(lines: list[str], data: dict) -> dict:
            out = {}
            for st in data["strokes"]:
                r, _ = pr.resolve_anchor(lines, st["anchor"]["line"], st["anchor"]["hash"])
                if st.get("char"):
                    out[st["id"]] = lines[r + st["char"]["line"] - st["anchor"]["line"]]
                if st.get("text"):
                    out[st["id"]] = lines[r + st["text"]["endLine"] - st["anchor"]["line"]]
            return out

        want = targets(lines0, old)
        self.assertEqual(sorted(set(want.values())), sorted({LORA, RISK}))
        res = rl.reply(note, "`lr: 1e-5`. With full FT, 2e-5 overshoots on 8B.", self.ln(note, LR), kind="proposal",
                       vault=self.v.root, wait_s=0)
        self.assertEqual(res["check"]["displaced"], 0)
        got = targets(pr.split_lines((self.v.root / note).read_text()), json.loads(self.ink_path(note).read_text()))
        self.assertEqual(got, want, "a circled word stays circled")

    def test_blank_line_ink_below_the_reply_is_kept_by_reanchoring(self) -> None:
        note = self.v.fixture()
        lines = pr.split_lines((self.v.root / note).read_text())
        blank = lines.index("## Risk") - 1
        self.assertEqual(lines[blank], "")
        p = self.ink_path(note)
        d = json.loads(p.read_text())
        d["strokes"].append({"id": "blank1", "tool": "pen", "color": "ink", "size": 2,
                             "anchor": {"line": blank, "hash": pr.BLANK_HASH}, "xy": [800, 5, 20, 20]})
        p.write_text(json.dumps(d, separators=(",", ":")))
        self.set_mtime(p, at(-60))
        res = rl.reply(note, "ok", self.ln(note, LR), vault=self.v.root, wait_s=0)
        self.assertEqual(res["check"]["displaced"], 0)
        new = json.loads(p.read_text())
        moved = next(s for s in new["strokes"] if s["id"] == "blank1")
        new_lines = pr.split_lines((self.v.root / note).read_text())
        self.assertEqual(new_lines[moved["anchor"]["line"] - 1], lines[blank - 1], "same neighbour above")
        # negative control: the same edit without the sidecar rewrite displaces that stroke
        _, expected = rl.reanchor(lines, new_lines, d)
        stale = [r for r, _ in rl._resolve_all(new_lines, d)]
        self.assertGreater(sum(1 for a, b in zip(stale, expected) if a != b), 0)

    def test_fresh_ink_is_not_overwritten(self) -> None:
        note = self.v.fixture()
        p = self.ink_path(note)
        os.utime(p, None)  # the plugin just wrote it
        before = p.read_text()
        res = rl.reply(note, "ok", self.ln(note, LR), vault=self.v.root, wait_s=0)
        self.assertEqual(p.read_text(), before)
        self.assertIn("sidecar_skipped", res["check"])
        self.assertEqual(res["check"]["after"]["clamped"], 0, "hash search still finds every inked line")

    def test_fresh_ink_skip_names_the_quiet_window_not_a_change(self) -> None:
        note = self.v.fixture()
        os.utime(self.ink_path(note), None)
        res = rl.reply(note, "ok", self.ln(note, LR), vault=self.v.root, wait_s=0)
        self.assertIn("quiet window", res["check"]["sidecar_skipped"])
        self.assertNotIn("changed during", res["check"]["sidecar_skipped"])

    def test_reply_uses_the_configured_debounce(self) -> None:
        note = self.v.fixture()
        p = self.ink_path(note)
        (self.v.root / "inkback.toml").write_text("[watch]\ndebounce_s = 0\n")
        ctx = rl.Context(self.v.root)
        os.utime(p, None)
        res = rl.reply(note, "ok", self.ln(note, LR), wait_s=0, ctx=ctx)
        self.assertTrue(res["check"]["sidecar_rewritten"], res["check"].get("sidecar_skipped"))
        self.assertEqual(res["check"]["displaced"], 0)

    def test_list_item_reply_nests_inside_the_item(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        res = rl.reply(note, "Full FT with ZeRO-3 fits on 8xH100.", self.ln(note, LORA), kind="proposal",
                       vault=self.v.root, wait_s=0)
        lines = self.lines(note)
        i = lines.index(LORA)
        self.assertEqual(lines[i + 1], "  > [!tip] Proposed edit (r1)")
        self.assertEqual(lines[i + 2], "  > Full FT with ZeRO-3 fits on 8xH100.")
        self.assertTrue(lines[i + 3].startswith("- Data: 60% OpenMath-2"))
        self.assertEqual(res["check"]["displaced"], 0)

    def test_insertion_points(self) -> None:
        doc = ["---", "a: 1", "---", "para one", "para two", "## H", "", "```", "code", "```", "> q1", "> q2"]
        self.assertEqual(rl.insertion_point(doc, 1), (3, "", True, True), "frontmatter: after its closing line")
        self.assertEqual(rl.insertion_point(doc, 3), (5, "", True, True), "paragraph: after its last line")
        self.assertEqual(rl.insertion_point(doc, 5), (7, "", False, True), "heading then blank: after the blank")
        self.assertEqual(rl.insertion_point(doc, 8), (10, "", True, True), "inside a fence: after the fence")
        self.assertEqual(rl.insertion_point(doc, 10), (12, "", True, False), "quote at the end: after the quote")
        self.assertEqual(rl.insertion_point(["1. a", "   more", "2. b"], 0), (2, "   ", False, False))
        fenced = ["para", "", "```", "x", "", "y", "```", "after"]
        self.assertEqual(rl.insertion_point(fenced, 4), (7, "", True, True), "blank line in a fence: after the fence")
        unclosed = ["para", "```", "x", "", "y"]
        self.assertEqual(rl.insertion_point(unclosed, 3), (1, "", True, True), "fence never closes: above the fence")
        self.assertEqual(rl.insertion_point(unclosed, 1), (1, "", True, True), "ink on the open fence: above it")

    def test_reply_keeps_crlf_line_endings(self) -> None:
        note = self.v.fixture()
        p = self.v.root / note
        p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
        res = rl.reply(note, "Dedupe first.", self.ln(note), vault=self.v.root, wait_s=0)
        raw = p.read_bytes()
        self.assertIn(b"Dedupe first.\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""), "every line ending is still CRLF")
        self.assertEqual(res["check"]["displaced"], 0)

    def test_inserted_at_counts_frontmatter_the_reply_adds(self) -> None:
        note = "plain.md"
        self.v.write(note, f"# Plan\n\npara one\n\n{RISK}\n")
        ink = json.loads(FIX_INK.read_text())
        ink["strokes"] = []
        self.v.write(f"{pr.DEFAULT_INK_FOLDER}/{note}.json", json.dumps(ink))
        self.add_stroke(note, "s1", RISK)
        res = rl.reply(note, "Dedupe first.", 5, vault=self.v.root, wait_s=0)
        lines = self.lines(note)
        self.assertEqual(lines[0], "---", "the reply added review keys in new frontmatter")
        self.assertTrue(lines[res["inserted_at"] - 1].startswith("> [!"), lines[res["inserted_at"] - 1])

    def test_reply_is_idempotent_and_validates(self) -> None:
        note = self.v.fixture()
        rl.reply(note, "same", self.ln(note), vault=self.v.root, wait_s=0)
        text = (self.v.root / note).read_text()
        r2 = rl.reply(note, "same", self.ln(note), vault=self.v.root, wait_s=0)
        self.assertIsNone(r2["inserted_at"])
        self.assertEqual((self.v.root / note).read_text(), text)
        with self.assertRaises(pr.ReviewError):
            rl.reply(note, "x", 999, vault=self.v.root, wait_s=0)
        with self.assertRaises(pr.ReviewError):
            rl.reply(note, "", 3, vault=self.v.root, wait_s=0)

    def test_frontmatter_set_in_place_and_created(self) -> None:
        doc = ["---", "a: 1", "review_status: routed", "---", "x"]
        self.assertEqual(rl.fm_set(doc, {"review_status": "answered"}), ["---", "a: 1", "review_status: answered", "---", "x"])
        self.assertEqual(rl.fm_set(["x"], {"review_owner": "a:1"}), ["---", 'review_owner: "a:1"', "---", "x"])
        self.assertEqual(rl.fm_get(rl.fm_set(["x"], {"review_owner": "a:1"}))["review_owner"], "a:1")

    def test_cli_reply_and_approve(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--vault", str(self.v.root), "reply", note, "--after-line", str(self.ln(note)),
                           "--body", "Filter before train?", "--wait-s", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("ink check: 60 anchors, after edit exact 60, moved 0, clamped 0, displaced 0", out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "approve", note, "--note", "go"]), 0)
        self.assertIn("- [x] Approve and launch run", self.lines(note))


class TestRoundsAndApproval(LoopCase):
    def test_round1_reply_round2_reply_approve_archive(self) -> None:
        note = self.v.fixture()
        pr.queue(note, None, self.v.root, owner="claude-code")
        ink = self.ink_path(note)
        self.set_mtime(ink, at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.assertEqual(self.watch(20, sent)["routed"][0]["round"], 1)
        before = ink.read_text()
        rl.reply(note, "`lr: 1e-5` with full FT.", self.ln(note, LR), rnd=1, kind="proposal", vault=self.v.root, wait_s=0)
        self.assertNotEqual(ink.read_text(), before, "the reply re-pointed anchors in the sidecar")
        self.set_mtime(ink, at(30))
        self.assertEqual(self.watch(40, sent)["routed"], [], "the reply's own anchor rewrite is not new ink")
        self.assertEqual(self.watch(60, sent)["routed"], [])
        # round 2: the reviewer inks under the callout
        self.add_stroke(note, "r2a", "  > `lr: 1e-5` with full FT.")
        self.set_mtime(ink, at(70))
        self.assertEqual(self.watch(75, sent)["routed"], [])
        r = self.watch(100, sent)
        self.assertEqual(r["routed"][0]["round"], 2)
        ev = sent.calls[-1][1]
        self.assertEqual((ev["round"], ev["strokes"], ev["new_strokes"]), (2, 61, 1))
        self.assertIn("61 strokes (1 new since r1)", ev["prompt"])
        snap = (Path(rl.load_state()["notes"][note]["round_dir"]) / rl.SNAPSHOT).read_text().split("\n")
        rl.reply(note, "Filtered: 19 prompts dropped.", snap.index(RISK) + 1, rnd=2, vault=self.v.root, wait_s=0)
        lines = self.lines(note)
        self.assertIn("> [!note] Agent reply (r2)", lines)
        self.assertIn("- Round 1: answered (", "\n".join(lines))
        self.assertIn("- Round 2: answered (", "\n".join(lines))
        res = rl.approve(note, archive_ink=True, msg="go", vault=self.v.root)
        self.assertFalse(ink.exists(), "ink moved out of the vault")
        self.assertTrue(res["archived"].endswith("/r2.json"))
        self.assertTrue(Path(res["archived"]).is_file())
        self.assertTrue(res["queue_ticked"])
        lines = self.lines(note)
        self.assertEqual(rl.fm_get(lines)["review_status"], "approved")
        self.assertIn("- [x] Approve and launch run", lines)
        q = (self.v.root / "Review/Review-Queue.md").read_text()
        self.assertIn("- [x] [[specs/qwen3-8b-sft-r4|", q)
        self.assertEqual(self.watch(140, sent)["routed"], [])
        self.assertEqual(len(sent.calls), 2)

    def test_one_tap_checkbox_approval(self) -> None:
        note = self.v.fixture()
        pr.queue(note, None, self.v.root)
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        rl.reply(note, "answer", self.ln(note), vault=self.v.root, wait_s=0)
        self.assertEqual(self.watch(40, sent)["approved"], [], "box not ticked yet")
        p = self.v.root / note
        p.write_text(p.read_text().replace("- [ ] Approve and launch run", "- [x] Approve and launch run"))
        r = self.watch(60, sent)
        self.assertEqual(len(r["approved"]), 1)
        target, ev = sent.calls[-1]
        self.assertEqual((target, ev["event"], ev["round"], ev["owner"]), (HOOK, "approved", 1, "claude-code"))
        self.assertIn("ticked Approve", ev["prompt"])
        self.assertEqual(rl.fm_get(self.lines(note))["review_status"], "approved")
        self.assertEqual(self.watch(80, sent)["approved"], [], "approved once")
        self.assertEqual(len(sent.calls), 2)

    def test_two_replies_in_one_round_use_png_line_numbers(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        self.watch(0, sent)
        self.watch(20, sent)
        snap = (Path(rl.load_state()["notes"][note]["round_dir"]) / rl.SNAPSHOT).read_text().split("\n")
        rl.reply(note, "Full FT fits.", snap.index(LORA) + 1, kind="proposal", vault=self.v.root, wait_s=0)
        res = rl.reply(note, "Filter before train?", snap.index(RISK) + 1, vault=self.v.root, wait_s=0)
        self.assertEqual(res["mapped_from"], snap.index(RISK) + 1)
        lines = self.lines(note)
        i = lines.index(RISK)
        self.assertEqual(lines[i + 2], "> [!note] Agent reply (r1)")
        self.assertEqual(lines[i + 3], "> Filter before train?")
        self.assertEqual(lines[lines.index(LORA) + 2], "  > Full FT fits.")
        self.assertEqual(res["check"]["displaced"], 0)

    def test_unticked_box_on_untracked_note_is_ignored(self) -> None:
        self.v.write("other.md", "x\n\n## Review status\n- [x] Approve and go forward\n")
        sent = Sent()
        self.assertEqual(self.watch(0, sent)["approved"], [])

    def test_requeue_of_copied_note_is_not_duplicated(self) -> None:
        outside = self.v.tmp / "plan-z.md"
        outside.write_text("# Z\n")
        r1 = pr.queue(str(outside), None, self.v.root)
        r2 = pr.queue(str(outside), None, self.v.root)
        self.assertEqual(r1["note"], r2["note"])
        self.assertFalse(r2["added"])

    def test_footer_is_created_when_missing(self) -> None:
        out = rl.ensure_footer(["# Plan", "", "text", ""], "- Round 1: answered")
        self.assertEqual(out[-4:], ["", "## Review status", "- Round 1: answered", "- [ ] Approve and go forward"])
        self.assertEqual(rl.checkbox_state(out), False)
        self.assertEqual(rl.checkbox_state(rl.ensure_footer(out, None, tick=True)), True)


@unittest.skipUnless(HAVE_CHROME, "needs Chromium")
class TestLoopRender(LoopCase):
    def test_real_render_after_replies_keeps_ink_on_its_words(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        rl.reply(note, "`lr: 1e-5`.", self.ln(note, LR), kind="proposal", vault=self.v.root, wait_s=0)
        rl.reply(note, "Full FT with ZeRO-3.", self.ln(note, LORA), kind="proposal", vault=self.v.root, wait_s=0)
        rl.reply(note, "19 prompts overlap (0.4%).", self.ln(note), vault=self.v.root, wait_s=0)
        res = pr.render(note, self.v.tmp / "out", self.v.root)
        aj = json.loads(Path(res["anchored"]).read_text())
        self.assertEqual(aj["strokes"], 60)
        self.assertTrue(all(st == "exact" for c in aj["clusters"] for st in c["anchor_status"]))
        words = [{w["word"] for w in c["words_under"]} for c in aj["clusters"]]
        self.assertTrue(any({"lr:", "2e-5"} <= ws for ws in words), "the circle is still on lr: 2e-5")
        self.assertTrue(any({"LoRA", "r=32"} <= ws for ws in words), "the strike is still on LoRA r=32")
        hl = [h for c in aj["clusters"] for h in c["highlighted_text"]]
        self.assertEqual(hl, ["not been deduped against MATH-500"])


if __name__ == "__main__":
    unittest.main()

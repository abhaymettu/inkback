# Pencil Layer sidecar schema (verified from source)

Source: `https://github.com/standw7/pencil-layer`, shallow clone at commit `849a1825722b47b64518460bad8e7fec286e6591` (2026-11-20). All citations are `src/<file>:<line>` in that clone.

## Where the sidecar lives

- One JSON file per note: `<inkFolder>/<note vault path>.json`. Code: `sidecarPath(notePath, root) => \`${root}/${notePath}.json\`` (`src/store.ts:200-203`). The `.md` extension is kept: `Plans/Week 3.md` maps to `Attachments/Ink/Plans/Week 3.md.json` (README "Where your ink is stored", same example).
- No hashing of the path. Inverse mapping: strip `<root>/` and `.json` (`src/store.ts:255-261`).
- Default ink folder: `DEFAULT_INK_FOLDER = "Attachments/Ink"` (`src/settings.ts:183`). The user can change it; it is stored as `inkFolder` in the plugin's synced `data.json` (`src/settings.ts:59-60`, `:330`), which lives at `<vault>/.obsidian/plugins/pencil-layer/data.json` (plugin id `pencil-layer`, `manifest.json:2`). Folder sanitizing: `\` to `/`, empty and `.` segments dropped, hidden (`.`-prefixed) segments rejected to the default (`src/settings.ts:191-199`).
- A damaged sidecar is backed up as `.json.bak` before the next save (README). `inkback` ignores `.bak` files.

## Sync caveat (verified)

README, "Where your ink is stored and how sync works": "With **Obsidian Sync**, enable **Sync → "All other file types"** so the `.json` files are included." The ink folder must not be hidden (`.`-prefixed), because hidden folders are not indexed or synced (same section, and `src/settings.ts:186-198`).

## File format (version 2 on disk)

`serializeInkFile` always writes `INK_VERSION = 2` (`src/model.ts:201`, `:575-589`). Top level (`DiskInkFile`, `src/model.ts:549-555`):

| key | type | meaning |
|---|---|---|
| `version` | `2` (loader also reads `1`) | informational; point encoding is detected per stroke (`src/model.ts:157-168`) |
| `contentWidth` | number, px | width of `.cm-content` when drawn (`src/model.ts:163`) |
| `strokes` | `DiskStroke[]` | required array; missing or non-array makes the file malformed (`src/model.ts:478-481`) |
| `spaces` | `{id, after, height}[]` | optional drawing spaces, written only when non-empty (`src/model.ts:553-554`, `:581-587`) |
| `pages` | legacy (Stage J) | converted to spaces of `legacyPageHeight(contentWidth)` on load (`src/model.ts:193-198`, `:493-507`) |

### Stroke (`DiskStroke`, `src/model.ts:528-546`; parsed by `parseStroke`, `:372-415`)

| key | type | meaning |
|---|---|---|
| `id` | string | unique; duplicates regenerated (`:518`) |
| `tool` | `"pen"` or `"highlighter"` | anything else loads as `pen` (`src/model.ts:6`, `:386`) |
| `color` | `"ink"` or CSS color | `"ink"` = theme text color; on paper `PAPER_INK = #1a1a1a` (`src/inkColor.ts:17-18`). A pen hex color with relative luminance below 0.12 or above 0.9 also renders as `PAPER_INK`, so black and white pens stay legible on white; highlighters keep their color. Palette: pen `#FF0000 #03468F #F59A23 #93419C #007355 #F65353`, highlighter `#39FF14 #FFF01F #BC13FE #1F51FF` (`src/settings.ts:140-155`) |
| `size` | number px | ballpoint line width; notes/highlighter perfect-freehand size. Fallbacks 1.6 / 12 (`src/model.ts:214-215`, `:396`) |
| `style` | `"ball" "dashed" "dotted" "notes"` | pens only, missing means `ball`; `dotted` renders as dashed (`src/model.ts:16`, `:401`) |
| `anchor` | `{line, hash}` | 0-based line at save time + `hashLine` of its text (`src/model.ts:53-58`) |
| `xy` | int[] | v2 points: tenths of a px, first point absolute then deltas `[x0,y0,dx1,dy1,...]` (`src/model.ts:200-206`, `:324-349`) |
| `p` | int[] | optional pressure in hundredths, first absolute then deltas; only on freehand `notes` pens (`src/model.ts:557-566`) |
| `points` | `[x,y,p?][]` | v1 alternative to `xy` (`src/model.ts:315-322`, `:378-383`) |
| `shape` | `line arrow rectangle triangle polygon ellipse circle polyline arc parabola curve` | snapped shape; points are the clean outline (`src/model.ts:23-48`, `:402`) |
| `text` | `{ch, endLine, endCh}` | highlighter snapped to typed text; drawn as rects over the range instead of points; `endLine` resolved relative to the anchor (`src/model.ts:60-70`, `:353-361`) |
| `char` | `{line, ch, dx, dy}` | ink follows character `ch` of `line` (relative to the anchor); point origin = that char's rect top-left + (dx, dy) (`src/model.ts:72-85`, `:363-369`); never with `text` (`:407-411`) |
| `space` | string | id of a drawing space; points relative to (content left, space top) (`src/model.ts:133-139`) |

Coordinates: `x` relative to the left edge of `.cm-content`, `y` relative to the anchor line top (`src/model.ts:50-51`). Points with no pressure get 0.5 (`src/model.ts:208`).

### Drawing space (`src/model.ts:142-155`, `parseSpace` `:425-433`)

`{id, after: {line, hash} | "end", height}`; height clamped to [48, 50000] px (`src/model.ts:175-180`) and grown to hold its ink (`fitSpacesToInk`, `:706-714`). Shown after the LAST line of the Markdown block holding `after` (`blockEnds`, `src/spaces.ts:10-16`, `:68-120`); `end` spaces follow the last line, after line-anchored spaces there (`spaceSlots`, `src/spaces.ts:146-155`).

## Line anchoring

- `hashLine(text)`: FNV-1a 32-bit over the UTF-16 code units of `text.trim()`, printed in base 36 (`src/model.ts:227-239`).
- `resolveAnchor` (`src/model.ts:269-299`): (1) the saved line if its hash matches; (2) a blank-line hash never searches, it clamps; (3) else search outward nearest first, below before above on ties, up to 200 lines (`ANCHOR_SEARCH_RADIUS`, `:211`), skipping blank lines; (4) else clamp the saved line into the document.

## Rendering rules mirrored by `inkback render`

- Highlighters are drawn beneath pens, each group in file order; highlighter alpha 0.35, multiply on light paper (`src/inkRender.ts:25-26`, `:40-73`).
- Ballpoint/dashed: smooth quadratic-midpoint centerline (`curvePath`, `src/smoothing.ts:362-423`), straight segments for shapes (`polylinePath`, `:352-359`), round caps and joins, width = `size` (`src/inkRender.ts:59-65`).
- Dashed: dash `max(0.5, 7k - size)`, gap `5k + size`, `k = max(1, size/1.6)`, after dropping points closer than 1.5 px (`src/geometry.ts:55-69`, `src/smoothing.ts:58`, `:333-349`).
- Notes-style pens and freehand highlighters are filled perfect-freehand outlines in the plugin (`src/geometry.ts:104-130`); `inkback` approximates them as a round-capped centerline of width `size` (notes pens scaled by pressure). Positions match the plugin exactly; the plugin tapers the outline with pressure and inkback does not.

## Render output (`inkback render`)

`render` writes into its output folder (default `renders/<slug>-<hash>` under the state folder, one per note). `{slug}` is the lowercased filename stem; when the folder already holds another note's render under that stem, it is `<slug>-<hash>`, the first six hex digits of the SHA-1 of the vault-relative path.

| File | When |
|---|---|
| `{slug}.pN.png` | format `png`, `both`, or `auto` with Chromium found; 2x device scale |
| `{slug}.pN.svg` | format `svg`, `both`, or `auto` without Chromium |
| `{slug}.cN.png` / `.svg` | `--crops`: one horizontal band per cluster, `CROP_PAD` (28 px) above and below |
| `{slug}.render.html` | always; the page Chromium screenshots |
| `{slug}.anchored.json` | always |

Layout engines (`layout_engine` in anchored.json): `chromium` measures every line, word, character and range in a headless browser; `estimate` computes them from the text with fixed per-style advances and greedy word wrap, for machines without a browser; `custom` is a caller-supplied measurer. Anchors, line numbers and clusters come from the text model under every engine. Ink is placed on the same layout as the text, so marks stay on their words; under `estimate` the page geometry approximates Obsidian's.

`anchored.json` top-level keys: `note`, `sidecar`, `sidecar_exists`, `sidecar_sha256`, `sidecar_malformed`, `strokes_dropped`, `ink_version`, `layout_engine`, `formats`, `prior_strokes` (count of stroke ids from earlier rounds, `null` on a first render), `content_width`, `rendered_at`, `strokes`, `spaces[]`, `pages[]`, `clusters[]`.

`pages[]`: `{index, png, svg, lines: [first, last], y: [top, bottom], width_px, height_px}`; `png` or `svg` is `null` when that format was not written. `width_px` and `height_px` are the PNG size (2x) when PNGs were written, else the SVG size (1x).

`clusters[]` (strokes whose padded boxes touch, 10 px):

| Key | Meaning |
|---|---|
| `id` | `c1`, `c2`, ... in document order |
| `page` | page holding the cluster's top |
| `lines` | 1-based lines with words under the ink (falls back to `touches_lines`) |
| `touches_lines` | lines whose band the ink overlaps |
| `anchor_lines`, `anchor_status` | sidecar anchors after resolution: `exact`, `moved` or `clamped` |
| `in_space`, `after_line` | drawing-space id and the line it follows, for ink in a space |
| `position` | `over text`, `margin` or `drawing space` |
| `hints` | per stroke: `horizontal line`, `vertical line`, `text highlight`, `freehand`, ... |
| `tools`, `colors`, `stroke_ids` | from the sidecar |
| `new_strokes`, `new` | strokes not in `prior_strokes`; with prior ids given, earlier ink is drawn at 40% opacity |
| `bbox` | `[x, y, w, h]` in content coordinates |
| `words_under` | up to 40 `{word, line, ch}` under the cluster's box |
| `highlighted_text` | text under highlighter strokes snapped to typed text |
| `text` | `{line: snippet}` for the lines above |
| `crop` | `{y: [top, bottom], png, svg}` in page coordinates; file names `null` without `--crops` |

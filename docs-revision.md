# Native revision operations

`system(operation="revision", data={"action": ..., "drawing": "C:/full/path/copy.dwg", ...})`
uses the File IPC backend. The eight MCP tool names are unchanged. Reconnect an older
server process to acquire the new operations. The same implementation is available as
`python -m autocad_mcp.revision ACTION request.json --output receipt.json` on Windows.

Actions: `preflight` (drawing resource inventory), `read` (1–100 handles), `export_page` (1–500 records, offset, definitions flag),
`frames` (activate layouts for valid viewport IDs), `batch`, `plot`, `save`.
Each export page ends with a completion/count record; a complete snapshot requires
all contiguous pages from one unchanged drawing, including the definition pages.

A batch has `id`, `journal` (new Windows JSON path), and 1–7 `operations`. Every operation
has a change-list `item` and `kind`. Existing targets supply a `handle` and `expect`
map of DXF codes to old values; include type, space, layer, owner and relevant geometry.
Supported kinds:

- `attributes`: one existing INSERT, `attributes` and `expected_attributes` maps with
  the same 1–16 tag keys and string values. Tags are case-insensitive and must resolve
  uniquely. Preflight checks every old value and attribute layer before any batch
  mutation; native readback includes the block and all attached attributes. Use this
  to revise function, loop and alarm labels together without separate attribute calls.
- `text`: `expected_text`, `text`; works on TEXT, MTEXT and ATTRIB, including long MTEXT.
- `patch`: `set` DXF fields, every field present in `expect`; use `text` for MTEXT content.
  DXF 6 selects a loaded linetype or ByLayer/ByBlock; native preflight refuses unknown
  names before any batch mutation. DXF 48 accepts a finite positive entity linetype
  scale. Supply the old values explicitly, including `null` for an absent field.
  Inspect the displayed pattern with the drawing's LTSCALE and viewport settings.
  DXF 370 supports standard lineweights in hundredths of a millimetre, including
  ByLayer (-1), ByBlock (-2) and Default (-3). Invalid weights are refused in both
  Python and LISP. Preserve effective plotted appearance when moving between layers.
- `scale`: absolute positive `target`; expected XYZ scales, uniform absolute scale only.
- `rotate`: INSERT only; absolute `target` radians in [0, 2π), expected DXF 10/50/210.
  Normal must be (0,0,1). Rotates the block and attached attributes about the unchanged
  insertion point; preserves signed scales. Locked attribute layers are refused during
  preflight. Verify attribute positions and connected ports in native readback/screenshots.
- `move`, `copy`: explicit `delta`; `erase`: captures original bounds in the journal.
- `line`: `space`, `layer`, `start`, `end`; `polyline`: `space`, `layer`, `points`, `closed`.
- `vertices`: straight planar LWPOLYLINE only; `expected_points`, `points` (2D coordinates).
- `split-line`: expected endpoints and ordered `gap` points; retains line appearance.
- `insert`: existing block `name`, `position`, `scale`, `rotation` in radians, `space`,
  `layer`, optional `attributes` map; every requested attribute must exist uniquely.
- `mtext`: `position`, `width`, `height`, `text`, `space`, `layer`, optional `style`.
- `cloud`: `space`, `layer`, positive `arc`, `text_height`, `revision`, and either 2D
  `min`/`max` for a rectangle or `points` for a simple orthogonal polygon (4–32 vertices).
  Creates an outward arc polyline, separate triangle and revision text. Optional
  `marker_position: [x,y]` places the revision text's alignment point independently;
  the triangle is centered around that point using `text_height`.
  The compiler rejects nonfinite geometry, diagonal/zero-length edges, intersections
  and outlines requiring more than 4096 arcs, and normalizes winding before dispatch.

Use `autocad_mcp.revision.expected_state(entity)` with a native readback to form the
geometry/identity precondition map. It retains the **first** occurrence of repeated DXF
codes, matching AutoLISP `assoc`; `dict(entity["dxf"])` incorrectly keeps the last
polyline vertex. Supply `expected_text` separately for text edits, and include any
additional old DXF fields being patched.

For cloud coverage, `cloud_covers_bounds(points, lo, hi)` checks the entire target
rectangle against the polygon, including concave cutouts. A polygon's bounding box
does **not** establish coverage. This conservative helper uses the inner straight
outline; inspect native arc readback and screenshots as well. It does not identify
which drawing objects require clouds or establish visual clearance automatically.

The journal records pre-state and native readback. It is not an automatic rollback.
Inspect any interrupted entry and created handles before proceeding; never replay a
batch with a different journal path to bypass duplicate protection. Take and inspect
a screenshot after each batch. Verify saved results independently.

`preflight` reports each layout's `style_status` (`available`, `missing`,
`unverified`, or `not_required`) and each text style's requested font/bigfont,
resolved paths and status. Extensionless SHX/TTF names are checked with their
extensions; Windows system and per-user Fonts directories are also checked for
bare TrueType filenames. An unresolved font is evidence to investigate, not proof it is used
on the plotted sheet: unused styles are included, and font mapping, embedded
MTEXT overrides, shape linetypes and substituted glyph fidelity are not qualified.

`plot` uses a named `layout` and a new `path`, preserving its PC3/media/CTB settings.
Before plotting it checks an enabled, assigned CTB/STB against AutoCAD's refreshed
plot-style catalog, not `findfile` (plot-style search paths can differ). Missing
styles fail with `PLOT_STYLE_MISSING`; a catalog that cannot be queried fails with
`PLOT_STYLE_UNVERIFIED`. Neither case creates an output. Restore the resource or
deliberately change the layout setting before retrying. Disabled/unassigned styles
do not block. The receipt includes font evidence.

The catalog refresh can reset a layout's paper units, media, scale and placement to
the device defaults (field case 2026-12-05: an A1 mm sheet plotted in inches, one
line on the page, reported ok). Every caller of the catalog read (`plot`, `preflight`,
inventory, export) reads those settings before the refresh and puts back any that
moved (`settings_restored`). Computed values are not restored: the custom scale under
a standard scale, the standard scale under a custom one, the origin of a centred plot.
A setting that will not return fails `PLOT_SETTINGS_NOT_RESTORED: <keys>`
(PLOT_SETTINGS_RULE).

Before plotting a paper layout as its layout at 1:1 or a custom scale, `plot` sizes its
plottable content: visible entities other than viewports on layers that are on, thawed,
plottable and not Defpoints. Content that fits the sheet reports `extents_check: pass`.
Inch paper units on content that fits the sheet only in mm, with fewer than half the
entities on the inch sheet, fail `PLOT_PAPER_UNITS_MISMATCH` with no PDF. Any other
overflow (notes beside the sheet, a title block at the paper edge) reports
`overflow` and plots. Model, fit-to-paper and other scales report `skipped` without a
scan (PLOT_PAPER_UNITS_RULE).

After plotting, the PDF's page content and form XObjects are decoded (Flate, ASCII85,
ASCIIHex) and their paint, text-showing, `Do`, `sh` and `BI` operators counted; clip
paths, strings, comments and inline image data do not count. A `pass` layout needs a
quarter of its plottable entities, any other plot one. Fewer fails `PLOT_OUTPUT_BLANK`
with the counts and the PDF is renamed `*.blank.pdf` (`blank_path`), so no blank file
stays at the deliverable path (PLOT_RENDER_RULE). The field blank counted 1; the good
PID sheets 16,594 to 26,098. `rendering_verified` is true only on that pass; it means
the sheet drew, not that fonts, lineweights or glyphs are correct.

`layer.create` leaves an existing layer unchanged, even if color/linetype arguments
are supplied, and returns `created: false, existed: true`. Use `layer.set_properties`
for intentional restyling. This matches the headless backend's no-op behavior.

`save` honors `format` with or without a new `path`; its default `48` writes
AutoCAD 2010. Omitting `path` saves the verified active copy through `SaveAs` with
that format. An explicit destination must not already exist. Verify the saved
file's version bytes (`AC1024` for 2010); an ordinary `drawing.save`/QSAVE can use
the application's newer default. Older-format custom-object dialogs may require inspection.
Never acknowledge an unseen dialog or convert/explode custom objects implicitly.

## Desktop and uncertain completion

All new File IPC clients share an OS lease in the IPC directory. They retain request
intent and completion receipts; timeout blocks new dispatches and never sends ESC.
Older already-running clients do not acquire this lease: serialize them explicitly
or reconnect before editing. Coordinate human use of the same desktop separately.

`system(operation="desktop")` observes windows and pending receipts without dispatch.
For a session unable to initialize, use `python -m autocad_mcp.desktop observe`.
`desktop screenshot --request window.json --output capture.png` captures the specified
`hwnd`, including a modal dialog. `desktop button --request button.json` posts BM_CLICK
only after matching the exact dialog HWND, child button HWND, PID, title and text.
No global keyboard injection, default dialog answers or automatic cancellation.

After reconciling a late result, `system(operation="acknowledge",data={"request_id":...})`
or `desktop acknowledge --request request.json` archives that exact completion and
releases the uncertainty hold. Missing completion evidence stays held; inspect the
window and drawing before manual recovery. A timeout is never proof of no mutation.

`revision compile request.json --lisp-path C:/.../revision_tools.lsp --output batch.lsp`
compiles safely quoted data on WSL for an existing `system.execute_lisp` session.
This compatibility route still requires manual client serialization and timeout checks.

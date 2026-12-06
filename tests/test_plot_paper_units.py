"""Blank-plot defect (field case 2026-12-05): PLOT_SETTINGS_RULE, PLOT_PAPER_UNITS_RULE, PLOT_RENDER_RULE.

The device refresh in plot-work reset an A1 mm sheet's paper units to inches; the PDF drew one line and the
tool reported ok. Python checks the PDF; the LISP is checked by its text (AutoLISP cannot run offline) and
natively by tests/native/resources.lsp pcad-test:plot-units. Measured on the field PDFs with this counter: the
blank K53 PID-01 counts 1; the six good K53/K43 PID sheets count 16,594 to 26,098.
"""

import base64
import json
import re
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from autocad_mcp.backends.base import CommandResult
from autocad_mcp.lisp_preflight import validate
from autocad_mcp.revision import pdf_draw_operators, execute

ROOT = Path(__file__).resolve().parents[1]
TOOLS = (ROOT / "lisp-code" / "revision_tools.lsp").read_text(encoding="utf-8")
NATIVE = (ROOT / "tests" / "native" / "resources.lsp").read_text(encoding="utf-8")

# The field PDF's only content stream (K53 PID-01, 1979 bytes): the border's lower-left corner.
BLANK = (b"\n0.12 0 0 0.12 0 0 cm\n\nq\n0 0 m\n19866 0 l\n19866 14031 l\n0 14031 l\n0 0 l W n\n"
         b"0 0 0 RG\n0 0 0 rg\n /DeviceGray CS\n/GT255 gs\n17 w\r\n1 j\r\n1 J /OC /oc2 BDC\n\n"
         b"19865 5999 m\n11999 5999 l\n11999 14030 l\nS EMC\nQ")


def pdf(*streams, compress=True):
    out = b"%PDF-1.7\n"
    for i, body in enumerate(streams, 1):
        data = zlib.compress(body) if compress else body
        flt = b"/Filter /FlateDecode " if compress else b""
        out += b"%d 0 obj\n<< %s/Length %d >>\nstream\n" % (i, flt, len(data)) + data + b"\nendstream\nendobj\n"
    return out + b"%%EOF\n"


def sheet(lines=500, texts=40):
    body = b"".join(b"%d 0 m\n%d 10 l\nS\n" % (i, i + 5) for i in range(lines))
    body += b"BT /F1 3 Tf " + b"".join(b"(TAG %d m3/h) Tj\n" % i for i in range(texts)) + b"ET\n"
    return body


def test_field_blank_counts_its_one_stroke():
    assert pdf_draw_operators(pdf(BLANK)) == 1


def test_clip_paths_are_not_drawing():
    assert pdf_draw_operators(pdf(b"q 0 0 100 100 re W n Q\n", b"q 0 0 m 10 0 l 10 10 l W* n Q\n")) == 0


def test_operators_counted_in_compressed_and_raw_streams():
    assert pdf_draw_operators(pdf(sheet(500, 40))) == 540
    assert pdf_draw_operators(pdf(sheet(10, 0), compress=False)) == 10
    assert pdf_draw_operators(pdf(b"10 10 100 50 re f\n/Im1 Do\n", sheet(3, 2))) == 7


def test_string_literals_hex_strings_and_comments_are_not_operators():
    body = b"BT (0.3-0.5 m ABOVE \\) S re Tj) Tj (nested (S) f) Tj <53> Tj % S f Tj\nET\n"
    assert pdf_draw_operators(pdf(body)) == 3


def test_chained_filters_are_decoded_and_others_skipped():
    data = base64.a85encode(zlib.compress(sheet(20, 0))) + b"~>"
    stream = b"1 0 obj\n<< /Filter [/ASCII85Decode /FlateDecode] /Length %d >>\nstream\n" % len(data) + data + b"\nendstream\nendobj\n"
    lzw = b"2 0 obj\n<< /Filter /LZWDecode /Length 3 >>\nstream\nS S\nendstream\nendobj\n"
    assert pdf_draw_operators(b"%PDF-1.7\n" + stream + lzw) == 20


def test_fonts_images_and_inline_image_data_are_not_scanned():
    font = b"1 0 obj\n<< /Length1 9 /Length 9 >>\nstream\nS S S S S\nendstream\nendobj\n"
    image = b"2 0 obj\n<< /Subtype /Image /Length 9 >>\nstream\nf f f f f\nendstream\nendobj\n"
    inline = b"3 0 obj\n<< /Length 40 >>\nstream\nBI /W 2 /H 1 ID S f Tj EI\n0 0 m 1 1 l S\nendstream\nendobj\n"
    assert pdf_draw_operators(b"%PDF-1.7\n" + font + image + inline) == 2


def backend_for(payload):
    backend = AsyncMock(name="backend")
    backend.name = "file_ipc"
    backend.execute_lisp.return_value = CommandResult(ok=True, payload=json.dumps(payload), receipt={"request_id": "r1"})
    return backend


def plot_data(path):
    return {"drawing": "C:/work/a.dwg", "layout": "PID-01", "path": str(path)}


def lisp_payload(path, **extra):
    return {"path": str(path), "layout": "PID-01", "bytes": path.stat().st_size, "rendering_verified": False, **extra}


async def test_blank_layout_plot_is_refused_and_moved_off_the_deliverable_path(tmp_path):
    out = tmp_path / "K53-PID-001.pdf"
    out.write_bytes(pdf(BLANK))
    backend = backend_for(lisp_payload(out, extents_check="pass", plottable_entities=434))
    result = await execute(backend, "plot", plot_data(out))
    assert not result.ok
    assert result.error.startswith("PLOT_OUTPUT_BLANK: 1 drawing operators for 109 required (434 plottable entities")
    assert result.payload["rendering_verified"] is False
    assert result.payload["draw_operators"] == 1 and result.payload["draw_operators_required"] == 109
    assert result.receipt == {"request_id": "r1"}
    assert not out.exists(), "no blank file stays at the deliverable path"
    assert (tmp_path / "K53-PID-001.blank.pdf").exists() and result.payload["blank_path"].endswith(".blank.pdf")
    backend.execute_lisp.assert_awaited_once()


async def test_drawn_layout_plot_is_verified(tmp_path):
    out = tmp_path / "good.pdf"
    out.write_bytes(pdf(sheet(500, 40)))
    result = await execute(backend_for(lisp_payload(out, extents_check="pass", plottable_entities=434)), "plot", plot_data(out))
    assert result.ok
    assert result.payload["rendering_verified"] is True
    assert result.payload["draw_operators"] == 540


async def test_fewer_operators_than_a_quarter_of_the_entities_is_refused(tmp_path):
    out = tmp_path / "sparse.pdf"
    out.write_bytes(pdf(sheet(108, 0)))
    result = await execute(backend_for(lisp_payload(out, extents_check="pass", plottable_entities=434)), "plot", plot_data(out))
    assert not result.ok and result.error.startswith("PLOT_OUTPUT_BLANK")


@pytest.mark.parametrize("extents", ["skipped", "overflow"])
async def test_unchecked_or_overflowing_extents_need_one_operator(tmp_path, extents):
    out = tmp_path / "model.pdf"
    out.write_bytes(pdf(sheet(1, 0)))
    result = await execute(backend_for(lisp_payload(out, extents_check=extents, plottable_entities=9000)), "plot", plot_data(out))
    assert result.ok and result.payload["draw_operators_required"] == 1
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(pdf(b"q 0 0 841 594 re W n Q\n"))
    result = await execute(backend_for(lisp_payload(empty, extents_check=extents)), "plot", plot_data(empty))
    assert not result.ok and result.error.startswith("PLOT_OUTPUT_BLANK: 0 drawing operators for 1 required")


async def test_unreadable_pdf_is_refused(tmp_path):
    missing = tmp_path / "gone.pdf"
    backend = backend_for({"path": str(missing), "layout": "PID-01", "extents_check": "pass", "plottable_entities": 3})
    result = await execute(backend, "plot", plot_data(missing))
    assert not result.ok and result.error.startswith("PLOT_OUTPUT_UNREADABLE")
    assert result.payload["rendering_verified"] is False


@pytest.mark.parametrize("error", [
    "PLOT_PAPER_UNITS_MISMATCH: content 20.0,10.0 to 831.0,584.0 fits the sheet 33.1 x 23.4 only in mm; "
    "the layout's paper units are inches",
    "PLOT_SETTINGS_NOT_RESTORED: units",
])
async def test_lisp_refusals_pass_through_without_a_pdf_check(error):
    backend = AsyncMock(name="backend")
    backend.name = "file_ipc"
    backend.execute_lisp.return_value = CommandResult(ok=True, payload=json.dumps({"ok": False, "error": error}))
    result = await execute(backend, "plot", {"drawing": "C:/work/a.dwg", "layout": "PID-01", "path": "C:/work/a.pdf"})
    assert not result.ok and result.error == error
    backend.execute_lisp.assert_awaited_once()


def body_of(name, text=TOOLS):
    start = text.index(f"(defun {name} ")
    nxt = text.find("\n(defun ", start + 1)
    return text[start: nxt if nxt != -1 else len(text)]


def test_every_device_refresh_caller_restores_the_settings():
    check = body_of("pcad:plot-style-check")
    order = [check.index(x) for x in ("(pcad:plot-settings lo)", "'pcad:plot-style-names", "(pcad:plot-settings-put lo saved)")]
    assert order == sorted(order)
    assert '"settings_restored"' in check
    assert "RefreshPlotDeviceInfo" in body_of("pcad:plot-style-names"), "the refresh the rule guards against"
    refreshes = [m.start() for m in re.finditer(r"\(vla-RefreshPlotDeviceInfo", TOOLS)]
    assert len(refreshes) == 1, "the only refresh is the one plot-style-check wraps"
    for caller in ("pcad:layouts", "pcad:plot-work"):
        assert "(pcad:plot-style-check lo)" in body_of(caller)


def test_plot_work_checks_units_before_plotting():
    work = body_of("pcad:plot-work")
    order = [work.index(s) for s in ("(pcad:plot-style-check lo)", "(pcad:extents-check doc lo)", "vla-PlotToFile")]
    assert order == sorted(order)
    assert '(assoc "settings_restored" style-check)' in work
    assert '"plottable_entities"' in work and '"extents_check"' in work


def test_restore_skips_computed_values_and_orders_the_scale_flag_first():
    keys = re.findall(r'\(cons "(\w+)"', body_of("pcad:plot-settings"))
    assert keys == ["media", "units", "rotation", "type", "custom", "use_standard", "standard", "center", "origin"]
    order = body_of("pcad:plot-settings-keys")
    assert order.index('"use_standard"') < order.index("'(\"standard\")") < order.index("'(\"custom\")")
    assert "'(\"origin\")" in order and '"center"' in order
    put = body_of("pcad:plot-settings-put")
    assert "pcad:plot-settings-pick" in put and '"PLOT_SETTINGS_NOT_RESTORED: "' in put
    one = body_of("pcad:plot-setting-put")
    for setter in ("vla-put-CanonicalMediaName", "vla-put-PaperUnits", "vla-put-PlotRotation", "vla-put-PlotType",
                   "vla-SetCustomScale", "vla-put-UseStandardScale", "vla-put-StandardScale", "vla-put-CenterPlot",
                   "vla-put-PlotOrigin"):
        assert setter in one


def test_units_rule_refuses_only_a_mismatch_and_skips_what_never_plots():
    size = body_of("pcad:sheet-size")
    assert "25.4" in size and "(= (vla-get-StandardScale lo) 16) 1.0" in size
    check = body_of("pcad:extents-check")
    assert '"PLOT_PAPER_UNITS_MISMATCH: content "' in check and "(pcad:box-fits mn mx sheet 25.4)" in check
    assert "(= (vla-get-PaperUnits lo) 0)" in check and "pcad:boxes-on-sheet" in check
    assert '"overflow"' in check and '"skipped"' in check
    assert check.index("(pcad:sheet-size lo)") < check.index("(pcad:layout-content doc lo)"), "no scan unless checked"
    content = body_of("pcad:layout-content")
    for item in ('"AcDbViewport"', '"DEFPOINTS"', "vla-get-Visible", "cache"):
        assert item in content


def test_lisp_passes_preflight_and_native_qualification_covers_the_case():
    validate(TOOLS)
    validate(NATIVE)
    native = body_of("pcad-test:plot-units", NATIVE)
    for label in ("mm content on an inch sheet is refused", "units refusal writes no PDF",
                  "paper units survive the device refresh", "plottable entities counted for the PDF check",
                  "moved settings are put back", "preflight leaves the layout's plot settings",
                  "inventory leaves the layout's plot settings"):
        assert label in native


def test_layout_sheet_restores_origin_but_not_centring():
    """Qualification 2026-12-05: AutoCAD LT 2027 refuses CenterPlot on a layout-type sheet ("Invalid input")."""
    keys = body_of("pcad:plot-settings-keys")
    start = keys.rindex("(if ", 0, keys.index('(= (cdr (assoc "type" saved)) 5)'))
    depth, end = 0, start
    for end, ch in enumerate(keys[start:], start):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0:
            break
    guarded, outside = keys[start:end + 1], keys[:start] + keys[end + 1:]
    layout_branch = guarded[guarded.index("5)") + 2: guarded.index("(cons \"center\"")]
    assert "'(\"origin\")" in layout_branch and '"center"' not in layout_branch, "acLayout: origin kept, no centring"
    assert '"center"' in guarded and '"center"' not in outside and '"origin"' not in outside
    native = body_of("pcad-test:plot-units", NATIVE)
    assert "vla-put-CenterPlot" not in native, "the native setup must not put CenterPlot on its layout sheet"
    assert "a layout-type sheet restores its origin but not its centring" in native
    assert native.count("(pcad-test:check ") == 12
    harness = (ROOT / "scripts" / "qual" / "qualify.py").read_text(encoding="utf-8")
    assert 'p.get("count") == 12, "native plot-units checks 12/12"' in harness
    assert '"real sheet: extents check passes"' in harness

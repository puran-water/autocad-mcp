"""Blank-plot defect (field case 2026-12-05): PLOT_SETTINGS_RULE, PLOT_EXTENTS_RULE, PLOT_RENDER_RULE.

The device refresh in plot-work reset an A1 mm sheet's paper units to inches; the PDF drew one line and the
tool reported ok. Python checks the PDF; the LISP is checked by its text (AutoLISP cannot run offline) and
natively by tests/native/resources.lsp pcad-test:plot-units.
"""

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
        out += b"%d 0 obj\n<< /Length %d >>\nstream\n" % (i, len(data)) + data + b"\nendstream\nendobj\n"
    return out + b"%%EOF\n"


def sheet(lines=500, texts=40):
    body = b"".join(b"%d 0 m\n%d 10 l\nS\n" % (i, i + 5) for i in range(lines))
    body += b"BT /F1 3 Tf " + b"".join(b"(TAG %d m3/h) Tj\n" % i for i in range(texts)) + b"ET\n"
    return body


def test_field_blank_counts_almost_nothing():
    assert pdf_draw_operators(pdf(BLANK)) == 2


def test_operators_counted_in_compressed_and_raw_streams():
    assert pdf_draw_operators(pdf(sheet(500, 40))) == 540
    assert pdf_draw_operators(pdf(sheet(10, 0), compress=False)) == 10
    assert pdf_draw_operators(pdf(b"10 10 100 50 re f\n/Im1 Do\n", sheet(3, 2))) == 7


def test_string_literals_are_not_operators():
    body = b"BT (0.3-0.5 m ABOVE \\) m re Tj) Tj (nested (m) re) Tj ET\n"
    assert pdf_draw_operators(pdf(body)) == 3


def backend_for(payload):
    backend = AsyncMock(name="backend")
    backend.name = "file_ipc"
    backend.execute_lisp.return_value = CommandResult(ok=True, payload=json.dumps(payload), receipt={"request_id": "r1"})
    return backend


def plot_data(path):
    return {"drawing": "C:/work/a.dwg", "layout": "PID-01", "path": str(path)}


def lisp_payload(path, **extra):
    return {"path": str(path), "layout": "PID-01", "bytes": path.stat().st_size, "rendering_verified": False, **extra}


async def test_blank_layout_plot_is_refused_with_counts(tmp_path):
    out = tmp_path / "blank.pdf"
    out.write_bytes(pdf(BLANK))
    backend = backend_for(lisp_payload(out, extents_check="pass", plottable_entities=434))
    result = await execute(backend, "plot", plot_data(out))
    assert not result.ok
    assert result.error.startswith("PLOT_OUTPUT_BLANK: 2 drawing operators for 434 plottable entities")
    assert result.payload["rendering_verified"] is False
    assert result.payload["draw_operators"] == 2 and result.payload["draw_operators_required"] == 434
    assert result.receipt == {"request_id": "r1"}
    assert out.exists(), "the refused PDF is left for inspection"
    backend.execute_lisp.assert_awaited_once()


async def test_drawn_layout_plot_is_verified(tmp_path):
    out = tmp_path / "good.pdf"
    out.write_bytes(pdf(sheet(500, 40)))
    result = await execute(backend_for(lisp_payload(out, extents_check="pass", plottable_entities=434)), "plot", plot_data(out))
    assert result.ok
    assert result.payload["rendering_verified"] is True
    assert result.payload["draw_operators"] == 540


async def test_fewer_operators_than_entities_is_refused(tmp_path):
    out = tmp_path / "sparse.pdf"
    out.write_bytes(pdf(sheet(100, 0)))
    result = await execute(backend_for(lisp_payload(out, extents_check="pass", plottable_entities=434)), "plot", plot_data(out))
    assert not result.ok and result.error.startswith("PLOT_OUTPUT_BLANK")


async def test_unchecked_extents_need_one_operator(tmp_path):
    out = tmp_path / "model.pdf"
    out.write_bytes(pdf(sheet(1, 0)))
    result = await execute(backend_for(lisp_payload(out, extents_check="skipped", plottable_entities=9000)), "plot", plot_data(out))
    assert result.ok and result.payload["draw_operators_required"] == 1
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(pdf(b"q Q\n"))
    result = await execute(backend_for(lisp_payload(empty, extents_check="skipped")), "plot", plot_data(empty))
    assert not result.ok and result.error.startswith("PLOT_OUTPUT_BLANK: 0 drawing operators for 1")


async def test_unreadable_pdf_is_refused(tmp_path):
    missing = tmp_path / "gone.pdf"
    backend = backend_for({"path": str(missing), "layout": "PID-01", "extents_check": "pass", "plottable_entities": 3})
    result = await execute(backend, "plot", plot_data(missing))
    assert not result.ok and result.error.startswith("PLOT_OUTPUT_UNREADABLE")
    assert result.payload["rendering_verified"] is False


@pytest.mark.parametrize("error", [
    "PLOT_EXTENTS_OFF_SHEET: content 20.0,10.0 to 831.0,584.0 against sheet 33.1 x 23.4 (paper units 0)",
    "PLOT_SETTINGS_NOT_RESTORED",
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


def test_plot_work_restores_settings_around_the_refresh_and_checks_extents_first():
    work = body_of("pcad:plot-work")
    order = [work.index(s) for s in (
        "(setq saved (pcad:plot-settings lo))",
        "(pcad:plot-style-check lo)",
        "(pcad:plot-settings-put lo saved)",
        "(pcad:extents-check doc lo)",
        "vla-PlotToFile",
    )]
    assert order == sorted(order)
    assert '"plottable_entities"' in work and '"extents_check"' in work and '"settings_restored"' in work
    assert "RefreshPlotDeviceInfo" in body_of("pcad:plot-style-names"), "the refresh the rule guards against"


def test_settings_cover_units_media_scale_and_placement():
    keys = re.findall(r'\(cons "(\w+)"', body_of("pcad:plot-settings"))
    assert keys == ["media", "units", "rotation", "type", "custom", "use_standard", "standard", "center", "origin"]
    put = body_of("pcad:plot-settings-put")
    for setter in ("vla-put-CanonicalMediaName", "vla-put-PaperUnits", "vla-put-PlotRotation", "vla-put-PlotType",
                   "vla-SetCustomScale", "vla-put-UseStandardScale", "vla-put-StandardScale", "vla-put-CenterPlot",
                   "vla-put-PlotOrigin"):
        assert setter in put
    assert '"PLOT_SETTINGS_NOT_RESTORED"' in put


def test_extents_rule_converts_inches_and_skips_unchecked_scales():
    size = body_of("pcad:sheet-size")
    assert "25.4" in size and "(= (vla-get-StandardScale lo) 16) 1.0" in size
    check = body_of("pcad:extents-check")
    assert '"PLOT_EXTENTS_OFF_SHEET: content "' in check and '"skipped"' in check and "0.02" in check
    assert '"AcDbViewport"' in body_of("pcad:layout-content")


def test_lisp_passes_preflight_and_native_qualification_covers_the_case():
    validate(TOOLS)
    validate(NATIVE)
    native = body_of("pcad-test:plot-units", NATIVE)
    for label in ("mm content on an inch sheet is refused", "off-sheet refusal writes no PDF",
                  "paper units survive the device refresh", "plottable entities counted for the PDF check"):
        assert label in native

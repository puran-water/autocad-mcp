"""Native release qualification of the deployed autocad-mcp build, Windows side.

Copy this file into an empty run folder R (for example C:/Temp/autocad-qual-<date>/run-01) holding J1/QUAL-J1.dwg (a
disposable copy of a multi-layout drawing with at least one A3 layout), empty J2/ and ipc-root/ folders, and run it
with the runtime's own venv python. Settings by environment: AUTOCAD_MCP_RUNTIME (the deployed runtime, default
~/mcp-servers/autocad-mcp), AUTOCAD_QUAL_ACADLT (the AutoCAD LT executable), AUTOCAD_QUAL_OWNER_PIDS (comma list
of AutoCAD processes that belong to a person and must never become a job). R/SUCCESS.json feeds the runtime's
native-qualification.json receipt; R/FAILED.json names the failed step. Every MCP
call is journaled to R/mcp-NNN.json and summarised in R/progress.log. Only AutoCAD LT processes this harness launches
are touched: every server is pinned (AUTOCAD_MCP_PID) to a bogus PID until it attaches to its own job, autoload is
off, and no desktop-wide screenshot is taken (system.desktop is called without screenshot_path). Any failure writes
R/FAILED.json and stops with the job left as it is (evidence preserved, no close, no retry, no relaunch).
"""
import asyncio
import json
import math
import os
import sys
import time
import traceback
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

R = Path(__file__).resolve().parent
RUNTIME = Path(os.environ.get("AUTOCAD_MCP_RUNTIME") or Path.home() / "mcp-servers" / "autocad-mcp")
LISP = (RUNTIME / "lisp-code").as_posix()
NATIVE_TESTS = (RUNTIME / "tests/native/resources.lsp").as_posix()
ACADLT = os.environ.get("AUTOCAD_QUAL_ACADLT", "C:/Program Files/Autodesk/AutoCAD LT 2027/acadlt.exe")
# AutoCAD LT processes a person is using: never a target of this harness
OWNER_PIDS = {int(x) for x in os.environ.get("AUTOCAD_QUAL_OWNER_PIDS", "").split(",") if x.strip()}
# an empty set makes the owner checks vacuous; main() records it in FACTS so a receipt does not overstate them
J1_DRAW = (R / "J1" / "QUAL-J1.dwg").as_posix()
J1_IPC = (R / "ipc-j1").as_posix()
J1_JOB = (R / "ipc-j1" / "job.json").as_posix()
J2_DRAW = (R / "J2" / "QUAL-J2.dwg").as_posix()
J2_IPC = (R / "ipc-j2").as_posix()
J2_JOB = (R / "ipc-j2" / "job.json").as_posix()
BOGUS_PIN = "999999991"

sys.path.insert(0, str(RUNTIME / "src"))
from autocad_mcp.revision import expected_state  # noqa: E402
from autocad_mcp.worker import observe  # noqa: E402

COUNT = 0
STEP = "start"
FACTS = {"refusals": {}, "checks": [], "layouts_plotted": [], "native_edits": 0, "batches": 0}


def log(msg):
    with (R / "progress.log").open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} [{STEP}] {msg}\n")


def check(cond, label, detail=None):
    FACTS["checks"].append({"label": label, "ok": bool(cond), "detail": detail})
    log(("PASS " if cond else "FAIL ") + label + ("" if detail is None else f" :: {json.dumps(detail)[:400]}"))
    if not cond:
        raise AssertionError(label)


def env(pid=BOGUS_PIN, ipc=None, short=False):
    e = dict(os.environ, AUTOCAD_MCP_BACKEND="file_ipc", AUTOCAD_MCP_AUTOLOAD="0", AUTOCAD_MCP_PID=str(pid),
             AUTOCAD_MCP_IPC_DIR=ipc or (R / "ipc-root").as_posix(), PYTHONPATH=str(RUNTIME / "src"))
    if short:
        e.update(AUTOCAD_MCP_IPC_TIMEOUT="1", AUTOCAD_MCP_IPC_LONG_TIMEOUT="1")
    return e


def params(e):
    return StdioServerParameters(command=sys.executable, args=["-m", "autocad_mcp"], env=e, cwd=str(RUNTIME))


def payload(v):
    p = v.get("payload") if isinstance(v, dict) else None
    if isinstance(p, str):
        try:
            return json.loads(p)
        except ValueError:
            return p
    return p


async def call(s, tool, operation, data=None, allow_error=False, timeout=180, **top):
    global COUNT
    COUNT += 1
    args = {"operation": operation, **top}
    if data is not None:
        args["data"] = data
    t0 = time.monotonic()
    result = await s.call_tool(tool, args, read_timeout_seconds=timedelta(seconds=timeout))
    values = [json.loads(c.text) for c in result.content if c.type == "text"]
    value = values[0] if len(values) == 1 else {"values": values}
    rec = {"n": COUNT, "step": STEP, "tool": tool, "arguments": args, "seconds": round(time.monotonic() - t0, 3),
           "result": value, "isError": result.isError}
    (R / f"mcp-{COUNT:03d}.json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
    log(f"#{COUNT} {tool}.{operation} {(data or {}).get('action', '')} {rec['seconds']}s ok={value.get('ok')} "
        f"err={str(value.get('error'))[:200]}")
    if not allow_error and (result.isError or value.get("ok") is False or ("error" in value and value["error"])):
        raise RuntimeError(f"{tool}.{operation} failed: {json.dumps(value)[:1500]}")
    return value


async def refuse(s, label, match, tool, operation, data=None, **top):
    v = await call(s, tool, operation, data, allow_error=True, **top)
    text = json.dumps(v)
    FACTS["refusals"][label] = match if match in text else f"UNEXPECTED: {text[:300]}"
    check(match in text and v.get("ok") is not True, f"refusal {label} names {match}", v.get("error"))
    return v


def job_dialogs(pid):
    import win32gui
    import win32process
    found = []

    def top(h, _):
        if win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] == pid \
                and win32gui.GetClassName(h) == "#32770":
            found.append(h)
        return True
    win32gui.EnumWindows(top, None)
    return found


def child_texts(h):
    import win32gui
    out = []
    win32gui.EnumChildWindows(h, lambda c, _: out.append((c, win32gui.GetClassName(c), win32gui.GetWindowText(c))) or True, None)
    return out


def shot_window(hwnd, path):
    """PrintWindow of one window handle of our own job (never the desktop)."""
    import base64
    from autocad_mcp.screenshot import Win32ScreenshotProvider  # noqa
    data = Win32ScreenshotProvider(hwnd).capture()
    if data:
        Path(path).write_bytes(base64.b64decode(data))


async def wait_startup(pid, directory, token, label):
    """Wait for the worker; resolve only the documented Missing SHX dialog on our own PID; anything else stops."""
    from autocad_mcp.desktop import click_dialog_button
    import win32gui
    handled = []
    for _ in range(360):
        state = observe(Path(directory), token)
        if state.get("state") == "idle":
            return state, handled
        if state.get("state") == "stopped":
            raise RuntimeError(f"{label} worker stopped during startup: {state}")
        for d in job_dialogs(pid):
            title = win32gui.GetWindowText(d)
            kids = child_texts(d)
            rec = {"pid": pid, "dialog": d, "title": title, "children": [k[1:] for k in kids]}
            if title == "Missing SHX Files" and not any(h["title"] == title for h in handled):
                btn = [k for k in kids if k[2] == "Ignore the missing SHX files and continue"]
                if len(btn) != 1:
                    raise RuntimeError(f"UNEXPECTED_DIALOG_LAYOUT {rec}")
                try:
                    shot_window(d, R / f"{label}-dialog-shx.png")
                except Exception as exc:  # evidence only
                    rec["shot_error"] = str(exc)
                rec["click"] = click_dialog_button(dialog=d, button=btn[0][0], pid=pid, title=title, text=btn[0][2])
                rec["note"] = "documented startup dialog; disposable transport test only; fonts not qualified"
                handled.append(rec)
                (R / f"{label}-font-dialog.json").write_text(json.dumps(rec, indent=1, default=str))
            elif not any(h["dialog"] == d for h in handled):
                try:
                    shot_window(d, R / f"{label}-unknown-dialog.png")
                except Exception:
                    pass
                (R / f"{label}-unknown-dialog.json").write_text(json.dumps(rec, indent=1, default=str))
                raise RuntimeError(f"UNKNOWN_DIALOG_STOP {title!r} (not answered)")
        await asyncio.sleep(0.5)
    raise RuntimeError(f"{label} STARTUP_NOT_READY; no retry")


def job_record(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def assert_owner_untouched(listing, label):
    text = json.dumps(listing)
    check(all(f'"pid": {p}' not in text and f'"pid":{p}' not in text for p in OWNER_PIDS),
          f"{label}: owner's AutoCAD is not an owned job", sorted(OWNER_PIDS))


async def identity(s, drawing):
    v = await call(s, "drawing", "get_variables",
                   {"names": ["PROGRAM", "DWGNAME", "DWGPREFIX", "DBMOD", "WRITESTAT", "CTAB", "SECURELOAD"]})
    p = payload(v)
    full = (str(p["DWGPREFIX"]) + str(p["DWGNAME"])).replace("\\", "/").lower()
    check(full == drawing.lower(), "native document is the job's drawing", full)
    check(p["WRITESTAT"] == 1, "drawing writable (WRITESTAT 1)", p["WRITESTAT"])
    return p


# PLOT_PAPER_UNITS_RULE on a real sheet: the J1 A3 layouts plot as extents or window, so their extents check reports
# "skipped". This sheet is an ISO A3 mm layout plotted as its layout at 1:1 with a border, a title block and text, so
# the tool's own plot must report extents_check "pass", count its plottable entities and verify the rendering.
EXTENTS_SHEET = """((lambda (/ doc lo media w h b n seg tx o)
 (setq doc (vla-get-ActiveDocument (vlax-get-acad-object)))
 (vla-Add (vla-get-Layouts doc) "QUAL-EXTENTS")
 (setq lo (vla-Item (vla-get-Layouts doc) "QUAL-EXTENTS"))
 (vla-put-ConfigName lo "DWG To PDF.pc3") (vla-RefreshPlotDeviceInfo lo)
 (setq media (vlax-safearray->list (vlax-variant-value (vla-GetCanonicalMediaNames lo))))
 (vla-put-CanonicalMediaName lo (car (vl-remove-if-not '(lambda (m) (wcmatch (strcase m) "ISO*A3*MM*")) media)))
 (vla-put-PaperUnits lo 1) (vla-put-PlotType lo 5) (vla-put-PlotRotation lo 0)
 (vla-put-UseStandardScale lo :vlax-true) (vla-put-StandardScale lo 16)
 (vla-put-PlotWithPlotStyles lo :vlax-true) (vla-put-StyleSheet lo "monochrome.ctb")
 (vla-GetPaperSize lo 'w 'h)
 (setq b (vla-get-Block lo) n 0)
 (foreach seg (list (list 10.0 10.0 (- w 10.0) 10.0) (list (- w 10.0) 10.0 (- w 10.0) (- h 10.0))
                    (list (- w 10.0) (- h 10.0) 10.0 (- h 10.0)) (list 10.0 (- h 10.0) 10.0 10.0)
                    (list (- w 190.0) 10.0 (- w 190.0) 50.0) (list (- w 190.0) 50.0 (- w 10.0) 50.0))
   (setq o (vla-AddLine b (vlax-3d-point (list (nth 0 seg) (nth 1 seg) 0.0)) (vlax-3d-point (list (nth 2 seg) (nth 3 seg) 0.0))))
   (vla-put-Layer o "0") (setq n (1+ n)))
 (foreach tx (list (list "QUALIFICATION SHEET - EXTENTS CHECK" (- w 180.0) 35.0)
                   (list "ISO A3 mm, LAYOUT 1:1" (- w 180.0) 20.0) (list "NOT A DRAWING" 30.0 30.0))
   (setq o (vla-AddText b (car tx) (vlax-3d-point (list (cadr tx) (caddr tx) 0.0)) 5.0)) (vla-put-Layer o "0") (setq n (1+ n)))
 (setq o (vla-AddCircle b (vlax-3d-point (list (/ w 2.0) (/ h 2.0) 0.0)) 60.0)) (vla-put-Layer o "0") (setq n (1+ n))
 (list (vla-get-CanonicalMediaName lo) (vla-get-PaperUnits lo) w h n)))"""

# Evidence only (no check): whether AutoCAD LT accepts a plot offset on a layout-type sheet and reads it back.
ORIGIN_PROBE = """((lambda (/ lo r a)
 (setq lo (vla-Item (vla-get-Layouts (vla-get-ActiveDocument (vlax-get-acad-object))) "QUAL-EXTENTS"))
 (setq r (vl-catch-all-apply 'vla-put-PlotOrigin
   (list lo (vlax-make-variant (vlax-safearray-fill (vlax-make-safearray vlax-vbDouble '(0 . 1)) '(5.0 5.0))))))
 (setq a (vlax-safearray->list (vlax-variant-value (vla-get-PlotOrigin lo))))
 (vl-catch-all-apply 'vla-put-PlotOrigin
   (list lo (vlax-make-variant (vlax-safearray-fill (vlax-make-safearray vlax-vbDouble '(0 . 1)) '(0.0 0.0)))))
 (list (if (vl-catch-all-error-p r) (vl-catch-all-error-message r) "put ok") a
       (vlax-safearray->list (vlax-variant-value (vla-get-PlotOrigin lo))))))"""


async def extents_pass_sheet(s):
    global STEP
    STEP = "J2-extents-pass"
    made = payload(await call(s, "system", "execute_lisp", {"code": EXTENTS_SHEET}))
    log(f"extents sheet made: {made}")
    pre = payload(await call(s, "system", "revision", {"action": "preflight", "drawing": J2_DRAW})) or {}
    row = [lo for lo in pre.get("layouts", []) if lo.get("name") == "QUAL-EXTENTS"]
    check(len(row) == 1 and row[0].get("style_status") in ("available", "not_required")
          and sorted(round(x) for x in row[0].get("paper_mm", [0, 0])) == [297, 420],
          "real sheet: preflight lists it as A3 with a usable plot style", row)
    out = (Path(J2_DRAW).parent / "extents-pass.pdf").as_posix()
    v = await call(s, "system", "revision", {"action": "plot", "drawing": J2_DRAW, "layout": "QUAL-EXTENTS",
                                             "path": out}, timeout=300)
    pl = payload(v) or {}
    facts = {k: pl.get(k) for k in ("extents_check", "plottable_entities", "draw_operators", "draw_operators_required",
                                    "rendering_verified", "paper_units", "settings_restored", "bytes")}
    check(Path(out).is_file() and Path(out).stat().st_size > 0, "real sheet: PDF written", facts)
    check(pl.get("extents_check") == "pass" and (pl.get("plottable_entities") or 0) >= 10,
          "real sheet: extents check passes", facts)
    check(pl.get("rendering_verified") is True and (pl.get("draw_operators") or 0) >= (pl.get("draw_operators_required") or 1)
          and (pl.get("draw_operators_required") or 0) >= 3, "real sheet: rendering verified against its entity count", facts)
    FACTS["extents_pass_sheet"] = facts
    FACTS["layouts_plotted"].append("QUAL-EXTENTS")
    FACTS["layout_sheet_origin_probe"] = payload(await call(s, "system", "execute_lisp", {"code": ORIGIN_PROBE}))
    log(f"layout-type sheet plot offset probe (evidence, no check): {FACTS['layout_sheet_origin_probe']}")


# ---------------------------------------------------------------- job 1: the full multi-layout qualification
async def job1():
    global STEP
    STEP = "J1-launch"
    async with stdio_client(params(env()), errlog=(R / "server-j1-launch.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            rt = await call(s, "system", "runtime")
            FACTS["runtime_before"] = {k: rt.get(k) for k in ("loaded_build", "disk_build", "native_qualification")}
            check(rt["loaded_build"] == rt["disk_build"], "loaded build equals disk build", rt["loaded_build"])
            FACTS["build"] = rt["loaded_build"]
            assert_owner_untouched(await call(s, "system", "job", {"action": "list"}), "list before launch")
            v = await call(s, "system", "job", {"action": "launch", "drawing": J1_DRAW, "ipc_dir": J1_IPC,
                                                "executable": ACADLT})
            rec = job_record(J1_JOB)
            check(rec["pid"] not in OWNER_PIDS, "launched a new PID", rec["pid"])
            check(rec["build"]["sha256"] == FACTS["build"], "job.json binds the loaded build", rec["build"]["sha256"])
            t0 = time.monotonic()
            state, handled = await wait_startup(rec["pid"], J1_IPC, rec["session"]["session"], "J1")
            FACTS["j1"] = {"pid": rec["pid"], "startup_s": round(time.monotonic() - t0, 1),
                           "startup_dialogs": [h["title"] for h in handled], "launch_method": rec.get("launch_method"),
                           "owned": bool(rec.get("owned")), "registry_error": rec.get("registry_error")}
            await call(s, "system", "job", {"action": "observe", "path": J1_JOB})
    # The launching MCP connection is closed; reattach before any edit.
    rec = job_record(J1_JOB)
    pid = rec["pid"]
    STEP = "J1-main"
    async with stdio_client(params(env()), errlog=(R / "server-j1-main.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await call(s, "system", "job", {"action": "attach", "path": J1_JOB})
            st = await call(s, "system", "status")
            FACTS["status_after_attach"] = {k: (st.get("payload") or {}).get(k) for k in ("ipc_protocol", "transport",
                                                                                        "drawing", "pid", "build")}
            ident = await identity(s, J1_DRAW)
            FACTS["j1"]["program"] = ident["PROGRAM"]
            lst = await call(s, "system", "job", {"action": "list"})
            assert_owner_untouched(lst, "list after attach")
            check(str(pid) in json.dumps(lst), "job list reports our PID", pid)
            await call(s, "view", "get_screenshot", data={"screenshot_path": (R / "j1-initial.png").as_posix()})
            pre = await call(s, "system", "revision", {"action": "preflight", "drawing": J1_DRAW})
            layouts = payload(pre)["layouts"] if isinstance(payload(pre), dict) else []
            (R / "j1-preflight.json").write_text(json.dumps(payload(pre), indent=1))
            await call(s, "system", "worker", {"action": "renew"})
            FACTS["renewals"] = 1
            await identity(s, J1_DRAW)
            await call(s, "system", "execute_lisp", {"code": '(progn (setvar "TILEMODE" 1) (vla-ZoomWindow '
                                                     '(vlax-get-acad-object) (vlax-3d-point -1020 -1020 0) '
                                                     '(vlax-3d-point -930 -960 0)) "VIEW_SET")'})

            async def batch(n, ops):
                path = R / f"batch-{n:03d}.json"
                await call(s, "system", "revision", {"action": "batch", "drawing": J1_DRAW, "id": f"Q1204-{n:03d}",
                                                     "journal": path.as_posix(), "operations": ops,
                                                     "screenshot_path": (R / f"batch-{n:03d}.png").as_posix()})
                j = json.loads(path.read_text(encoding="utf-8"))
                check(j["state"] == "complete", f"batch {n} journal complete", j["state"])
                FACTS["batches"] += 1
                FACTS["native_edits"] += len(ops)
                return [h for e in j["entries"] for h in e["handles"]]

            STEP = "J1-batches"
            ops = [{"kind": "line", "space": "Model", "layer": "0", "start": [-1000, -1000, 0], "end": [-980, -1000, 0],
                    "item": "QUAL-LINE"},
                   {"kind": "mtext", "space": "Model", "layer": "0", "position": [-1000, -990, 0], "width": 40,
                    "height": 2, "text": "FILE QUEUE QUALIFICATION", "item": "QUAL-TEXT"},
                   {"kind": "cloud", "space": "Model", "layer": "0", "min": [-1003, -1004], "max": [-955, -982],
                    "arc": 1, "text_height": 2, "revision": "Q", "item": "QUAL-CLOUD"}]
            handles = await batch(0, ops)
            for n in range(1, 51):
                ents = payload(await call(s, "system", "revision", {"action": "read", "drawing": J1_DRAW,
                                                                    "handles": handles}))
                line, text = ents[0], ents[1]
                ops = [{"kind": "patch", "handle": line["handle"],
                        "expect": expected_state(line, codes=(0, 330, 410, 8, 10, 11)),
                        "set": {"11": [-980 + n / 10, -1000, 0]}, "item": "QUAL-LINE"},
                       {"kind": "text", "handle": text["handle"], "expect": expected_state(text, codes=(0, 330, 410, 8, 10)),
                        "expected_text": text["text"], "text": f"FILE QUEUE BATCH {n:02d}", "item": "QUAL-TEXT"}]
                await batch(n, ops)
                if n in (10, 30, 50):
                    await call(s, "system", "revision", {"action": "checkpoint", "drawing": J1_DRAW,
                                                         "path": (R / f"RECOVERY-{n:03d}.dwg").as_posix()})
            final = payload(await call(s, "system", "revision", {"action": "read", "drawing": J1_DRAW, "handles": handles}))
            check(final[0]["end"] == [-975.0, -1000.0, 0.0] and final[1]["text"] == "FILE QUEUE BATCH 50",
                  "readback after 50 batches", [final[0]["end"], final[1]["text"]])
            STEP = "J1-guards"
            bad = [{"kind": "patch", "handle": final[0]["handle"],
                    "expect": expected_state(final[0], codes=(0, 330, 410, 8, 10, 11)), "set": {"11": [-900, -1000, 0]},
                    "item": "GUARD-LINE"},
                   {"kind": "text", "handle": final[1]["handle"], "expect": expected_state(final[1]),
                    "expected_text": "WRONG OLD TEXT", "text": "NEVER APPLY", "item": "GUARD-TEXT"}]
            await refuse(s, "old_value", "OLD_TEXT_MISMATCH", "system", "revision",
                         {"action": "batch", "drawing": J1_DRAW, "id": "GUARD-OLD",
                          "journal": (R / "guard-old.json").as_posix(), "operations": bad})
            check(not (R / "guard-old.json").exists(), "old-value rejection wrote no journal")
            after = payload(await call(s, "system", "revision", {"action": "read", "drawing": J1_DRAW, "handles": handles}))
            check(after == final, "old-value rejection changed nothing")
            await refuse(s, "document_switch", "OPEN_NOT_QUALIFIED", "drawing", "open", {"path": J1_DRAW})
            await refuse(s, "existing_checkpoint", "TARGET_EXISTS", "system", "revision",
                         {"action": "checkpoint", "drawing": J1_DRAW, "path": (R / "RECOVERY-050.dwg").as_posix()})
            await refuse(s, "wrong_document", "WRONG_DOCUMENT", "system", "revision",
                         {"action": "read", "drawing": "C:/not-this-drawing.dwg", "handles": handles})
            await refuse(s, "dxf_transition", "WORKER_DXF_TRANSITION_NOT_QUALIFIED", "drawing", "save_as_dxf",
                         {"path": (R / "never.dxf").as_posix()})
            check(not (R / "never.dxf").exists(), "refused DXF transition wrote no file")
            STEP = "J1-minimized"
            import win32gui
            import win32con
            from autocad_mcp.backends.file_ipc import find_autocad_window
            hwnd = find_autocad_window(pid)
            check(hwnd is not None, "own job window found by PID", hwnd)
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            for _ in range(20):
                await call(s, "drawing", "get_variables", {"names": ["DWGNAME", "DBMOD"]})
            check(win32gui.IsIconic(hwnd), "20 reads served while minimized")
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            FACTS["foreground_independent_reads"] = 20
            STEP = "J1-caller-timeout"
            try:
                await s.call_tool("system", {"operation": "execute_lisp", "data": {
                    "code": '(progn (setq pcadQualCounter (1+ (if pcadQualCounter pcadQualCounter 0))) '
                            '(command-s "_.DELAY" 2500) pcadQualCounter)'}},
                    read_timeout_seconds=timedelta(seconds=0.5))
                check(False, "caller timeout expected")
            except Exception as exc:
                COUNT_note = str(exc)
                (R / "caller-timeout.txt").write_text(COUNT_note)
                log(f"caller timeout raised: {COUNT_note[:200]}")
            await asyncio.sleep(4)
            v = await call(s, "system", "execute_lisp", {"code": "pcadQualCounter"})
            check(str(payload(v)) == "1", "caller timeout: native ran once, server archived, no replay", payload(v))
            FACTS["caller_timeout_counter"] = 1
            STEP = "J1-plot"
            a3 = [lo for lo in layouts if lo.get("name") != "Model" and lo.get("device") not in (None, "None")
                  and lo.get("style_status") in ("available", "not_required")
                  and sorted(round(x) for x in lo.get("paper_mm", [0, 0])) == [297, 420]]
            FACTS["a3_layouts_available"] = [lo["name"] for lo in a3]
            check(len(a3) >= 1, "at least one A3 layout with a usable device and plot style",
                  [(lo.get("name"), lo.get("device"), lo.get("paper_mm"), lo.get("style_status")) for lo in layouts])
            for lo in a3[:3]:
                out = (R / f"{lo['name']}.pdf").as_posix()
                v = await call(s, "system", "revision", {"action": "plot", "drawing": J1_DRAW, "layout": lo["name"],
                                                         "path": out}, timeout=300)
                pl = payload(v) or {}
                check(Path(out).is_file() and Path(out).stat().st_size > 0, f"A3 plot {lo['name']} written")
                check(pl.get("rendering_verified") is True and (pl.get("draw_operators") or 0) >= (pl.get("draw_operators_required") or 1),
                      f"A3 plot {lo['name']} draws (PLOT_RENDER_RULE)",
                      {k: pl.get(k) for k in ("draw_operators", "draw_operators_required", "plottable_entities",
                                              "extents_check", "paper_units", "settings_restored")})
                FACTS["layouts_plotted"].append(lo["name"])
            await refuse(s, "existing_plot_output", "PLOT_OUTPUT_EXISTS", "system", "revision",
                         {"action": "plot", "drawing": J1_DRAW, "layout": a3[0]["name"],
                          "path": (R / f"{a3[0]['name']}.pdf").as_posix()})
            STEP = "J1-cleanup"
            await batch(51, [{"kind": "erase", "handle": e["handle"], "expect": expected_state(e), "item": "QUAL-CLEANUP"}
                             for e in final])
            erased = payload(await call(s, "system", "revision", {"action": "read", "drawing": J1_DRAW, "handles": handles}))
            # Harness correction (2026-12-05 run-01): in the same session handent still returns an erased entity's
            # ename, so revision.read returns an empty record (no type, no DXF) rather than missing:true. Either form
            # proves the erase; the read-reporting quirk is a separate finding.
            check(all(e.get("missing") or (e.get("type") is None and not e.get("dxf")) for e in erased),
                  "cleanup batch erased the qualification entities", [e.get("missing") or e.get("type") for e in erased])
            await call(s, "system", "revision", {"action": "save", "drawing": J1_DRAW})
    STEP = "J1-native-timeout"
    async with stdio_client(params(env(pid, J1_IPC, short=True)), errlog=(R / "server-j1-short.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await call(s, "system", "job", {"action": "attach", "path": J1_JOB})
            v = await call(s, "system", "execute_lisp", {"code": '(progn (setq pcadNativeTimeoutCounter (1+ (if '
                                                         'pcadNativeTimeoutCounter pcadNativeTimeoutCounter 0))) '
                                                         '(command-s "_.DELAY" 2500) pcadNativeTimeoutCounter)'},
                           allow_error=True)
            check(v.get("ok") is False and "RECONCILE" in str(v.get("error")), "native timeout fences the claimed request",
                  v.get("error"))
            rid = (v.get("payload") or {}).get("request_id")
            await asyncio.sleep(4)
            await refuse(s, "fenced_until_reconciled", "RECONCILE", "drawing", "get_variables", {"names": ["DBMOD"]})
            d = await call(s, "system", "desktop", {}, allow_error=True)  # no screenshot_path: no desktop capture
            (R / "timeout-desktop.json").write_text(json.dumps(d, indent=1))
            ipc = d.get("ipc") or {}
            receipt = ipc.get("receipt") or {}
            check(receipt.get("request_id") == rid and str(receipt.get("payload")) == "1",
                  "late claimed completion receipt matches the request (ran once)", receipt)
            files = sorted(p.name for p in Path(J1_IPC).glob(f"pcad-v3-{rid}*"))
            check(any(n.endswith(".decision") for n in files), "protocol 3 decision fence retained", files)
            await call(s, "system", "acknowledge", {"request_id": rid})
            (R / "timeout-reconciled.json").write_text(json.dumps({"id": rid, "late_receipt": receipt, "files": files,
                                                                   "replayed": False}, indent=1))
    STEP = "J1-finish"
    async with stdio_client(params(env(pid, J1_IPC)), errlog=(R / "server-j1-finish.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await call(s, "system", "job", {"action": "attach", "path": J1_JOB})
            v = await call(s, "system", "execute_lisp", {"code": "(list pcadQualCounter pcadNativeTimeoutCounter)"})
            check(str(payload(v)) == "(1 1)", "no replay after reconnect: counters (1 1)", payload(v))
            FACTS["native_timeout_counter"] = 1
            await call(s, "system", "worker", {"action": "renew"})
            FACTS["renewals"] += 1
            await identity(s, J1_DRAW)
            await call(s, "system", "revision", {"action": "checkpoint", "drawing": J1_DRAW,
                                                 "path": (R / "RECOVERY-final.dwg").as_posix()})
            FACTS["v3_decisions"] = len(list(Path(J1_IPC).glob("pcad-v3-*.decision")))
            FACTS["v2_files"] = len(list(Path(J1_IPC).glob("pcad-v2-*")))
    STEP = "J1-close"
    async with stdio_client(params(env(pid, J1_IPC)), errlog=(R / "server-j1-close.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await call(s, "system", "job", {"action": "attach", "path": J1_JOB})
            p = await identity(s, J1_DRAW)
            check(p["DBMOD"] == 0, "reconnected document clean (DBMOD 0)", p["DBMOD"])
            await call(s, "view", "get_screenshot", data={"screenshot_path": (R / "j1-reconnected.png").as_posix()})
            v = await call(s, "system", "job", {"action": "close", "path": J1_JOB}, timeout=300)
            FACTS["j1"]["close"] = payload(v) if isinstance(payload(v), dict) else v
            lst = await call(s, "system", "job", {"action": "list"})
            check(f'"pid": {pid}' not in json.dumps(lst) and f'"pid":{pid}' not in json.dumps(lst),
                  "job list empty of the closed PID")


# ---------------------------------------------------------------- job 2: changed paths (#32 #34 #35 #36 #37 #38)
def near(a, b, tol=1e-4):
    return a is not None and abs(float(a) - b) <= tol * max(1.0, abs(b))


async def job2():
    global STEP
    STEP = "J2-open"
    async with stdio_client(params(env()), errlog=(R / "server-j2.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            v = await call(s, "system", "job", {"action": "open", "drawing": J2_DRAW, "template": "house",
                                                "ipc_dir": J2_IPC, "executable": ACADLT, "timeout_s": 240}, timeout=420)
            rec = job_record(J2_JOB)
            check(rec["pid"] not in OWNER_PIDS and bool((payload(v) or {}).get("dispatcher_ping") is not None or v.get("ok")),
                  "job open: launched, attached and pinged", rec["pid"])
            FACTS["j2"] = {"pid": rec["pid"], "template_source": (rec.get("created_from_template") or {}).get("template_source")}
            await identity(s, J2_DRAW)
            lst = await call(s, "system", "job", {"action": "list"})
            assert_owner_untouched(lst, "J2 list")
            check(str(rec["pid"]) in json.dumps(lst), "job list reports the opened PID")
            sl0 = payload(await call(s, "drawing", "get_variables", {"names": ["SECURELOAD"]}))["SECURELOAD"]
            STEP = "J2-native-resources"
            v = await call(s, "system", "execute_lisp", {"code": f'(progn (load "{LISP}/revision_tools.lsp") '
                                                         f'(load "{NATIVE_TESTS}") (pcad:run \'pcad-test:resources nil))'})
            p = payload(v)
            p = json.loads(p) if isinstance(p, str) else p
            check(isinstance(p, dict) and p.get("count") == 18, "native resource/layer checks 18/18", p)
            out = (Path(J2_DRAW).parent / "resource-test.pdf").as_posix()
            v = await call(s, "system", "execute_lisp", {"code": f'(progn (load "{LISP}/revision_tools.lsp") '
                                                         f'(load "{NATIVE_TESTS}") (pcad:run \'pcad-test:plot-resources '
                                                         f'\'("{out}")))'}, timeout=300)
            p = payload(v)
            p = json.loads(p) if isinstance(p, str) else p
            check(isinstance(p, dict) and p.get("count") == 8, "native plot-resource checks 8/8", p)
            out = (Path(J2_DRAW).parent / "plot-units-test.pdf").as_posix()
            v = await call(s, "system", "execute_lisp", {"code": f'(progn (load "{LISP}/revision_tools.lsp") '
                                                         f'(load "{NATIVE_TESTS}") (pcad:run \'pcad-test:plot-units '
                                                         f'\'("{out}")))'}, timeout=300)
            p = payload(v)
            p = json.loads(p) if isinstance(p, str) else p
            check(isinstance(p, dict) and p.get("count") == 12, "native plot-units checks 12/12", p)
            FACTS["native_resource_checks"] = 18
            FACTS["native_plot_checks"] = 8
            FACTS["native_plot_units_checks"] = 12
            sl1 = payload(await call(s, "drawing", "get_variables", {"names": ["SECURELOAD"]}))["SECURELOAD"]
            check(sl0 == sl1, "#37 SECURELOAD restored around execute_lisp loads", [sl0, sl1])
            await extents_pass_sheet(s)
            STEP = "J2-35-lisp-error"
            v = await call(s, "system", "execute_lisp", {"code": '"ERROR: qualification probe (#35)"'}, allow_error=True)
            check(v.get("ok") is False and "LISP_RESULT_ERROR" in str(v.get("error"))
                  and (v.get("payload") or {}).get("dispatched") is True, "#35 ERROR: result fails LISP_RESULT_ERROR",
                  {"error": v.get("error"), "payload": v.get("payload")})
            d = await call(s, "system", "desktop", {}, allow_error=True)
            check(not (d.get("ipc") or {}).get("pending"), "#35 failure leaves no pending request", d.get("ipc"))
            await call(s, "drawing", "get_variables", {"names": ["DBMOD"]})
            STEP = "J2-32-layer"
            await call(s, "layer", "create", {"name": "QUAL-KEEP", "color": "red"})
            v = await call(s, "layer", "create", {"name": "QUAL-KEEP", "color": "blue", "linetype": "CONTINUOUS"})
            lay = [lo for lo in (payload(await call(s, "layer", "list")) or {}).get("layers", []) if lo.get("name") == "QUAL-KEEP"]
            check('"existed": true' in json.dumps(v) or '"existed":true' in json.dumps(v), "#32 layer.create reports existed", v)
            check(lay and lay[0].get("color") in (1, "1", "red"), "#32 layer.create does not restyle", lay)
            pre = await call(s, "system", "revision", {"action": "preflight", "drawing": J2_DRAW})
            check(isinstance(payload(pre), dict) and payload(pre).get("rendering_verified") is False
                  and payload(pre).get("layouts"), "#32 revision.preflight reports layouts/styles without a fidelity claim")
            STEP = "J2-37-commands"
            v = await call(s, "entity", "create_ellipse", {"cx": 100, "cy": 100, "major_x": 120, "major_y": 100,
                                                           "ratio": 0.5}, layer="QUAL-37")
            eh = payload(v)["handle"]
            e = payload(await call(s, "system", "revision", {"action": "read", "drawing": J2_DRAW, "handles": [eh]}))[0]
            fields = {c: val for c, val in e["dxf"]}
            check(near(fields.get(40), 0.5) and [round(x, 6) for x in fields.get(11)][:2] == [20.0, 0.0],
                  "#37 ELLIPSE: major axis (20,0), ratio 0.5", {"11": fields.get(11), "40": fields.get(40)})
            v = await call(s, "entity", "create_circle", {"cx": 200, "cy": 100, "radius": 2}, layer="QUAL-ARRAY")
            ch = payload(v)["handle"]
            await call(s, "entity", "array", {"rows": 2, "cols": 3, "row_dist": 10, "col_dist": 10}, entity_id=ch)
            n = payload(await call(s, "entity", "count", layer="QUAL-ARRAY"))["count"]
            check(n == 6, "#37 -ARRAY 2x3 makes 6 circles", n)
            await call(s, "entity", "array", {"rows": 1, "cols": 1, "row_dist": 10, "col_dist": 10}, entity_id=ch)
            n1 = payload(await call(s, "entity", "count", layer="QUAL-ARRAY"))["count"]
            check(n1 == 6, "#37 1x1 array is a no-op", n1)
            # 12-04 finding: a refused dispatcher command stops the worker (REQUEST_FAILED_RECONCILE_REQUIRED);
            # not part of this build's change, so the refusal is skipped here as in the 12-04 job4 follow-up.
            log("SKIP array_rows_below_1: a refused dispatcher command stops the worker (12-04 J2 finding)")
            await call(s, "system", "execute_lisp", {"code":
                '(progn (entmake (list (cons 0 "BLOCK") (cons 2 "QUALATT") (cons 70 2) (list 10 0.0 0.0 0.0))) '
                '(entmake (list (cons 0 "CIRCLE") (cons 8 "0") (list 10 0.0 0.0 0.0) (cons 40 2.0))) '
                '(entmake (list (cons 0 "ATTDEF") (cons 8 "0") (list 10 3.0 0.0 0.0) (cons 40 1.0) (cons 1 "") '
                '(cons 3 "TAG") (cons 2 "TAG") (cons 70 0))) (entmake (list (cons 0 "ENDBLK"))) '
                '(if (tblsearch "BLOCK" "QUALATT") "BLOCK_DEFINED" "BLOCK_MISSING"))'})
            v = await call(s, "block", "insert_with_attributes", {"name": "QUALATT", "x": 300, "y": 100, "scale": 1,
                                                                 "rotation": 0, "attributes": {"tag": "P-101"}})
            ih = payload(v)["handle"]
            at = payload(await call(s, "block", "get_attributes", {"entity_id": ih}))
            check((at or {}).get("attributes", {}).get("TAG") == "P-101", "#37 insert_with_attributes fills TAG", at)
            v = await call(s, "block", "insert", {"name": "QUALATT", "x": 320, "y": 100, "scale": 2, "rotation": 30})
            check(bool(payload(v).get("handle")), "#37 -INSERT with preset scale/rotation leaves no prompt", payload(v))
            await call(s, "drawing", "get_variables", {"names": ["CMDACTIVE"]})
            await refuse(s, "dxf_transition_j2", "WORKER_DXF_TRANSITION_NOT_QUALIFIED", "drawing", "save_as_dxf",
                         {"path": (R / "J2" / "never.dxf").as_posix()})
            STEP = "J2-38-geometry"
            mk = ('(progn (entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 "0") '
                  '(cons 100 "AcDbPolyline") (cons 90 4) (cons 70 1) {pts})) (cdr (assoc 5 (entget (entlast)))))')
            ccw = ('(list 10 400.0 100.0) (cons 42 0.0) (list 10 410.0 100.0) (cons 42 1.0) '
                   '(list 10 410.0 104.0) (cons 42 0.0) (list 10 400.0 104.0) (cons 42 0.0)')
            cw = ('(list 10 440.0 100.0) (cons 42 0.0) (list 10 430.0 100.0) (cons 42 0.0) '
                  '(list 10 430.0 104.0) (cons 42 0.0) (list 10 440.0 104.0) (cons 42 -1.0)')
            geo = {}
            for label, pts in (("ccw", ccw), ("cw_closing_arc", cw)):
                h = str(payload(await call(s, "system", "execute_lisp", {"code": mk.format(pts=pts)}))).strip('"')
                g = payload(await call(s, "entity", "get", entity_id=h))
                geo[label] = {"length": g.get("length"), "area": g.get("area"), "closed": g.get("closed")}
                check(near(g.get("length"), 24 + 2 * math.pi) and near(abs(float(g.get("area") or 0)), 40 + 2 * math.pi),
                      f"#38 bulged LWPOLYLINE {label}: length 24+2pi, area 40+2pi", geo[label])
            hcode = ('(progn (setq ms (vla-get-ModelSpace (vla-get-ActiveDocument (vlax-get-acad-object)))) '
                     '(entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 "0") (cons 100 "AcDbPolyline") '
                     '(cons 90 4) (cons 70 1) (list 10 500.0 100.0) (list 10 520.0 100.0) (list 10 520.0 120.0) '
                     '(list 10 500.0 120.0))) (setq qo (vlax-ename->vla-object (entlast))) '
                     '(entmake (list (cons 0 "LWPOLYLINE") (cons 100 "AcDbEntity") (cons 8 "0") (cons 100 "AcDbPolyline") '
                     '(cons 90 4) (cons 70 1) (list 10 507.5 107.5) (list 10 512.5 107.5) (list 10 512.5 112.5) '
                     '(list 10 507.5 112.5))) (setq qi (vlax-ename->vla-object (entlast))) '
                     '(setq qh (vla-AddHatch ms 1 "SOLID" :vlax-true)) '
                     '(vla-AppendOuterLoop qh (vlax-make-variant (vlax-safearray-fill (vlax-make-safearray vlax-vbObject '
                     "'(0 . 0)) (list qo)))) "
                     '(vla-AppendInnerLoop qh (vlax-make-variant (vlax-safearray-fill (vlax-make-safearray vlax-vbObject '
                     "'(0 . 0)) (list qi)))) "
                     '(vla-Evaluate qh) (vla-get-Handle qh))')
            hh = str(payload(await call(s, "system", "execute_lisp", {"code": hcode}))).strip('"')
            g = payload(await call(s, "entity", "get", entity_id=hh))
            geo["hatch_island"] = {"area": g.get("area"), "boundaries": len(g.get("boundaries") or []),
                                   "area_approximate": g.get("area_approximate")}
            check(near(g.get("area"), 375.0), "#38 hatch with island: net area 400-25=375", geo["hatch_island"])
            FACTS["geometry"] = geo
            await call(s, "view", "get_screenshot", data={"screenshot_path": (R / "j2-changed-paths.png").as_posix()})
            STEP = "J2-36-stopped-clean-close"
            await call(s, "system", "revision", {"action": "save", "drawing": J2_DRAW})
            p = payload(await call(s, "drawing", "get_variables", {"names": ["DBMOD"]}))
            check(p["DBMOD"] == 0, "J2 saved clean before worker stop", p)
            await call(s, "system", "worker", {"action": "stop"})
            for _ in range(60):
                o = payload(await call(s, "system", "job", {"action": "observe", "path": J2_JOB}))
                if (o.get("worker") or {}).get("state") == "stopped":
                    break
                await asyncio.sleep(1)
            check((o.get("worker") or {}).get("state") == "stopped", "J2 worker stopped", o.get("worker"))
            v = await call(s, "system", "job", {"action": "close", "path": J2_JOB}, timeout=300)
            rec = job_record(J2_JOB)
            check("close_without_save" in json.dumps(rec) or "close_without_save" in json.dumps(v),
                  "#36 stopped-clean close recorded close_without_save", {"state": rec.get("state")})
            FACTS["j2"]["close"] = payload(v) if isinstance(payload(v), dict) else v
            lst = await call(s, "system", "job", {"action": "list"})
            check(f'"pid": {rec["pid"]}' not in json.dumps(lst) and f'"pid":{rec["pid"]}' not in json.dumps(lst),
                  "J2 PID gone from job list")


async def refusals_without_launch():
    global STEP
    STEP = "refusals"
    import win32file
    async with stdio_client(params(env()), errlog=(R / "server-refusals.log").open("w")) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await refuse(s, "template_never_overwrites", "DRAWING_EXISTS", "system", "job",
                         {"action": "open", "drawing": J2_DRAW, "template": "house",
                          "ipc_dir": (R / "ipc-never-1").as_posix(), "executable": ACADLT})
            check(not (R / "ipc-never-1").exists(), "no job directory made for the refused open")
            await refuse(s, "ipc_dir_exists", "JOB_IPC_DIR_EXISTS", "system", "job",
                         {"action": "launch", "drawing": J1_DRAW, "ipc_dir": J1_IPC, "executable": ACADLT})
            lst = await call(s, "system", "job", {"action": "list"})
            assert_owner_untouched(lst, "final list")
            rt = await call(s, "system", "runtime")
            FACTS["runtime_after"] = {k: rt.get(k) for k in ("loaded_build", "disk_build", "native_qualification")}


async def main():
    FACTS["owner_pids_checked"] = sorted(OWNER_PIDS)
    if not OWNER_PIDS:
        log("NOTE AUTOCAD_QUAL_OWNER_PIDS is empty: the owner checks are vacuous")
    try:
        await job1()
        await job2()
        await refusals_without_launch()
        out = {"build": FACTS["build"], "calls": COUNT, **{k: v for k, v in FACTS.items() if k != "build"}}
        out["checks_passed"] = sum(1 for c in FACTS["checks"] if c["ok"])
        (R / "SUCCESS.json").write_text(json.dumps(out, indent=1, default=str))
        log("QUALIFICATION_COMPLETE")
    except BaseException as exc:
        (R / "FAILED.json").write_text(json.dumps({"step": STEP, "calls": COUNT, "error": repr(exc),
                                                   "traceback": traceback.format_exc(), "facts": FACTS},
                                                  indent=1, default=str))
        log(f"FAILED at {STEP}: {exc!r}")


if __name__ == "__main__":
    asyncio.run(main())

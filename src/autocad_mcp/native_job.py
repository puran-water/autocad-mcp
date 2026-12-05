"""Start an isolated, document-bound AutoCAD LT job using its native /b startup.

No keyboard automation, no document switching, no second launch on timeout.
Run on Windows: python -m autocad_mcp.native_job request.json
"""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys

from autocad_mcp.build import LOADED, require_unchanged
from autocad_mcp.config import LISP_DIR
from autocad_mcp.ipc_protocol import publish
from autocad_mcp.native_save import fingerprint, FORMATS
from autocad_mcp.worker import normalize_drawing
from autocad_mcp.worker_control import control


def start_independent_process(argv, directory):
    """Local WMI launch survives MCP SDK kill-on-close process Job Objects.

    This is Windows process management, not external AutoCAD COM automation.
    No remote host, elevation, scheduled task, shell input, or fallback launch.
    """
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        service = win32com.client.GetObject(
            r"winmgmts:{impersonationLevel=impersonate}!\\.\root\cimv2"
        )
        startup = service.Get("Win32_ProcessStartup").SpawnInstance_()
        startup.Properties_("WinstationDesktop").Value = r"winsta0\default"
        startup.Properties_("ShowWindow").Value = 1
        process = service.Get("Win32_Process")
        inputs = process.Methods_("Create").InParameters.SpawnInstance_()
        inputs.Properties_("CommandLine").Value = subprocess.list2cmdline(argv)
        inputs.Properties_("CurrentDirectory").Value = str(directory)
        inputs.Properties_("ProcessStartupInformation").Value = startup
        output = service.ExecMethod("Win32_Process", "Create", inputs)
        result = output.Properties_("ReturnValue").Value
        pid = output.Properties_("ProcessId").Value
        if result != 0 or not pid:
            raise RuntimeError(f"NATIVE_JOB_LAUNCH_FAILED:{result}; no retry")
        return int(pid)
    finally:
        pythoncom.CoUninitialize()


@contextmanager
def exclusive_read_check(path):
    """Refuse a DWG already open anywhere before starting a script-driven job."""
    if sys.platform != "win32":
        raise RuntimeError("WINDOWS_NATIVE_JOB_REQUIRED")
    import win32file
    import win32con

    try:
        handle = win32file.CreateFile(
            str(path),
            win32con.GENERIC_READ | win32con.GENERIC_WRITE,
            0,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_ATTRIBUTE_NORMAL,
            None,
        )
    except Exception as exc:
        raise RuntimeError("DRAWING_BUSY_OR_READ_ONLY; no AutoCAD process started") from exc
    try:
        yield
    finally:
        handle.Close()


HOUSE_TEMPLATE_ENV = "AUTOCAD_MCP_HOUSE_TEMPLATE"
EXECUTABLE_ENV = "AUTOCAD_MCP_ACADLT"
#: `template: "house"` resolves to $AUTOCAD_MCP_HOUSE_TEMPLATE, else AutoCAD LT's own metric
#: acadltiso.dwt in the user's template folder; the answer names which one was used.
HOUSE_TEMPLATE_RULE = (
    "template 'house' = $AUTOCAD_MCP_HOUSE_TEMPLATE, else AutoCAD LT's metric acadltiso.dwt; "
    "a new drawing is an exclusive byte copy and never overwrites an existing file"
)
OPEN_STARTUP_TIMEOUT_S = 180
#: LT can take well over 10 s to exit after WM_CLOSE (licence check-in, add-ins).
CLOSE_EXIT_WAIT_S = 60
STOPPED_CLEAN_CLOSE_RULE = (
    "close of a job whose worker already stopped skips the save only when job observe's own "
    "readings show the job's drawing clean: worker heartbeat state stopped for the job's session "
    "and drawing, integer DBMOD 0, no pcad-pending.json and no request id on the heartbeat (or "
    "one proven cancelled before claim, ACKED_CANCEL_CLOSE_RULE); then "
    "the same owned-process guard, WM_CLOSE and close_requested record as a saving close. DBMOD "
    "non-zero, a pending request, an unreadable reading or another drawing refuses by name"
)

ACKED_CANCEL_CLOSE_RULE = (
    "a request id on the stopped heartbeat does not refuse a stopped-clean close only when the "
    "request never ran and was acknowledged: its acknowledge archive pcad-receipts/<id>.json "
    "records the protocol-3 envelope for that id and this worker session with "
    "cancelled_before_claim true and claimed false, and the disk still proves it now "
    "(ipc_protocol.cancellation_proof: decision fence, cancelled envelope equal to the archived "
    "one, no ready, claimed or result file). Any other id, a missing or unreadable archive, a "
    "completed or claimed request refuses JOB_CLOSE_STOPPED_WORKER_PENDING_REQUEST"
)


def default_executable():
    """$AUTOCAD_MCP_ACADLT, else the newest C:/Program Files/Autodesk/AutoCAD LT */acadlt.exe."""
    import os

    if os.environ.get(EXECUTABLE_ENV):
        return Path(os.environ[EXECUTABLE_ENV])
    found = sorted(Path("C:/Program Files/Autodesk").glob("AutoCAD LT */acadlt.exe"))
    if not found:
        raise ValueError("AUTOCAD_LT_EXECUTABLE_NOT_FOUND; pass data.executable")
    return found[-1]


def default_ipc_dir(drawing):
    """A fresh private job directory under the server's IPC root, never a shared one."""
    import os
    import re
    import time
    from autocad_mcp.config import IPC_DIR

    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(drawing.replace("\\", "/")).stem)[:40] or "drawing"
    return Path(IPC_DIR) / "acad-jobs" / f"{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{stem}"


def resolve_template(template):
    import os

    if template != "house":
        return Path(template), "explicit"
    if os.environ.get(HOUSE_TEMPLATE_ENV):
        return Path(os.environ[HOUSE_TEMPLATE_ENV]), HOUSE_TEMPLATE_ENV
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Autodesk"
    found = sorted(base.glob("AutoCAD LT */R*/*/Template/acadltiso.dwt"))
    if not found:
        raise ValueError("HOUSE_TEMPLATE_NOT_FOUND; set AUTOCAD_MCP_HOUSE_TEMPLATE or pass a template path")
    return found[-1], "autocad_lt_default_acadltiso"


def create_from_template(template, drawing):
    """Write a new DWG as an exclusive copy of a .dwt/.dwg template; never overwrite."""
    import shutil

    normalize_drawing(drawing)
    target = Path(drawing)
    source, origin = resolve_template(template)
    if not source.is_absolute() or source.suffix.lower() not in (".dwt", ".dwg"):
        raise ValueError("TEMPLATE_REQUIRES_ABSOLUTE_DWT_OR_DWG")
    if not source.is_file():
        raise ValueError("TEMPLATE_NOT_FOUND")
    with source.open("rb") as stream:
        if stream.read(6) not in FORMATS:
            raise ValueError("TEMPLATE_DWG_FORMAT_NOT_QUALIFIED")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
    except FileExistsError:
        raise ValueError("DRAWING_EXISTS; a template never overwrites a drawing") from None
    return dict(template=str(source), template_source=origin, created=str(target))


def launch(drawing, directory=None, executable=None, template=None):
    require_unchanged()
    created = create_from_template(template, drawing) if template else None
    drawing = Path(normalize_drawing(drawing))
    directory = Path(directory) if directory else default_ipc_dir(str(drawing))
    executable = Path(executable) if executable else default_executable()
    if not directory.is_absolute() or not executable.is_absolute():
        raise ValueError("ABSOLUTE_JOB_PATHS_REQUIRED")
    if not executable.is_file() or executable.name.lower() != "acadlt.exe":
        raise ValueError("AUTOCAD_LT_EXECUTABLE_REQUIRED")
    with exclusive_read_check(drawing):
        pass
    original = fingerprint(drawing)
    if original["version"].encode() not in FORMATS:
        raise ValueError("DWG_FORMAT_NOT_QUALIFIED")
    if directory.exists():
        raise ValueError("JOB_IPC_DIR_EXISTS")
    directory.mkdir(exist_ok=False, parents=True)
    prepared = control(directory, "prepare", {"drawing": str(drawing)}, LISP_DIR)
    record = dict(
        state="prepared",
        drawing=str(drawing),
        ipc_dir=str(directory),
        executable=str(executable),
        session=prepared["session"],
        build=LOADED,
        baseline=original,
        script=prepared["script"],
    )
    publish(directory / "job.json", record)
    # /b must be last. A fresh process opens the one verified target itself.
    # A concurrent opener is still caught by the native WRITESTAT guard.
    argv = [str(executable), str(drawing), "/nologo", "/nossm", "/b", prepared["script"]]
    record.update(state="launch_submitted", argv=argv)
    publish(directory / "job.json", record)
    pid = start_independent_process(argv, directory)
    record.update(
        state="launched_awaiting_native_identity",
        pid=pid,
        argv=argv,
        launch_method="local_wmi_independent",
    )
    record["mcp_env"] = dict(
        AUTOCAD_MCP_BACKEND="file_ipc",
        AUTOCAD_MCP_IPC_DIR=str(directory),
        AUTOCAD_MCP_PID=str(pid),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    if created:
        record["created_from_template"] = created
    try:
        from autocad_mcp import launch_registry

        record["owned"] = launch_registry.record_launch(
            record, launch_registry.process_identity(pid)
        )
    except Exception as exc:
        # The process runs but is unrecorded: close will refuse it. Report, never relaunch.
        record["registry_error"] = str(exc)
    publish(directory / "job.json", record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    args = parser.parse_args()
    value = json.loads(args.request.read_text())
    print(json.dumps(launch(value["drawing"], value.get("ipc_dir"), value.get("executable"), value.get("template"))))


if __name__ == "__main__":
    main()


def read_job(path):
    """A job record is explicit selection, never an implicit most-recent drawing."""
    path = Path(path)
    if not path.is_absolute() or path.name != "job.json":
        raise ValueError("ABSOLUTE_JOB_JSON_REQUIRED")
    record = json.loads(path.read_text())
    if Path(record["ipc_dir"]).resolve() != path.parent.resolve():
        raise ValueError("JOB_DIRECTORY_MISMATCH")
    if record["build"]["sha256"] != LOADED["sha256"]:
        raise RuntimeError("JOB_BUILD_MISMATCH")
    if type(record.get("pid")) is not int or record["pid"] <= 0:
        raise ValueError("JOB_PROCESS_REQUIRED")
    normalize_drawing(record["drawing"])
    return record


async def manage(data):
    """Launch/attach one document without switching a live Lisp context."""
    import asyncio
    import os
    import time
    from autocad_mcp import client, config
    from autocad_mcp.backends import file_ipc
    from autocad_mcp.desktop import inspect_pending, ipc_lease, observe as desktop_observe
    from autocad_mcp.worker import discover, observe, request_stop

    require_unchanged()
    action = data.get("action", "observe")
    if action == "launch":
        return dict(
            ok=True,
            payload=launch(
                data["drawing"], data.get("ipc_dir"), data.get("executable"), data.get("template")
            ),
        )
    if action == "open":
        return await open_job(data)
    if action == "list":
        from autocad_mcp import launch_registry

        return dict(ok=True, payload=dict(instances=launch_registry.instances()))
    record = read_job(data["path"])
    directory = Path(record["ipc_dir"])
    hwnd = file_ipc.find_autocad_window(record["pid"])
    try:
        token = discover(directory)
    except RuntimeError:
        token = record["session"]["session"]
    state = observe(directory, token)
    if action == "observe":
        return dict(
            ok=True,
            payload=dict(
                job=record,
                worker=state,
                ipc=inspect_pending(directory),
                desktop=desktop_observe(hwnd) if hwnd else None,
            ),
        )
    if not hwnd and not (action == "close" and record.get("state") == "close_requested"):
        raise RuntimeError("JOB_AUTOCAD_WINDOW_MISSING")
    if action == "attach":
        async with client._init_lock:
            if client._backend and client._backend.name == "file_ipc":
                old = client._backend._ipc_dir
                if inspect_pending(old)["pending"] or (old / "pcad-handoff.json").exists():
                    raise RuntimeError("CURRENT_JOB_UNCERTAIN_RECONCILE_REQUIRED")
            backend = file_ipc.FileIPCBackend(worker_session=token)
            backend._ipc_dir = directory
            old_pin = os.environ.get("AUTOCAD_MCP_PID")
            os.environ["AUTOCAD_MCP_PID"] = str(record["pid"])
            try:
                await backend._worker_ready()
                if normalize_drawing(backend._worker_state["drawing"]) != normalize_drawing(
                    record["drawing"]
                ):
                    raise RuntimeError("JOB_DRAWING_MISMATCH")
                result = await backend.initialize()
                if not result.ok:
                    raise RuntimeError(result.error)
            except BaseException:
                if old_pin is None:
                    os.environ.pop("AUTOCAD_MCP_PID", None)
                else:
                    os.environ["AUTOCAD_MCP_PID"] = old_pin
                raise
            config.IPC_DIR = file_ipc.IPC_DIR = directory
            os.environ["AUTOCAD_MCP_IPC_DIR"] = str(directory)
            os.environ["AUTOCAD_MCP_BACKEND"] = "file_ipc"
            client._backend = backend
            return dict(
                ok=True,
                payload=dict(attached=data["path"], drawing=record["drawing"], pid=record["pid"]),
            )
    if action == "close":
        import win32gui
        import win32api
        import win32event
        import win32con
        from autocad_mcp.native_save import save_current
        from autocad_mcp import launch_registry

        launch_registry.owned(record)  # never a process this server did not launch
        exit_wait_s = max(1.0, min(300.0, float(data.get("exit_wait_s", CLOSE_EXIT_WAIT_S))))
        if record.get("state") == "close_requested":
            # A prior close saved (or found the stopped worker clean), stopped the worker and
            # posted WM_CLOSE: resume from that record.
            if state.get("state") != "stopped":
                raise RuntimeError("JOB_CLOSE_RESUME_REQUIRES_STOPPED_WORKER")
            if fingerprint(record["drawing"])["sha256"] != _close_basis_sha256(record):
                raise RuntimeError("JOB_DRAWING_CHANGED_SINCE_CLOSE_SAVE")
        elif state.get("state") == "stopped":
            # No worker to save through: close only a clean document (STOPPED_CLEAN_CLOSE_RULE).
            record.update(
                state="close_requested",
                close_without_save=stopped_clean_basis(record, state, directory),
            )
            publish(directory / "job.json", record)
            _drop_backend(directory)
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        else:
            backend = client._backend
            if (
                not backend
                or backend.name != "file_ipc"
                or backend._ipc_dir != directory
                or backend._hwnd != hwnd
            ):
                await manage(dict(action="attach", path=data["path"]))
                backend = client._backend
            saved = await save_current(backend, expected=record["drawing"])
            if not saved.ok:
                return saved.to_dict()
            token = backend._worker_session
            with ipc_lease(directory):
                request_stop(directory, token)
            for _ in range(100):
                state = observe(directory, token)
                if state.get("state") == "stopped":
                    break
                await asyncio.sleep(0.05)
            if state.get("state") != "stopped" or state.get("dbmod") != 0:
                raise RuntimeError("JOB_CLOSE_REQUIRES_STOPPED_CLEAN_DOCUMENT")
            record.update(state="close_requested", final_save=saved.to_dict()["payload"])
            publish(directory / "job.json", record)
            client._backend = None
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        handle = win32api.OpenProcess(
            win32con.SYNCHRONIZE | win32con.PROCESS_TERMINATE, False, record["pid"]
        )
        try:
            deadline = time.monotonic() + exit_wait_s
            while time.monotonic() < deadline:
                if win32event.WaitForSingleObject(handle, 0) == win32con.WAIT_OBJECT_0:
                    return _closed(record, directory, "closed_clean")
                await asyncio.sleep(0.25)
            unsaved = "final_save" not in record
            if not data.get("terminate_if_clean"):
                return dict(
                    ok=False,
                    error="JOB_CLOSE_PENDING_INSPECT_DESKTOP; the drawing is "
                    + ("clean (DBMOD 0, no save needed)" if unsaved else "saved")
                    + " and the worker stopped: observe the job, or close again with "
                    "terminate_if_clean",
                    payload=dict(
                        job=data["path"],
                        pid=record["pid"],
                        final_save=record.get("final_save"),
                        close_without_save=record.get("close_without_save"),
                    ),
                )
            # Saved (final_save) or found clean by the stopped worker (close_without_save), worker
            # stopped with DBMOD 0, drawing unchanged on disk and the exact owned process
            # re-verified: ending it discards nothing the worker saw.
            if fingerprint(record["drawing"])["sha256"] != _close_basis_sha256(record):
                raise RuntimeError("JOB_DRAWING_CHANGED_SINCE_CLOSE_SAVE")
            launch_registry.owned(record)
            win32api.TerminateProcess(handle, 1)
            if win32event.WaitForSingleObject(handle, 10000) != win32con.WAIT_OBJECT_0:
                return dict(ok=False, error="JOB_TERMINATE_PENDING", payload=dict(pid=record["pid"]))
            return _closed(
                record,
                directory,
                "terminated_after_clean_stop" if unsaved else "terminated_after_clean_save",
            )
        finally:
            handle.Close()
    raise ValueError("UNKNOWN_JOB_ACTION")


def _closed(record, directory, state):
    from autocad_mcp import launch_registry

    record["state"] = state
    publish(directory / "job.json", record)
    launch_registry.mark(record["pid"], record["ipc_dir"], state)
    _drop_backend(directory)
    return dict(ok=True, payload=record)


def _drop_backend(directory):
    """Detach the server's backend only when it is bound to this job; another job stays attached."""
    from autocad_mcp import client

    backend = client._backend
    if backend is not None and getattr(backend, "_ipc_dir", None) == Path(directory):
        client._backend = None


def _close_basis_sha256(record):
    """The DWG SHA-256 a resumed or terminating close must still find on disk."""
    basis = record.get("final_save") or record.get("close_without_save")
    try:
        return basis["file"]["sha256"]
    except (KeyError, TypeError):
        raise RuntimeError("JOB_CLOSE_RECORD_UNREADABLE; no final_save or close_without_save") from None


def stopped_clean_basis(record, state, directory):
    """The evidence for closing a job whose worker stopped, without a save (STOPPED_CLEAN_CLOSE_RULE).

    `state` is the worker heartbeat `job observe` reports; the pending request is read with the
    same inspect_pending. Nothing is assumed: a missing or non-integer reading refuses.
    """
    from autocad_mcp.desktop import inspect_pending

    try:
        ipc = inspect_pending(directory)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(
            f"JOB_CLOSE_STOPPED_WORKER_STATE_UNREADABLE: pending marker ({exc}); {STOPPED_CLEAN_CLOSE_RULE}"
        ) from None
    if not isinstance(ipc, dict) or "pending" not in ipc:
        raise RuntimeError(
            "JOB_CLOSE_STOPPED_WORKER_STATE_UNREADABLE: pending marker; " + STOPPED_CLEAN_CLOSE_RULE
        )
    if ipc["pending"] is not None:
        request = ipc["pending"].get("request_id") if isinstance(ipc["pending"], dict) else None
        raise RuntimeError(
            f"JOB_CLOSE_STOPPED_WORKER_PENDING_REQUEST: {request}; reconcile it first; "
            + STOPPED_CLEAN_CLOSE_RULE
        )
    dbmod, request_id = state.get("dbmod"), state.get("request_id", "")
    if state.get("state") != "stopped" or type(dbmod) is not int or not isinstance(request_id, str):
        raise RuntimeError(
            "JOB_CLOSE_STOPPED_WORKER_STATE_UNREADABLE: worker heartbeat "
            f"state={state.get('state')!r} dbmod={dbmod!r}; " + STOPPED_CLEAN_CLOSE_RULE
        )
    cancelled = acknowledged_cancellation(directory, request_id, state) if request_id else None
    if request_id and cancelled is None:
        raise RuntimeError(
            f"JOB_CLOSE_STOPPED_WORKER_PENDING_REQUEST: {request_id} (on the stopped heartbeat); "
            "no acknowledged cancel-before-claim proof for it; " + STOPPED_CLEAN_CLOSE_RULE
        )
    try:
        same = normalize_drawing(state.get("drawing")) == normalize_drawing(record["drawing"])
    except ValueError:
        raise RuntimeError(
            "JOB_CLOSE_STOPPED_WORKER_STATE_UNREADABLE: heartbeat drawing; " + STOPPED_CLEAN_CLOSE_RULE
        ) from None
    if not same:
        raise RuntimeError(
            "JOB_CLOSE_STOPPED_WORKER_DRAWING_MISMATCH: the heartbeat names another drawing; "
            + STOPPED_CLEAN_CLOSE_RULE
        )
    if dbmod != 0:
        raise RuntimeError(
            f"JOB_CLOSE_STOPPED_WORKER_DOCUMENT_MODIFIED: DBMOD {dbmod}; the stopped worker cannot "
            "save, so close refuses rather than discard; " + STOPPED_CLEAN_CLOSE_RULE
        )
    basis = dict(
        rule=STOPPED_CLEAN_CLOSE_RULE,
        worker={
            key: state.get(key)
            for key in ("session", "sequence", "reason", "drawing", "dbmod", "writestat",
                        "cmdactive", "heartbeat_age_s", "request_id")
        },
        file=fingerprint(record["drawing"]),
    )
    if cancelled:
        basis["cancelled_request"] = cancelled
    return basis


def acknowledged_cancellation(directory, request_id, state):
    """The proof a stopped heartbeat's request never ran, else None (ACKED_CANCEL_CLOSE_RULE)."""
    from autocad_mcp.ipc_protocol import PROTOCOL, cancellation_proof, paths, read_json

    directory = Path(directory)
    try:
        files = paths(directory, request_id)
        archived = read_json(directory / "pcad-receipts" / f"{request_id}.json")
    except (OSError, ValueError, TypeError):
        return None
    pending = archived.get("pending") if isinstance(archived, dict) else None
    if (
        not isinstance(pending, dict)
        or pending.get("protocol") != PROTOCOL
        or pending.get("request_id") != request_id
        or not state.get("session")
        or pending.get("worker_session") != state.get("session")
        or archived.get("cancelled_before_claim") is not True
        or archived.get("claimed") is not False
        or not cancellation_proof(directory, pending)
    ):
        return None
    return dict(
        rule=ACKED_CANCEL_CLOSE_RULE,
        request_id=request_id,
        acknowledged=str(directory / "pcad-receipts" / f"{request_id}.json"),
        cancelled=str(files["cancelled"]),
    )


async def open_job(data):
    """Launch an owned LT process on one drawing (an existing DWG, or a new one from a
    template), wait for its native worker, attach and ping the dispatcher. One document per
    process: a second drawing is a second job, never an in-process document switch.
    A startup that outlasts the wait is reported with its job path; it is never relaunched."""
    import asyncio
    import time
    from autocad_mcp import client
    from autocad_mcp.backends import file_ipc
    from autocad_mcp.desktop import observe as desktop_observe
    from autocad_mcp.worker import observe

    record = launch(
        data["drawing"], data.get("ipc_dir"), data.get("executable"), data.get("template")
    )
    directory = Path(record["ipc_dir"])
    path = directory / "job.json"
    token = record["session"]["session"]
    timeout = float(data.get("timeout_s", OPEN_STARTUP_TIMEOUT_S))
    deadline = time.monotonic() + max(10.0, min(600.0, timeout))
    state = observe(directory, token)
    while state.get("state") != "idle" and time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        state = observe(directory, token)
    if state.get("state") != "idle":
        hwnd = file_ipc.find_autocad_window(record["pid"])
        return dict(
            ok=False,
            error="JOB_STARTUP_PENDING; observe this job.json, inspect the PID for a dialog, never launch again",
            payload=dict(
                job=str(path),
                pid=record["pid"],
                ipc_dir=str(directory),
                worker=state,
                desktop=desktop_observe(hwnd) if hwnd else None,
            ),
        )
    attached = await manage(dict(action="attach", path=str(path)))
    ping = await client._backend._dispatch("ping", {}, timeout=10.0)
    return dict(
        ok=bool(ping.ok),
        error=None if ping.ok else ping.error,
        payload=dict(
            job=str(path),
            pid=record["pid"],
            ipc_dir=str(directory),
            drawing=record["drawing"],
            created_from_template=record.get("created_from_template"),
            owned=record.get("owned"),
            registry_error=record.get("registry_error"),
            attached=attached["payload"],
            worker=state,
            dispatcher_ping=ping.payload,
        ),
    )

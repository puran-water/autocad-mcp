"""AutoCAD LT processes this server launched, recorded by PID and process creation time.

`system.job close` acts only on an entry here whose live process still has the recorded
creation time and an acadlt.exe image: a user's own AutoCAD, or a reused PID, is never closed.
The registry is one JSON file shared by every server process of this Windows user
(AUTOCAD_MCP_LAUNCH_REGISTRY overrides the path).
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import time

from autocad_mcp.ipc_protocol import publish, read_json

OWNED_CLOSE_RULE = (
    "close acts only on a PID this server launched and recorded, whose live process keeps the "
    "recorded creation time and acadlt.exe image"
)


def registry_path() -> Path:
    override = os.environ.get("AUTOCAD_MCP_LAUNCH_REGISTRY")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "autocad-mcp" / "launched-jobs.json"


def process_identity(pid: int) -> dict | None:
    """The live process's image and creation time (local WMI query), or None when it has exited."""
    if sys.platform != "win32":
        raise RuntimeError("WINDOWS_NATIVE_JOB_REQUIRED")
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        service = win32com.client.GetObject(
            r"winmgmts:{impersonationLevel=impersonate}!\\.\root\cimv2"
        )
        rows = list(
            service.ExecQuery(
                "SELECT ProcessId, CreationDate, ExecutablePath, Name FROM Win32_Process "
                f"WHERE ProcessId = {int(pid)}"
            )
        )
        if not rows:
            return None
        row = rows[0]
        return dict(
            pid=int(pid),
            created=str(row.CreationDate),
            image=str(row.ExecutablePath or row.Name or ""),
        )
    finally:
        pythoncom.CoUninitialize()


def _same_dir(a, b) -> bool:
    return str(a).replace("\\", "/").rstrip("/").lower() == str(b).replace("\\", "/").rstrip("/").lower()


@contextmanager
def _lease(timeout_s: float = 10.0):
    from autocad_mcp.desktop import ipc_lease

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with ipc_lease(registry_path().parent):
                yield
            return
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise RuntimeError("LAUNCH_REGISTRY_BUSY") from None
            time.sleep(0.05)


def _load() -> dict:
    path = registry_path()
    if not path.exists():
        return {"registry_protocol": 1, "instances": []}
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("instances"), list):
        raise RuntimeError("LAUNCH_REGISTRY_UNREADABLE")
    return data


def record_launch(record: dict, identity: dict) -> dict:
    """Append the launched process; refused when its identity is not an acadlt.exe process."""
    if not identity or identity.get("pid") != record["pid"]:
        raise RuntimeError("JOB_PROCESS_IDENTITY_UNAVAILABLE")
    if Path(identity["image"].replace("\\", "/")).name.lower() != "acadlt.exe":
        raise RuntimeError("JOB_PROCESS_NOT_AUTOCAD_LT")
    entry = dict(
        pid=record["pid"],
        created=identity["created"],
        image=identity["image"],
        ipc_dir=record["ipc_dir"],
        job=str(Path(record["ipc_dir"]) / "job.json"),
        drawing=record["drawing"],
        launched_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        launcher_pid=os.getpid(),
        state="launched",
    )
    with _lease():
        data = _load()
        data["instances"].append(entry)
        registry_path().parent.mkdir(parents=True, exist_ok=True)
        publish(registry_path(), data)
    return entry


def _find(data: dict, pid: int, ipc_dir) -> dict | None:
    for entry in reversed(data["instances"]):
        if entry.get("pid") == pid and _same_dir(entry.get("ipc_dir", ""), ipc_dir):
            return entry
    return None


def owned(record: dict) -> dict:
    """The registry entry for this job's live process; raises unless this server launched it."""
    entry = _find(_load(), record.get("pid"), record.get("ipc_dir", ""))
    if entry is None or entry.get("state") != "launched":
        raise RuntimeError("JOB_NOT_LAUNCHED_BY_THIS_SERVER; " + OWNED_CLOSE_RULE)
    identity = process_identity(entry["pid"])
    if identity is None:
        raise RuntimeError("JOB_PROCESS_EXITED")
    if identity["created"] != entry["created"] or Path(
        identity["image"].replace("\\", "/")
    ).name.lower() != "acadlt.exe":
        raise RuntimeError("JOB_PROCESS_IDENTITY_CHANGED; " + OWNED_CLOSE_RULE)
    return entry


def mark(pid: int, ipc_dir, state: str) -> None:
    with _lease():
        data = _load()
        entry = _find(data, pid, ipc_dir)
        if entry is None:
            return
        entry["state"] = state
        entry["state_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        publish(registry_path(), data)


def instances() -> list[dict]:
    """Recorded launches still marked launched, each with whether that exact process is alive.
    One found gone is reported once (alive false) and then marked exited."""
    rows = []
    gone = []
    for entry in _load()["instances"]:
        if entry.get("state") != "launched":
            continue
        try:
            identity = process_identity(entry["pid"])
        except Exception as exc:  # report, never guess
            rows.append(dict(entry, alive=None, identity_error=str(exc)))
            continue
        alive = bool(identity) and identity["created"] == entry["created"]
        rows.append(dict(entry, alive=alive))
        if not alive:
            gone.append(entry)
    for entry in gone:
        mark(entry["pid"], entry["ipc_dir"], "exited")
    return rows

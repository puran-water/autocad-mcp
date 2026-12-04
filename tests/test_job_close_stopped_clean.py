"""system.job close with a stopped worker: no save when observe shows the document clean.

Synthetic: the worker heartbeat, the pending marker, the process registry identity and the
Windows calls are faked; no Windows, no AutoCAD (native_job.STOPPED_CLEAN_CLOSE_RULE).
"""

import asyncio
from contextlib import nullcontext
import json
import sys
import types

import pytest

SESSION = "2" * 32
HWND = 77


@pytest.fixture
def job_env(tmp_path, monkeypatch):
    import autocad_mcp.desktop as desktop
    import autocad_mcp.launch_registry as registry
    import autocad_mcp.native_job as job
    import autocad_mcp.native_save as native_save
    import autocad_mcp.worker as worker
    from autocad_mcp.backends import file_ipc

    monkeypatch.setenv("AUTOCAD_MCP_LAUNCH_REGISTRY", str(tmp_path / "reg" / "launched-jobs.json"))
    live = {11: dict(pid=11, created="t0", image="C:/AutoCAD LT 2027/acadlt.exe")}
    monkeypatch.setattr(registry, "process_identity", lambda pid: live.get(pid))

    def normal(value):
        if not isinstance(value, str) or not value.lower().endswith(".dwg"):
            raise ValueError("WORKER_REQUIRES_ABSOLUTE_WINDOWS_DWG")
        return value.replace("\\", "/").upper()

    monkeypatch.setattr(job, "normalize_drawing", normal)
    dwg = tmp_path / "job.dwg"
    dwg.write_bytes(b"AC1032 unchanged drawing")
    record = dict(pid=11, ipc_dir=str(tmp_path), drawing=str(dwg), session={"session": SESSION},
                  state="launched_awaiting_native_identity")
    registry.record_launch(record, live[11])
    path = tmp_path / "job.json"
    path.write_text(json.dumps(record))
    monkeypatch.setattr(job, "read_job", lambda p: json.loads(path.read_text()))
    monkeypatch.setattr(file_ipc, "find_autocad_window", lambda pid=None: HWND if pid == 11 else None)
    monkeypatch.setattr(worker, "discover", lambda d: SESSION)

    heartbeat = dict(worker_protocol=1, session=SESSION, sequence=9, state="stopped",
                     reason="REQUEST_FAILED_RECONCILE_REQUIRED", drawing=str(dwg), cmdactive=0,
                     dbmod=0, writestat=1, build="b", request_id="", heartbeat_age_s=40.0)
    monkeypatch.setattr(worker, "observe", lambda d, t: dict(heartbeat))
    ipc = {"pending": None}
    monkeypatch.setattr(desktop, "inspect_pending", lambda d: dict(ipc))
    monkeypatch.setattr(desktop, "ipc_lease", lambda d: nullcontext())
    calls = []

    def stop(d, token):
        calls.append(("stop", token))
        heartbeat.update(state="stopped", reason="STOP_REQUESTED", dbmod=0)

    monkeypatch.setattr(worker, "request_stop", stop)

    async def save(backend, expected):
        calls.append(("save", expected))
        return types.SimpleNamespace(
            ok=True, to_dict=lambda: {"ok": True, "payload": {"file": job.fingerprint(dwg)}}
        )

    monkeypatch.setattr(native_save, "save_current", save)
    exited = []
    gui = types.SimpleNamespace(
        PostMessage=lambda *a: (calls.append(("post",) + a), exited.append(True))
    )
    api = types.SimpleNamespace(
        OpenProcess=lambda *a: types.SimpleNamespace(Close=lambda: None),
        TerminateProcess=lambda h, c: calls.append(("terminate", c)),
    )
    event = types.SimpleNamespace(WaitForSingleObject=lambda h, ms: 0 if exited else 258)
    con = types.SimpleNamespace(SYNCHRONIZE=1, PROCESS_TERMINATE=2, WAIT_OBJECT_0=0, WM_CLOSE=16)
    for name, value in (("win32gui", gui), ("win32api", api), ("win32event", event),
                        ("win32con", con)):
        monkeypatch.setitem(sys.modules, name, value)
    return types.SimpleNamespace(job=job, registry=registry, path=path, heartbeat=heartbeat,
                                 ipc=ipc, calls=calls, dwg=dwg, tmp_path=tmp_path)


def close(env):
    return asyncio.run(env.job.manage(dict(action="close", path=str(env.path), exit_wait_s=1)))


def test_stopped_clean_worker_closes_without_a_save(job_env):
    answer = close(job_env)
    assert answer["ok"] and answer["payload"]["state"] == "closed_clean"
    assert job_env.calls == [("post", HWND, 16, 0, 0)]  # no save, no stop request
    basis = answer["payload"]["close_without_save"]
    assert basis["worker"]["dbmod"] == 0 and basis["worker"]["reason"] == "REQUEST_FAILED_RECONCILE_REQUIRED"
    assert basis["file"]["sha256"] == job_env.job.fingerprint(job_env.dwg)["sha256"]
    assert "final_save" not in answer["payload"]
    assert json.loads(job_env.path.read_text())["state"] == "closed_clean"
    assert job_env.registry.instances() == []


@pytest.mark.parametrize(
    "change, refusal",
    [
        (dict(dbmod=1), "DOCUMENT_MODIFIED: DBMOD 1"),
        (dict(dbmod=None), "STATE_UNREADABLE"),
        (dict(drawing="C:/OTHER/ELSEWHERE.DWG"), "DRAWING_MISMATCH"),
    ],
)
def test_stopped_dirty_or_unreadable_worker_refuses(job_env, change, refusal):
    job_env.heartbeat.update(change)
    with pytest.raises(RuntimeError, match=refusal):
        close(job_env)
    assert job_env.calls == []
    assert json.loads(job_env.path.read_text())["state"] == "launched_awaiting_native_identity"


@pytest.mark.parametrize(
    "where", ["marker", "heartbeat"],
)
def test_stopped_worker_with_a_pending_request_refuses(job_env, where):
    if where == "marker":
        job_env.ipc["pending"] = {"request_id": "abcdef012345"}
    else:
        job_env.heartbeat["request_id"] = "abcdef012345"
    with pytest.raises(RuntimeError, match="PENDING_REQUEST: abcdef012345"):
        close(job_env)
    assert job_env.calls == []
    assert json.loads(job_env.path.read_text())["state"] == "launched_awaiting_native_identity"


def test_running_worker_saves_then_closes_as_before(job_env, monkeypatch):
    from autocad_mcp import client

    job_env.heartbeat.update(state="idle", reason="")
    backend = types.SimpleNamespace(name="file_ipc", _ipc_dir=job_env.tmp_path, _hwnd=HWND,
                                    _worker_session=SESSION)
    monkeypatch.setattr(client, "_backend", backend)
    answer = close(job_env)
    assert answer["ok"] and answer["payload"]["state"] == "closed_clean"
    assert [c[0] for c in job_env.calls] == ["save", "stop", "post"]
    assert "final_save" in answer["payload"] and "close_without_save" not in answer["payload"]
    assert client._backend is None

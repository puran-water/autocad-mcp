"""Owned AutoCAD jobs: new drawings from a template, the launch registry and the close guard."""

import asyncio
import json
import sys
import types

import pytest


@pytest.fixture
def registry(tmp_path, monkeypatch):
    import autocad_mcp.launch_registry as module

    monkeypatch.setenv("AUTOCAD_MCP_LAUNCH_REGISTRY", str(tmp_path / "reg" / "launched-jobs.json"))
    live = {}
    monkeypatch.setattr(module, "process_identity", lambda pid: live.get(pid))
    return module, live


def test_template_copy_is_exclusive_and_format_checked(tmp_path, monkeypatch):
    import autocad_mcp.native_job as module

    monkeypatch.setattr(module, "normalize_drawing", lambda value: value)
    template = tmp_path / "house.dwt"
    template.write_bytes(b"AC1032" + b"template body" * 100)
    target = tmp_path / "scratch" / "new.dwg"
    answer = module.create_from_template(str(template), str(target))
    assert target.read_bytes() == template.read_bytes()
    assert answer["template_source"] == "explicit"
    with pytest.raises(ValueError, match="DRAWING_EXISTS"):
        module.create_from_template(str(template), str(target))
    old = tmp_path / "old.dwt"
    old.write_bytes(b"AC1015" + b"x" * 10)
    with pytest.raises(ValueError, match="FORMAT_NOT_QUALIFIED"):
        module.create_from_template(str(old), str(tmp_path / "other.dwg"))
    assert not (tmp_path / "other.dwg").exists()
    monkeypatch.setenv(module.HOUSE_TEMPLATE_ENV, str(template))
    assert module.resolve_template("house") == (template, module.HOUSE_TEMPLATE_ENV)


def test_registry_owns_only_the_exact_launched_process(registry):
    module, live = registry
    record = dict(pid=4242, ipc_dir="C:/temp/acad-jobs/a", drawing="C:/S/A.DWG")
    with pytest.raises(RuntimeError, match="NOT_AUTOCAD_LT"):
        module.record_launch(record, dict(pid=4242, created="1", image="C:/x/notepad.exe"))
    live[4242] = dict(pid=4242, created="20261203T1", image="C:/AutoCAD LT 2027/acadlt.exe")
    module.record_launch(record, live[4242])
    assert module.owned(record)["pid"] == 4242
    assert module.owned(dict(record, ipc_dir="c:\\temp\\acad-jobs\\a\\"))["pid"] == 4242
    # A user's own AutoCAD (never recorded) and a reused PID are both refused.
    with pytest.raises(RuntimeError, match="NOT_LAUNCHED_BY_THIS_SERVER"):
        module.owned(dict(pid=25968, ipc_dir="C:/temp"))
    live[4242] = dict(live[4242], created="20261203T2")
    with pytest.raises(RuntimeError, match="IDENTITY_CHANGED"):
        module.owned(record)
    live[4242] = dict(live[4242], created="20261203T1")
    assert module.instances()[0]["alive"] is True
    module.mark(4242, "C:/temp/acad-jobs/a", "closed_clean")
    assert module.instances() == []
    with pytest.raises(RuntimeError, match="NOT_LAUNCHED_BY_THIS_SERVER"):
        module.owned(record)
    module.record_launch(dict(record, ipc_dir="C:/temp/acad-jobs/c"), live[4242])
    del live[4242]
    assert [row["alive"] for row in module.instances()] == [False]
    assert module.instances() == []


def test_close_refuses_an_unowned_process_before_saving_or_messaging(registry, tmp_path, monkeypatch):
    import autocad_mcp.native_job as job
    import autocad_mcp.native_save as native_save
    from autocad_mcp.backends import file_ipc
    import autocad_mcp.worker as worker

    record = dict(pid=25968, ipc_dir=str(tmp_path), drawing="C:/OWNER/MINE.DWG", session={"session": "0" * 32})
    path = tmp_path / "job.json"
    path.write_text(json.dumps(record))
    monkeypatch.setattr(job, "read_job", lambda p: record)
    monkeypatch.setattr(file_ipc, "find_autocad_window", lambda pid=None: 77)
    monkeypatch.setattr(worker, "discover", lambda d: "0" * 32)
    monkeypatch.setattr(worker, "observe", lambda d, t: {"state": "idle"})
    posted = []
    gui = types.SimpleNamespace(PostMessage=lambda *a: posted.append(a))
    for name, value in (("win32gui", gui), ("win32api", types.SimpleNamespace()),
                        ("win32event", types.SimpleNamespace()), ("win32con", types.SimpleNamespace())):
        monkeypatch.setitem(sys.modules, name, value)

    async def never(*a, **k):
        pytest.fail("close must refuse before saving")

    monkeypatch.setattr(native_save, "save_current", never)
    with pytest.raises(RuntimeError, match="NOT_LAUNCHED_BY_THIS_SERVER"):
        asyncio.run(job.manage(dict(action="close", path=str(path))))
    assert posted == []


def test_status_reports_owned_jobs_when_no_autocad_window(registry, monkeypatch):
    import autocad_mcp.server as server

    module, live = registry
    live[5] = dict(pid=5, created="c", image="C:/A/acadlt.exe")
    module.record_launch(dict(pid=5, ipc_dir="C:/temp/acad-jobs/b", drawing="C:/S/B.DWG"), live[5])
    monkeypatch.setattr(sys, "platform", "win32")

    async def no_window():
        raise RuntimeError("AUTOCAD_MCP_BACKEND=file_ipc but no AutoCAD window found.")

    monkeypatch.setattr(server, "get_backend", no_window)
    answer = json.loads(asyncio.run(server.system("status")))
    assert answer["ok"] is False and "no AutoCAD window" in answer["error"]
    assert [row["pid"] for row in answer["launched_jobs"]] == [5]
    assert answer["launched_jobs"][0]["alive"] is True


def test_close_resume_terminates_only_an_owned_saved_unchanged_process(registry, tmp_path, monkeypatch):
    import autocad_mcp.native_job as job
    from autocad_mcp.backends import file_ipc
    import autocad_mcp.worker as worker

    module, live = registry
    dwg = tmp_path / "scratch.dwg"
    dwg.write_bytes(b"AC1032 saved")
    live[9] = dict(pid=9, created="t0", image="C:/AutoCAD LT 2027/acadlt.exe")
    record = dict(pid=9, ipc_dir=str(tmp_path), drawing=str(dwg), session={"session": "1" * 32},
                  state="close_requested", final_save={"file": job.fingerprint(dwg)})
    module.record_launch(record, live[9])
    path = tmp_path / "job.json"
    monkeypatch.setattr(job, "read_job", lambda p: dict(record))
    monkeypatch.setattr(file_ipc, "find_autocad_window", lambda pid=None: None)
    monkeypatch.setattr(worker, "discover", lambda d: "1" * 32)
    monkeypatch.setattr(worker, "observe", lambda d, t: {"state": "stopped", "dbmod": 0})
    killed, exited = [], []
    handle = types.SimpleNamespace(Close=lambda: None)
    api = types.SimpleNamespace(OpenProcess=lambda *a: handle, TerminateProcess=lambda h, c: killed.append(c))
    event = types.SimpleNamespace(WaitForSingleObject=lambda h, ms: 0 if exited else 258)
    con = types.SimpleNamespace(SYNCHRONIZE=1, PROCESS_TERMINATE=2, WAIT_OBJECT_0=0, WM_CLOSE=16)
    for name, value in (("win32gui", types.SimpleNamespace()), ("win32api", api),
                        ("win32event", event), ("win32con", con)):
        monkeypatch.setitem(sys.modules, name, value)
    answer = asyncio.run(job.manage(dict(action="close", path=str(path), exit_wait_s=1)))
    assert not answer["ok"] and "terminate_if_clean" in answer["error"] and killed == []
    dwg.write_bytes(b"AC1032 edited after the save")
    with pytest.raises(RuntimeError, match="CHANGED_SINCE_CLOSE_SAVE"):
        asyncio.run(job.manage(dict(action="close", path=str(path), terminate_if_clean=True, exit_wait_s=1)))
    assert killed == []
    dwg.write_bytes(b"AC1032 saved")
    api.TerminateProcess = lambda h, c: (killed.append(c), exited.append(True))
    answer = asyncio.run(job.manage(dict(action="close", path=str(path), terminate_if_clean=True, exit_wait_s=1)))
    assert answer["ok"] and answer["payload"]["state"] == "terminated_after_clean_save" and killed == [1]
    assert module.instances() == []

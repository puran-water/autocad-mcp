"""A completed request's pcad-pending.json removal survives a Windows sharing violation.

12-04 native qualification, batch 25: the idle worker re-read the marker while the
server unlinked it (WinError 32), and the completed result was lost to the caller.
No AutoCAD: the sharing violation is simulated as PermissionError.
"""

from pathlib import Path

import pytest

import autocad_mcp.backends.file_ipc as file_ipc
from autocad_mcp.backends.file_ipc import FileIPCBackend
from autocad_mcp.desktop import acknowledge, inspect_pending
from autocad_mcp.ipc_protocol import move_unclaimed, paths, publish, remove_marker

REAL_UNLINK = Path.unlink


def sharing_violation(monkeypatch, failures):
    """Path.unlink on pcad-pending.json raises PermissionError `failures` times."""
    calls = {"n": 0}

    def unlink(self, missing_ok=False):
        if self.name == "pcad-pending.json" and calls["n"] < failures:
            calls["n"] += 1
            raise PermissionError(32, "being used by another process", str(self))
        return REAL_UNLINK(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    return calls


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(file_ipc, "PICKUP_TIMEOUT", 0.03)
    monkeypatch.setattr(file_ipc, "POLL_INTERVAL", 0.002)
    b = FileIPCBackend(transport="legacy")
    b._ipc_dir = tmp_path

    def trigger(rid):
        assert move_unclaimed(tmp_path, rid, "claimed")
        publish(paths(tmp_path, rid)["result"], {"request_id": rid, "ok": True, "payload": "pong"})

    monkeypatch.setattr(b, "_type_dispatch_trigger", trigger)
    return b


def test_remove_marker_retries_only_a_sharing_violation(tmp_path, monkeypatch):
    marker = tmp_path / "pcad-pending.json"
    marker.write_text("{}")
    sleeps = []
    sharing_violation(monkeypatch, 3)
    assert remove_marker(marker, sleep=sleeps.append) == 3
    assert not marker.exists() and len(sleeps) == 3
    assert remove_marker(marker) == 0  # already gone


def test_remove_marker_budget_spent_raises_and_other_errors_are_not_retried(tmp_path, monkeypatch):
    marker = tmp_path / "pcad-pending.json"
    marker.write_text("{}")
    sharing_violation(monkeypatch, 10**6)
    with pytest.raises(PermissionError):
        remove_marker(marker, budget_s=0.02, interval_s=0.005)
    assert marker.exists()
    calls = {"n": 0}

    def other(self, missing_ok=False):
        calls["n"] += 1
        raise OSError(5, "io error")

    monkeypatch.setattr(Path, "unlink", other)
    with pytest.raises(OSError):
        remove_marker(marker, sleep=lambda s: None)
    assert calls["n"] == 1


@pytest.mark.parametrize("budget,interval", [
    (-1, 0.05), (float("nan"), 0.05), (float("inf"), 0.05), (1, 0), (1, -0.1),
    (1, float("nan")), ("2", 0.05), (True, 0.05),
])
def test_remove_marker_refuses_a_bad_budget(tmp_path, budget, interval):
    with pytest.raises(ValueError, match="INVALID_MARKER_REMOVE_BUDGET"):
        remove_marker(tmp_path / "pcad-pending.json", budget_s=budget, interval_s=interval)


async def test_completed_dispatch_survives_a_transient_sharing_violation(backend, monkeypatch):
    monkeypatch.setattr(file_ipc, "remove_marker",
                        lambda p: remove_marker(p, interval_s=0.001))
    sharing_violation(monkeypatch, 2)
    result = await backend._dispatch("ping", {})
    assert result.ok and result.payload == "pong"
    assert result.receipt["marker_retries"] == 2
    assert not inspect_pending(backend._ipc_dir)["pending"]
    assert (await backend._dispatch("ping", {})).ok  # no fence left behind


async def test_persistent_violation_keeps_the_result_and_the_fence(backend, monkeypatch):
    monkeypatch.setattr(file_ipc, "remove_marker",
                        lambda p: remove_marker(p, budget_s=0.01, interval_s=0.002))
    calls = sharing_violation(monkeypatch, 10**6)
    result = await backend._dispatch("ping", {})
    assert result.ok and result.payload == "pong"  # never lost to the caller
    assert result.receipt["marker_retained"] is True
    rid = result.receipt["request_id"]
    archive = backend._ipc_dir / "pcad-receipts"
    assert (archive / f"{rid}.marker-retained.json").exists()
    fenced = await backend._dispatch("ping", {})
    assert fenced.error == "IPC_UNCERTAIN_RECONCILE_REQUIRED"  # no replay, no new dispatch
    calls["n"] = 10**6 - 2  # the worker lets go after two more refusals
    acknowledge(backend._ipc_dir, rid)  # acknowledge retries the same way
    assert not inspect_pending(backend._ipc_dir)["pending"]
    assert (await backend._dispatch("ping", {})).ok


async def test_other_unlink_error_keeps_the_result_and_the_fence(backend, monkeypatch):
    def broken(self, missing_ok=False):
        if self.name == "pcad-pending.json":
            raise OSError(5, "io error")
        return REAL_UNLINK(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", broken)
    result = await backend._dispatch("ping", {})
    assert result.ok and result.receipt["marker_retained"] is True
    assert (await backend._dispatch("ping", {})).error == "IPC_UNCERTAIN_RECONCILE_REQUIRED"

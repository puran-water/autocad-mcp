"""A worker stopped READY_PENDING_MISMATCH on a cancelled request: re-read first, close after ack.

Field case (2026-12-05, P2.04 job): request f342ca57cde7 was published, the worker stopped
READY_PENDING_MISMATCH before claiming it, the client cancelled it before claim and acknowledged
it, and job close then refused JOB_CLOSE_STOPPED_WORKER_PENDING_REQUEST because the stopped
heartbeat still held the id. Synthetic: real IPC files and the real publish / cancel /
acknowledge sequence; the Windows calls are faked (native_job.ACKED_CANCEL_CLOSE_RULE).
AutoLISP cannot run offline, so the worker half checks the text of mcp_worker.lsp.
"""

import json
from pathlib import Path

import pytest

import autocad_mcp.desktop as desktop
from autocad_mcp.ipc_protocol import PROTOCOL, cancel_unclaimed, move_unclaimed, paths, publish
from tests.test_job_close_stopped_clean import HWND, SESSION, close, job_env  # noqa: F401

REAL_INSPECT, REAL_LEASE = desktop.inspect_pending, desktop.ipc_lease
REQUEST = "f342ca57cde7"
WORKER = (Path(__file__).resolve().parents[1] / "lisp-code" / "mcp_worker.lsp").read_text(
    encoding="utf-8"
)


def cancelled_and_acknowledged(directory, monkeypatch, request_id=REQUEST, session=SESSION):
    """The client's own sequence: publish pending + ready, cancel before claim, acknowledge."""
    monkeypatch.setattr(desktop, "inspect_pending", REAL_INSPECT)
    monkeypatch.setattr(desktop, "ipc_lease", REAL_LEASE)
    envelope = dict(protocol=PROTOCOL, request_id=request_id, command="execute-lisp",
                    params={"code": "(princ)"}, ts=1.0, worker_session=session,
                    expected_drawing="C:/JOB.DWG")
    publish(directory / "pcad-pending.json", envelope)
    publish(paths(directory, request_id)["ready"], envelope)
    assert cancel_unclaimed(directory, request_id)
    assert desktop.inspect_pending(directory)["cancelled_before_claim"] is True
    desktop.acknowledge(directory, request_id)
    assert not (directory / "pcad-pending.json").exists()
    return envelope


def test_acknowledged_cancel_before_claim_closes_the_stopped_clean_job(job_env, monkeypatch):
    cancelled_and_acknowledged(job_env.tmp_path, monkeypatch)
    job_env.heartbeat.update(reason="READY_PENDING_MISMATCH", request_id=REQUEST)
    answer = close(job_env)
    assert answer["ok"] and answer["payload"]["state"] == "closed_clean"
    assert job_env.calls == [("post", HWND, 16, 0, 0)]  # no save, no stop request
    basis = answer["payload"]["close_without_save"]
    assert basis["worker"]["request_id"] == REQUEST
    proof = basis["cancelled_request"]
    assert proof["request_id"] == REQUEST and proof["rule"] == job_env.job.ACKED_CANCEL_CLOSE_RULE
    assert Path(proof["acknowledged"]).parts[-2:] == ("pcad-receipts", f"{REQUEST}.json")


def _claimed_later(d, mp):
    cancelled_and_acknowledged(d, mp)
    (d / f"pcad-v3-{REQUEST}.claimed.json").write_text("{}")


def _ready_back(d, mp):
    env = cancelled_and_acknowledged(d, mp)
    publish(paths(d, REQUEST)["ready"], env)


def _archive_not_cancelled(d, mp):
    cancelled_and_acknowledged(d, mp)
    target = d / "pcad-receipts" / f"{REQUEST}.json"
    data = json.loads(target.read_text())
    data["cancelled_before_claim"] = False
    target.write_text(json.dumps(data))


def _completed_result_archive(d, mp):
    # A result archive under the same name, over a cancelled request: never a cancel proof.
    cancelled_and_acknowledged(d, mp)
    (d / "pcad-receipts" / f"{REQUEST}.json").write_text(
        json.dumps({"request_id": REQUEST, "ok": True, "payload": "done"}))


def _completed_and_acknowledged(d, mp):
    # The real completion sequence: claim, result, result archive, then acknowledge.
    mp.setattr(desktop, "inspect_pending", REAL_INSPECT)
    mp.setattr(desktop, "ipc_lease", REAL_LEASE)
    envelope = dict(protocol=PROTOCOL, request_id=REQUEST, command="x", params={}, ts=1.0,
                    worker_session=SESSION, expected_drawing="C:/JOB.DWG")
    publish(d / "pcad-pending.json", envelope)
    publish(paths(d, REQUEST)["ready"], envelope)
    assert move_unclaimed(d, REQUEST, "claimed")
    result = {"request_id": REQUEST, "ok": True, "payload": "done"}
    publish(paths(d, REQUEST)["result"], result)
    (d / "pcad-receipts").mkdir()
    publish(d / "pcad-receipts" / f"{REQUEST}.json", result)
    desktop.acknowledge(d, REQUEST)


def _result_appears(d, mp):
    cancelled_and_acknowledged(d, mp)
    publish(paths(d, REQUEST)["result"], {"request_id": REQUEST, "ok": True})


def _cancelled_envelope_differs(d, mp):
    cancelled_and_acknowledged(d, mp)
    target = paths(d, REQUEST)["cancelled"]
    data = json.loads(target.read_text())
    data["command"] = "other"
    target.write_text(json.dumps(data))


def _other_session(d, mp):
    cancelled_and_acknowledged(d, mp, session="9" * 32)


def _unreadable_archive(d, mp):
    cancelled_and_acknowledged(d, mp)
    (d / "pcad-receipts" / f"{REQUEST}.json").write_text("{not json")


@pytest.mark.parametrize(
    "setup",
    [_claimed_later, _ready_back, _archive_not_cancelled, _completed_result_archive,
     _cancelled_envelope_differs, _other_session, _unreadable_archive,
     _completed_and_acknowledged, _result_appears,
     lambda d, mp: (d / "pcad-receipts").mkdir()],
    ids=["claimed", "ready-back", "archive-not-cancelled", "completed-result", "envelope-differs",
         "other-session", "unreadable-archive", "no-archive", "completed-and-acknowledged",
         "result-appears"],
)
def test_heartbeat_request_without_a_standing_cancel_proof_refuses(job_env, monkeypatch, setup):
    setup(job_env.tmp_path, monkeypatch)
    job_env.heartbeat.update(reason="READY_PENDING_MISMATCH", request_id=REQUEST)
    with pytest.raises(RuntimeError, match=f"PENDING_REQUEST: {REQUEST} \\(on the stopped heartbeat\\)"):
        close(job_env)
    assert job_env.calls == []
    assert json.loads(job_env.path.read_text())["state"] == "launched_awaiting_native_identity"


def test_modified_drawing_refuses_even_with_a_cancel_proof(job_env, monkeypatch):
    cancelled_and_acknowledged(job_env.tmp_path, monkeypatch)
    job_env.heartbeat.update(reason="READY_PENDING_MISMATCH", request_id=REQUEST, dbmod=1)
    with pytest.raises(RuntimeError, match="DOCUMENT_MODIFIED: DBMOD 1"):
        close(job_env)
    assert job_env.calls == []


def test_unacknowledged_cancel_still_refuses_on_the_marker(job_env, monkeypatch):
    monkeypatch.setattr(desktop, "inspect_pending", REAL_INSPECT)
    envelope = dict(protocol=PROTOCOL, request_id=REQUEST, command="x", params={}, ts=1.0,
                    worker_session=SESSION, expected_drawing="C:/JOB.DWG")
    publish(job_env.tmp_path / "pcad-pending.json", envelope)
    publish(paths(job_env.tmp_path, REQUEST)["ready"], envelope)
    assert cancel_unclaimed(job_env.tmp_path, REQUEST)
    job_env.heartbeat.update(request_id=REQUEST)
    with pytest.raises(RuntimeError, match=f"PENDING_REQUEST: {REQUEST}; reconcile it first"):
        close(job_env)
    assert job_env.calls == []


@pytest.mark.parametrize("bad", ["F342CA57CDE7", "../../x", "f342ca57cde"])
def test_malformed_heartbeat_request_id_refuses(job_env, monkeypatch, bad):
    cancelled_and_acknowledged(job_env.tmp_path, monkeypatch)
    job_env.heartbeat.update(request_id=bad)
    with pytest.raises(RuntimeError, match="PENDING_REQUEST"):
        close(job_env)
    assert job_env.calls == []


def _defun(name):
    start = WORKER.index(f"(defun {name} ")
    end = WORKER.find("\n(defun ", start + 1)
    return WORKER[start:end if end >= 0 else len(WORKER)]


def test_worker_rereads_before_ready_pending_mismatch():
    from autocad_mcp.backends.file_ipc import PICKUP_TIMEOUT

    check = _defun("mcp-worker-ready-check")
    run = _defun("mcp-worker-run")
    # The old single read that stopped the worker is gone; the stop now needs the helper's verdict.
    assert "(/= request (mcp-read-file-lines ready))" not in run
    assert '((= "mismatch" (car check))\n                             (setq stop-reason "READY_PENDING_MISMATCH"))' in run
    assert run.count("READY_PENDING_MISMATCH") == 1
    # Both files are re-read every try; a match also re-proves the request id.
    assert "request (if (findfile pending) (mcp-read-file-lines pending))" in check
    assert "text (if (findfile ready) (mcp-read-file-lines ready))" in check
    assert '(equal (mcp-json-get-string request "request_id") id)' in check
    # Mismatch only after the bounded tries, with a delay between them, inside the pickup window.
    assert ('((>= tries *mcp-worker-ready-tries*)\n'
            '       (setq verdict (list (if (and request text) "mismatch" "unreadable"))))') in check
    assert '((= "unreadable" (car check))\n                             (setq stop-reason "READY_PENDING_UNREADABLE"))' in run
    assert '(T (command-s "_.DELAY" *mcp-worker-ready-delay-ms*))' in check
    tries, delay = 10, 50
    assert f"(setq *mcp-worker-ready-tries* {tries} *mcp-worker-ready-delay-ms* {delay})" in WORKER
    assert tries * delay / 1000 < PICKUP_TIMEOUT / 2
    # A vanished pending or ready (cancelled before claim) is not dispatched and does not stop.
    assert '((or (not (findfile pending)) (not (findfile ready))) (setq verdict (list "gone")))' in check
    gone = run.index('((= "gone" (car (setq check (mcp-worker-ready-check pending ready')
    branch = run[gone:run.index('((= "mismatch"', gone)]
    assert '(setq *mcp-worker-request* "")' in branch and "stop-reason" not in branch
    # The dispatch reads the re-proved envelope, never the first read.
    assert "(mcp-json-get-string (setq request (cdr check))" in run
    assert run.index("(mcp-worker-ready-check") < run.index("(mcp-dispatch-v3 *mcp-worker-request*)")
    assert "check)" in run.split("\n")[2]  # declared local in mcp-worker-run
    # With no marker the heartbeat names no request (a cancelled, acknowledged id is not kept).
    assert '(if (not (findfile pending)) (setq *mcp-worker-request* "")))' in run


def test_worker_parentheses_balance():
    depth = 0
    in_string = escaped = comment = False
    for ch in WORKER:
        if comment:
            comment = ch != "\n"
            continue
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == ";":
            comment = True
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            assert depth >= 0
    assert depth == 0 and not in_string

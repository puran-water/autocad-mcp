"""A LISP wrapper's caught error ("ERROR: ...") fails execute_lisp; every other payload is unchanged."""

import json
from unittest.mock import AsyncMock

import pytest

from autocad_mcp.backends.base import CommandResult
from autocad_mcp.client import LISP_RESULT_ERROR, lisp_result_failure


async def _system(monkeypatch, result):
    import autocad_mcp.server as server

    backend = type("Backend", (), {})()
    backend.execute_lisp = AsyncMock(return_value=result)
    monkeypatch.setattr(server, "get_backend", AsyncMock(return_value=backend))
    out = json.loads(await server.system("execute_lisp", {"code": "(c:run 'f)"}))
    backend.execute_lisp.assert_awaited_once()
    return out


@pytest.mark.asyncio
async def test_c_run_error_payload_fails_the_call(monkeypatch):
    out = await _system(monkeypatch, CommandResult(ok=True, payload="ERROR: bad argument type: stringp nil",
                                                   receipt={"request_id": "r1"}))
    assert out["ok"] is False
    assert out["error"] == f"{LISP_RESULT_ERROR}: bad argument type: stringp nil"
    assert out["payload"]["result"] == "ERROR: bad argument type: stringp nil"
    assert out["payload"]["dispatched"] is True and "Do not replay" in out["payload"]["next_action"]
    assert out["receipt"] == {"request_id": "r1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ['(ok (("2C875" "12.50")) 7)', "done", "3", {"handles": ["ABC"]}, None,
                                     "NO ERROR: inside", "(\"ERROR: quoted in a list\")", ""])
async def test_successful_payloads_are_unchanged(monkeypatch, payload):
    out = await _system(monkeypatch, CommandResult(ok=True, payload=payload))
    assert out == {"ok": True, "payload": payload}


def test_bare_prefix_and_existing_failures():
    bare = lisp_result_failure(CommandResult(ok=True, payload="  ERROR:"))
    assert (bare.ok, bare.error) == (False, LISP_RESULT_ERROR)
    failed = CommandResult(ok=False, error="LISP error: no function definition: N:ALL", payload={"dispatched": True})
    assert lisp_result_failure(failed) is failed

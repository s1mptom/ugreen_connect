"""Exercise the coordinator's gateway path without importing HA."""

import ast
import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock



def discover(reply, target="first", count=1):
    source = Path(__file__).parents[1] / "custom_components/ugreen_connect/coordinator.py"
    methods = [n for n in ast.walk(ast.parse(source.read_text()))
               if isinstance(n, ast.AsyncFunctionDef) and n.name in {"_bound_only", "_record"}]
    scope = dict(time=time, Any=object, MODEL_LOOKUP_ATTEMPTS=3, QUERY_GET_SN=1,
                 CONF_SERIAL_FALLBACK="serial_fallback", logsafe=Mock(),
                 BINDINGS_INTERVAL=300, UgreenError=RuntimeError, _LOGGER=logging.getLogger())
    exec(compile(ast.Module(body=[*methods], type_ignores=[]), str(source), "exec"), scope)
    coordinator = type("Coordinator", (), {m.name: scope[m.name] for m in methods})()
    coordinator._bindings_due = 0
    coordinator._bound_tries = {}
    coordinator._serials = {}
    coordinator._catalog = {"key": {"name": "Test", "serialNo": "X776"}}
    coordinator.config_entry = SimpleNamespace(options={
        "serial_fallback": {"iot_id": target, "serial": "TEST123456"}
    })
    bindings = [{"iotId": name, "productKey": "key", "online": True}
                for name in ("first", "second")[:count]]
    coordinator.rtcx = SimpleNamespace(async_bindings=AsyncMock(return_value=bindings),
                                       async_text_query=AsyncMock(return_value=reply))
    coordinator._bound = []
    first = asyncio.run(coordinator._bound_only([]))
    if first:
        assert asyncio.run(coordinator._bound_only([])) == first
        assert coordinator.rtcx.async_text_query.await_count == 1
    return first


def test_missing_gateway_serial_uses_explicit_fallback():
    assert [r["deviceUniqueCode"] for r in discover(None)] == ["TEST123456"]


def test_automatic_serial_wins():
    assert discover("AUTOMATIC")[0]["deviceUniqueCode"] == "AUTOMATIC"


def test_never_guess_a_binding():
    assert discover(None, target="old") == []
    assert discover(None, count=2) == []

"""The gateway's list of what is bound to the account.

Where a charger added with app 1.7 is found (#61): the account list that app
keeps it in answers only a login that signs the phone app out.
"""

import asyncio

import pytest
from conftest import rtcx as rtcx_module

pytestmark = pytest.mark.skipif(
    rtcx_module is None, reason="rtcx needs aiohttp, which is not installed here"
)


class _Api:
    user_id = "someone"


def test_the_gateway_s_bindings_are_read_down_to_what_is_used():
    """As the gateway answered on 6 December 2026, ids swapped for stand-ins."""
    client = rtcx_module.RtcxClient(None, _Api())
    asked = []

    async def _call(path, params):
        asked.append((path, params))
        return {"code": 200, "data": {"total": 3, "pageNo": 1, "pageSize": 100, "data": [
            {"iotId": "IOT", "productKey": "KEY", "status": 1, "owned": 1, "deviceName": "NAME"},
            {"iotId": "OFF", "productKey": "KEY", "status": 3},
            {"productKey": "no id, so nothing to ask"},
            "not a binding",
        ]}}

    client.call = _call
    assert asyncio.run(client.async_bindings()) == [
        {"iotId": "IOT", "productKey": "KEY", "online": True},
        {"iotId": "OFF", "productKey": "KEY", "online": False},
    ]
    assert asked == [("/client/uc/listBindingByAccount", {"pageNo": 1, "pageSize": 100})]


@pytest.mark.parametrize("data", [None, [], {"data": None}, {"data": {"iotId": "IOT"}}])
def test_a_binding_list_of_another_shape_is_an_empty_one(data):
    client = rtcx_module.RtcxClient(None, _Api())

    async def _call(_path, _params):
        return {"code": 200, "data": data}

    client.call = _call
    assert asyncio.run(client.async_bindings()) == []

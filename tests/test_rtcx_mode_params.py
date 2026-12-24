"""Setting a charging mode must carry that mode's parameters, not 35 zeros.

The 35 bytes after the mode byte belong to the mode in force. A charger left in
`priority` by the app reported 02 in the first of them; selecting `priority`
from Home Assistant sent zeros and that byte stayed 00 afterwards, so the write
is what decides the setting -- the charger keeps no copy to fall back on.

The frame below is that charger's real GET_DEVICE_STATE reply, taken before the
byte was overwritten.
"""

import asyncio
import logging

import pytest
from conftest import rtcx as rtcx_module

pytestmark = pytest.mark.skipif(
    rtcx_module is None, reason="rtcx needs aiohttp, which is not installed here"
)

IOT = "iot-one"
OTHER = "iot-two"

# X783, mode 3 (`priority`), parameter block 02 followed by 34 zeros.
STATE_PRIORITY = (
    "aa0100560037640103020000000000000000000000000000000000000000000000000000"
    "000000000000000000010135443742454306354437424543423136413535343942363631"
    "433431303733464341344244314434353145e8ec"
)


def _recorder(into: list):
    async def _setting(iot_id, cmd, payload):
        into.append((iot_id, cmd, payload))

    return _setting


class _Api:
    """Only the field the client reads out of it while being built."""

    user_id = "someone"


class _Client:
    """The real client with its two round trips replaced.

    ``_ask`` and ``_setting`` are the seam: everything below them is HTTP, and
    everything above them -- the decode, the remembering, the payload the
    setting is built from -- is what this is about.
    """

    def __init__(self, replies: dict[str, str] | None = None) -> None:
        self.client = rtcx_module.RtcxClient(None, _Api())
        self.sent: list[tuple[str, int, bytes]] = []
        self.replies = replies or {}

        async def _ask(iot_id, frame_type, cmd, payload=b"\x00"):
            return self.replies.get(iot_id)

        self.client._ask = _ask
        self.client._setting = _recorder(self.sent)

    def read(self, iot_id=IOT, model="X783"):
        return asyncio.run(self.client.async_device_state(iot_id, model))

    def set_mode(self, mode, iot_id=IOT, model="X783"):
        asyncio.run(self.client.async_set_charging_mode(iot_id, mode, model))
        return self.sent[-1][2]


def test_the_frame_this_rests_on_says_what_it_claims():
    # If the fixture stops being a priority reply with a non-zero first
    # parameter, every assertion below passes for the wrong reason.
    body = rtcx_module.frame_body(STATE_PRIORITY, rtcx_module.FRAME_QUERY, 1)
    assert body[4] == 3
    assert body[5] == 2
    assert not any(body[6:40])


def test_a_preset_is_set_with_the_parameters_it_was_carrying():
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    payload = c.set_mode(3)
    assert payload[0] == 3
    assert len(payload) == 1 + rtcx_module.CHARGING_MODE_PARAMS
    assert payload[1] == 2, "the priority byte the app set was discarded"
    assert not any(payload[2:])


def test_a_mode_never_seen_running_is_set_with_zeros():
    # Nothing has been watched running in `adaptive_power`, and inventing its
    # parameters would be worse than sending none.
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    payload = c.set_mode(0)
    assert payload == bytes([0]) + bytes(rtcx_module.CHARGING_MODE_PARAMS)


def test_one_charger_does_not_answer_for_another():
    # One client serves a whole account; a block learnt from one charger says
    # nothing about the next one's settings.
    c = _Client({IOT: STATE_PRIORITY})
    c.read(IOT)
    assert c.set_mode(3, OTHER) == bytes([3]) + bytes(rtcx_module.CHARGING_MODE_PARAMS)
    assert c.set_mode(3, IOT)[1] == 2


def test_a_reply_that_never_came_teaches_nothing():
    c = _Client({})
    assert c.read() is None
    assert c.set_mode(3) == bytes([3]) + bytes(rtcx_module.CHARGING_MODE_PARAMS)


def test_the_160w_block_stops_where_its_screensaver_begins():
    """The 160W's block is 26 bytes, and its screensaver group sits right after.

    Built here rather than captured -- nobody on this side has that charger --
    so it proves the arithmetic against the layout the decode already uses, not
    the layout itself. That is measured in `test_the_tail_moves_with_the_parameter_block`.
    """
    body = bytearray(59)
    body[4] = 1
    params = bytes(range(0xA0, 0xA0 + 26))
    body[5:31] = params
    # Distinctive, so copying too much is visible rather than plausible.
    body[31:34] = b"\xee\xee\xee"
    body[34:40] = b"ABCDEF"

    frame = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))
    c = _Client({IOT: frame})
    assert c.read(model="X776") is not None

    kept = c.client._mode_params[(IOT, 1)]
    assert kept == params
    assert len(kept) == 26
    assert b"\xee" not in kept, "the screensaver group was copied into the parameters"


def test_a_charger_read_at_a_borrowed_layout_is_not_remembered():
    """An unknown model is read at the X783's offsets, and that is fine to show.

    It is not fine to keep: these bytes exist to be written back, and on a 160W
    the X783's offsets take 35 where the block is 26 -- the screensaver group
    and the wallpaper id ride along. `state_writable` refuses that write today;
    a remembered block would be a way for it to arrive tomorrow.
    """
    body = bytearray(59)
    body[4] = 1
    body[5:31] = bytes(range(0xA0, 0xA0 + 26))
    body[31:34] = b"\xee\xee\xee"
    body[34:40] = b"ABCDEF"

    frame = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))
    c = _Client({IOT: frame})
    # Read as a charger whose model nobody could name -- which is how an X776
    # looks on the polls before its product lookup answers.
    assert c.read(model=None) is not None
    assert c.client._mode_params == {}
    assert c.set_mode(1) == bytes([1]) + bytes(rtcx_module.CHARGING_MODE_PARAMS)


def test_all_zeros_is_an_answer_and_not_an_absence(caplog):
    """A preset whose parameters really are zero must not read as never-seen.

    Both send the same frame, so the difference only shows in the log -- and a
    warning that cries wolf on every ordinary mode change is one nobody reads
    when the real one arrives. (This does not discriminate `is None` from
    truthiness: `bytes` are falsy only when empty. It pins the behaviour, not
    the spelling.)
    """
    body = bytearray(86)
    body[4] = 0
    body[43:49] = b"ABCDEF"
    frame = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))
    c = _Client({IOT: frame})
    c.read()

    caplog.clear()
    assert c.set_mode(0) == bytes(1 + rtcx_module.CHARGING_MODE_PARAMS)
    assert "has not been seen running" not in caplog.text

    # And the mode that genuinely has not been seen still says so.
    assert c.set_mode(2) == bytes([2]) + bytes(rtcx_module.CHARGING_MODE_PARAMS)
    assert "has not been seen running" in caplog.text


def test_what_was_learned_survives_a_restart():
    """A mode's parameters can only be learned while that mode is running.

    So a process that forgets them sends the next mode change out empty, and
    the charger has no copy to fall back on -- which is the original bug,
    arriving once after every restart.
    """
    learned = _Client({IOT: STATE_PRIORITY})
    learned.read()
    saved = learned.client.mode_params_snapshot()
    assert saved == {f"{IOT}:3": learned.client._mode_params[(IOT, 3)].hex()}

    # A new process, told only what the store held. Nothing is read.
    restarted = _Client()
    restarted.client = rtcx_module.RtcxClient(None, _Api(), mode_params=saved)
    restarted.client._setting = _recorder(restarted.sent)
    assert restarted.set_mode(3)[1] == 2


def test_a_store_written_by_something_else_does_not_stop_the_charger():
    """The file outlives this code, so a line it cannot read is dropped.

    One mode change going out empty is a smaller price than an integration
    that refuses to start.
    """
    client = rtcx_module.RtcxClient(
        None,
        _Api(),
        mode_params={
            f"{IOT}:3": "02" + "00" * 34,
            f"{IOT}:notanumber": "00" * 35,
            f"{IOT}:1": "not hex at all",
            # Not a string at all: `bytes.fromhex` raises TypeError here, and
            # letting that out would fail the config entry on every retry.
            f"{IOT}:6": None,
            f"{IOT}:7": ["00" * 35],
            # Lengths that are not a block on any model measured. The empty one
            # is the dangerous shape: `bytes.fromhex("")` raises nothing, and a
            # block of no bytes would put a one-byte payload on the wire.
            f"{IOT}:2": "",
            f"{IOT}:4": "00" * 34,
            f"{IOT}:5": "00" * 200,
        },
    )
    assert set(client._mode_params) == {(IOT, 3)}


def test_a_store_of_the_wrong_shape_is_ignored_rather_than_fatal():
    # Read at startup, so raising here fails the config entry, which retries
    # into the same crash. The cache is relearned in a minute; the integration
    # is not.
    for wrong in ([{"a": "b"}], "a string", 7):
        assert rtcx_module.RtcxClient(None, _Api(), mode_params=wrong)._mode_params == {}


def test_a_dropped_entry_does_not_shorten_the_payload():
    # The point of refusing them: whatever survives is a whole block, so the
    # frame that reaches the charger is the length the command takes.
    c = _Client()
    c.client = rtcx_module.RtcxClient(None, _Api(), mode_params={f"{IOT}:3": ""})
    c.client._setting = _recorder(c.sent)
    assert len(c.set_mode(3)) == 1 + rtcx_module.CHARGING_MODE_PARAMS


def test_a_block_of_the_wrong_model_s_length_is_not_sent(caplog):
    """26 bytes into a 35-byte command, or the reverse, is a write gone astray.

    Unreachable while the cache is keyed by the charger -- one charger is one
    model -- so this guards the direction the code could be taken later, which
    is the direction `protocol.py` spends a paragraph warning about.
    """
    c = _Client()
    c.client = rtcx_module.RtcxClient(
        None, _Api(), mode_params={f"{IOT}:3": "00" * 26}
    )
    c.client._setting = _recorder(c.sent)

    payload = c.set_mode(3)
    assert len(payload) == 1 + 35, "a 160W block was sent to a 300W"
    assert "26 bytes where" in caplog.text

    # And the same block is the right length for the model it came from.
    c.sent.clear()
    asyncio.run(c.client.async_set_charging_mode(IOT, 3, "X776"))
    assert len(c.sent[-1][2]) == 1 + 26


def test_a_mode_never_seen_is_set_with_that_model_s_own_length():
    # The fallback is as model-specific as the block it stands in for: 35 zeros
    # into the 160W's 26-byte block would land on its screensaver group.
    c = _Client()
    assert len(c.set_mode(1, model="X776")) == 1 + 26
    assert len(c.set_mode(1, model="X783")) == 1 + 35


def test_an_unmeasured_model_is_not_written_to_at_all():
    """Reading at a borrowed layout is recoverable; writing at one is not.

    `state_layout` answers with the X783's where it has not been told, which is
    the right guess for a reading and the wrong one for a frame that goes to a
    charger. `state_writable` refuses the same charger a layer up; this refuses
    at the layer that touches the hardware.
    """
    c = _Client()
    for unknown in (None, "X999"):
        with pytest.raises(rtcx_module.UgreenError):
            asyncio.run(c.client.async_set_charging_mode(IOT, 3, unknown))
    assert c.sent == []


def test_a_mode_the_charger_refuses_is_warned_about_every_time(caplog):
    """Because a block is learned from the mode the charger reports being in.

    A charger that took the empty block is then in that mode, so the next read
    learns it and the warning is over. A charger that refused it never entered
    the mode -- `dc_turbo` on an X783 -- so there is nothing to learn and the
    next attempt is in exactly the same position. Saying so again is right: the
    change really is not taking.
    """
    c = _Client()
    for _ in range(3):
        c.set_mode(2)
    assert caplog.text.count("has not been seen running") == 3

    # And the other way: once the charger reports the mode, it goes quiet.
    body = bytearray(86)
    body[4] = 2
    body[43:49] = b"ABCDEF"
    c.replies[IOT] = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))
    c.read()
    caplog.clear()
    c.set_mode(2)
    assert "has not been seen running" not in caplog.text


def test_a_custom_mode_reaches_the_reading():
    """The wire between the decode and the entities, which nothing ran.

    `tests/test_protocol.py` covers the decode and `tests_ha` covers the
    sensors, and both passed while the line joining them was absent: the
    integration tests replace the whole client and hand the coordinator a
    state dict that already contains "custom", so `async_device_state` never
    runs. Cutting `parse_custom_mode` out of it left every test in both suites
    green while the six sensors quietly stopped existing. This is the one that
    goes red for it.

    Built rather than captured, because what is under test is the wiring and
    not the layout -- the layout has real frames of its own, two files over.
    """
    body = bytearray(86)
    body[4] = 4
    body[5:16] = bytes([0, 60, 0, 140, 0, 30, 0, 20, 0, 30, 1])
    for index, mask in enumerate((0xFD, 0xFD, 0x25, 0x0D, 0x25, 0x01)):
        body[16 + 4 * index : 20 + 4 * index] = mask.to_bytes(4, "big")
    body[43:49] = b"ABCDEF"

    frame = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))
    groups = _Client({IOT: frame}).read()["custom"]

    assert [g["port"] for g in groups] == ["C1", "C2", "C3", "C4", "C5", "C6+A"]
    assert [g["limit"] for g in groups] == [60, 140, 30, 20, 30, 15]


# --- the ports `priority` charges first -------------------------------------


def _priority_reply(mask: int, rest: bytes = b"") -> str:
    """The fixture's charger with another choice in the app, and optionally
    something distinctive after the mask, so a write that zeroes the rest of the
    block is visible rather than plausible."""
    body = bytearray(rtcx_module.frame_body(STATE_PRIORITY, rtcx_module.FRAME_QUERY, 1))
    body[5] = mask
    body[6 : 6 + len(rest)] = rest
    return rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))


def test_the_fixture_s_charger_puts_c2_first():
    # 02 is the byte the module docstring is about: that charger's owner had
    # C2 first: that charger's priority port was C2 when the reply was taken.
    assert _Client({IOT: STATE_PRIORITY}).read()["priority"] == ["C2"]


def test_the_ports_are_written_as_the_mask_in_the_priority_frame():
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    asyncio.run(c.client.async_set_priority_ports(IOT, ["C1", "C3"], "X783"))
    payload = c.sent[-1][2]
    assert payload[0] == 3, "the mode byte has to stay priority"
    assert payload[1] == 0b101
    assert len(payload) == 1 + rtcx_module.CHARGING_MODE_PARAMS


def test_the_rest_of_the_block_goes_back_as_it_came():
    """Only the mask moved when the choice changed in the app, so only it changes.

    Nothing after the mask has been seen non-zero under `priority`, so these
    bytes are made up; the point is that whatever the charger reported there
    is what it gets back.
    """
    c = _Client({IOT: _priority_reply(0b010, b"\x77\x66")})
    c.read()
    asyncio.run(c.client.async_set_priority_ports(IOT, ["C1", "C2", "C3"], "X783"))
    payload = c.sent[-1][2]
    assert payload[1] == 0b111
    assert payload[2:4] == b"\x77\x66"
    assert not any(payload[4:])


def test_no_port_first_is_not_sent():
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    with pytest.raises(rtcx_module.UgreenError):
        asyncio.run(c.client.async_set_priority_ports(IOT, [], "X783"))
    with pytest.raises(ValueError):
        asyncio.run(c.client.async_set_priority_ports(IOT, ["C4"], "X783"))
    assert c.sent == []


def test_priority_ports_are_not_written_to_an_unmeasured_model():
    c = _Client()
    for unknown in (None, "X999"):
        with pytest.raises(rtcx_module.UgreenError):
            asyncio.run(c.client.async_set_priority_ports(IOT, ["C1"], unknown))
    assert c.sent == []


# --- the DC turbo settings ---------------------------------------------------


def _turbo_reply(volts_byte: int, always_on: int, rest: bytes = b"") -> str:
    """The fixture's charger put in `dc_turbo`, with something distinctive
    after the pair when asked, so a write that zeroes it shows."""
    body = bytearray(rtcx_module.frame_body(STATE_PRIORITY, rtcx_module.FRAME_QUERY, 1))
    body[4] = rtcx_module.DC_TURBO_MODE
    body[5] = volts_byte
    body[6] = always_on
    body[7 : 7 + len(rest)] = rest
    return rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body))


def test_a_charger_in_dc_turbo_reads_its_voltage_and_switch():
    state = _Client({IOT: _turbo_reply(3, 0)}).read()
    assert state["dc_turbo"] == {"voltage": 20, "always_on": False}
    assert state["priority"] is None


def test_the_voltage_is_written_alone():
    c = _Client({IOT: _turbo_reply(3, 1, b"\x55")})
    c.read()
    asyncio.run(c.client.async_set_dc_turbo(IOT, "X783", voltage=15))
    payload = c.sent[-1][2]
    assert payload[0] == 2, "the mode byte has to stay dc_turbo"
    assert payload[1] == 2, "15 V"
    assert payload[2] == 1, "Always On went back as it came"
    assert payload[3] == 0x55
    assert len(payload) == 1 + rtcx_module.CHARGING_MODE_PARAMS


def test_always_on_is_written_alone():
    c = _Client({IOT: _turbo_reply(1, 0, b"\x55")})
    c.read()
    asyncio.run(c.client.async_set_dc_turbo(IOT, "X783", always_on=True))
    payload = c.sent[-1][2]
    assert payload[:4] == bytes([2, 1, 1, 0x55])


def test_dc_turbo_never_seen_is_not_written_one_byte_at_a_time():
    """The other byte would go out as 0, and a voltage of 0 is refused."""
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    with pytest.raises(rtcx_module.UgreenError):
        asyncio.run(c.client.async_set_dc_turbo(IOT, "X783", always_on=True))
    assert c.sent == []


def test_a_voltage_the_app_does_not_offer_is_refused():
    c = _Client({IOT: _turbo_reply(3, 0)})
    c.read()
    with pytest.raises(ValueError):
        asyncio.run(c.client.async_set_dc_turbo(IOT, "X783", voltage=9))
    assert c.sent == []


def test_dc_turbo_is_not_written_to_an_unmeasured_model():
    c = _Client()
    for unknown in (None, "X999"):
        with pytest.raises(rtcx_module.UgreenError):
            asyncio.run(c.client.async_set_dc_turbo(IOT, unknown, voltage=12))
    assert c.sent == []


# --- the record of state changes ---------------------------------------------
#
# What someone mapping a charger nobody here has sends back: change one setting
# in the app, and the byte that moved is the answer.


def _counting(replies: dict[str, str]):
    """A client that also counts how often it asked the charger anything."""
    c = _Client(replies)
    c.asked = 0
    ask = c.client._ask

    async def _ask(*args, **kwargs):
        c.asked += 1
        return await ask(*args, **kwargs)

    c.client._ask = _ask
    return c


def test_the_first_reply_is_written_down_whole():
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    (entry,) = c.client.state_changes[IOT]
    assert entry["moved"] is None
    assert entry["model"] == "X783"
    assert entry["mode"] == "priority"
    body = rtcx_module.frame_body(STATE_PRIORITY, rtcx_module.FRAME_QUERY, 1)
    assert entry["body"] == body.hex()
    assert entry["length"] == len(body)


def test_the_same_reply_again_is_not_a_change():
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    c.read()
    assert len(c.client.state_changes[IOT]) == 1


def test_a_change_says_which_bytes_moved():
    """Byte 5 is the priority mask: C2 alone, then C1 with C3."""
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    c.replies[IOT] = _priority_reply(0b101)
    c.read()
    assert c.client.state_changes[IOT][-1]["moved"] == [[5, "02", "05"]]


def test_a_reply_that_grows_says_so_byte_by_byte():
    """The 160W's reply grew by six bytes when a picture was added."""
    body = bytearray(rtcx_module.frame_body(STATE_PRIORITY, rtcx_module.FRAME_QUERY, 1))
    longer = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes(body) + b"ABCDEF")
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    c.replies[IOT] = longer
    c.read()
    moved = c.client.state_changes[IOT][-1]["moved"]
    assert moved == [[len(body) + i, None, f"{ch:02x}"] for i, ch in enumerate(b"ABCDEF")]


def test_the_debug_log_says_the_change_and_not_whose_charger(caplog):
    """The log is downloaded and posted in public, like the diagnostics."""
    caplog.set_level(logging.DEBUG, logger=rtcx_module.__name__)
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    c.replies[IOT] = _priority_reply(0b100)
    c.read()
    assert "byte 5 02>04" in caplog.text
    assert rtcx_module.charger_tag(IOT) in caplog.text
    assert IOT not in caplog.text


def test_without_debug_logging_nothing_is_said(caplog):
    caplog.set_level(logging.INFO, logger=rtcx_module.__name__)
    c = _Client({IOT: STATE_PRIORITY})
    c.read()
    c.replies[IOT] = _priority_reply(0b100)
    c.read()
    assert "byte 5" not in caplog.text
    assert len(c.client.state_changes[IOT]) == 2, "the record is kept either way"


def test_a_charger_nobody_has_mapped_is_asked_only_while_debug_logging(caplog):
    """Read for the record and nothing else: no state comes back from it."""
    caplog.set_level(logging.INFO, logger=rtcx_module.__name__)
    c = _counting({IOT: STATE_PRIORITY})
    assert c.read(model="X999") is None
    assert c.asked == 0

    caplog.set_level(logging.DEBUG, logger=rtcx_module.__name__)
    assert c.read(model="X999") is None
    assert c.asked == 1
    assert c.client.state_changes[IOT][-1]["model"] == "X999"


def test_the_record_is_a_session_long_not_a_history():
    c = _Client({IOT: STATE_PRIORITY})
    for mask in range(1, rtcx_module.STATE_CHANGES_KEPT + 10):
        c.replies[IOT] = _priority_reply(mask % 256)
        c.read()
    assert len(c.client.state_changes[IOT]) == rtcx_module.STATE_CHANGES_KEPT


def test_a_power_report_is_logged_when_it_changes(caplog):
    caplog.set_level(logging.DEBUG, logger=rtcx_module.__name__)
    c = _Client()
    frame = "aa06002000c70005006301000000000000000035001f00a40100000000000000050005005c4d"
    c.client._note_power(IOT, "X776", frame)
    c.client._note_power(IOT, "X776", frame)
    assert caplog.text.count("power report of X776") == 1
    assert IOT not in caplog.text



def test_a_wi_fi_name_is_read_as_utf8_and_hidden_from_then_on():
    """A network can be named in any script, and it is the household's own."""
    from conftest import logsafe

    name = "Дом_WiFi_5G"
    frame = rtcx_module.build_frame(
        rtcx_module.FRAME_QUERY, rtcx_module.QUERY_GET_WIFI_SSID, name.encode()
    )
    logsafe._known.clear()
    logsafe._compiled = None
    try:
        c = _Client({IOT: frame})
        text = asyncio.run(c.client.async_text_query(IOT, rtcx_module.QUERY_GET_WIFI_SSID))
        assert text == name
        assert logsafe.scrub(f"joined {name}; frame {frame}") == (
            f"joined <wifi>; frame {frame[:8]}<wifi>{frame[8 + 2 * len(name.encode()):]}"
        )
    finally:
        logsafe._known.clear()
        logsafe._compiled = None



def test_a_wi_fi_name_that_is_not_utf8_is_hidden_as_its_bytes():
    from conftest import logsafe

    raw = b"\xff\xfeNet\x80"
    frame = rtcx_module.build_frame(rtcx_module.FRAME_QUERY, rtcx_module.QUERY_GET_WIFI_SSID, raw)
    logsafe._known.clear()
    logsafe._compiled = None
    try:
        c = _Client({IOT: frame})
        asyncio.run(c.client.async_text_query(IOT, rtcx_module.QUERY_GET_WIFI_SSID))
        assert raw.hex() not in logsafe.scrub(frame.lower())
    finally:
        logsafe._known.clear()
        logsafe._compiled = None


def test_a_serial_cut_short_with_ff_does_not_read_as_a_whole_one():
    """A 160W's answer in #62, its characters swapped: the coordinator tells it by its tail."""
    from conftest import protocol

    frame = rtcx_module.build_frame(
        rtcx_module.FRAME_QUERY, protocol.QUERY_GET_SN, b"FF7K0" + b"\xff" * 12
    )
    text = asyncio.run(_Client({IOT: frame}).client.async_text_query(IOT, protocol.QUERY_GET_SN))
    assert text == "FF7K0" + "\ufffd" * 12


def test_the_bytes_of_an_identifier_are_not_listed_one_by_one(caplog):
    """A MAC inside a body, spread over the list of what moved, is the MAC."""
    from conftest import logsafe

    mac = "EC:1A:C3:00:00:01"
    logsafe._known.clear()
    logsafe._compiled = None
    try:
        logsafe.remember_charger(IOT, "FF7J0000000000001", mac)
        caplog.set_level(logging.DEBUG, logger=rtcx_module.__name__)
        c = _Client()
        c.client._note_state(IOT, "X999", bytes.fromhex("0004000000000000ff"))
        c.client._note_state(IOT, "X999", bytes.fromhex("0004ec1ac3000001ff"))
        moved = c.client.state_changes[IOT][-1]["moved"]
    finally:
        logsafe._known.clear()
        logsafe._compiled = None
    assert moved == [[2, "??", "??"], [3, "??", "??"], [4, "??", "??"], [7, "??", "??"]]
    for byte in ("ec", "1a", "c3"):
        assert f">{byte}" not in caplog.text


def test_a_gateway_network_error_does_not_carry_aiohttp_s_own_along(monkeypatch):
    """aiohttp's message is the URL; Home Assistant would print it under the error."""
    import aiohttp

    class _Session:
        def post(self, url, **_kwargs):
            raise aiohttp.InvalidURL(url + "?secret=1")

    client = rtcx_module.RtcxClient(_Session(), _Api())
    client._app = {"appKey": "k", "appSecret": "s", "appGatewayDomain": "gw.example"}
    with pytest.raises(rtcx_module.UgreenError) as err:
        asyncio.run(client._call("/thing/properties/get", {}))
    assert err.value.__cause__ is None and err.value.__suppress_context__


def _x776(body_hex: str) -> str:
    return rtcx_module.build_frame(rtcx_module.FRAME_QUERY, 1, bytes.fromhex(body_hex))


def test_the_160w_s_library_is_read_to_the_end_of_the_reply():
    """No count byte to go by: six bytes a picture, and an empty slot skipped."""
    from test_protocol import X776_NEW_PICTURE

    state = _Client({IOT: _x776(X776_NEW_PICTURE.hex())}).read(model="X776")
    assert state["wallpaper"] == "438EF2"
    assert state["wallpapers"] == ["3E7F82", "EA1A3B", "FC1C77", "438EF2"]
    assert state["charging_mode"] == "custom"
    assert state["port_outputs"] == {"C-Cable": True, "C1": True, "C2 & A": True}
    # The 59-byte reply from the start of #2: two pictures and an empty slot.
    early = (
        "000464010100000001efffff65000001efffff65000001efffff6100000100013333"
        "ffffffffffff05334537463832454131413342ffffffffffff"
    )
    state = _Client({IOT: _x776(early)}).read(model="X776")
    assert state["wallpapers"] == ["3E7F82", "EA1A3B"]
    assert state["wallpaper"] is None
    assert state["charging_mode"] == "thermal_safe"

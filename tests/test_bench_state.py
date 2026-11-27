# SPDX-License-Identifier: LicenseRef-Proprietary

"""Check how the bench decodes the bridge.DeviceState from GET /api/system/state.

Adapted from tools/hil/tests/test_state_decode.py at firmware 3d26eaeaecad7ae9a33a1241ec08d3eff3357b45.
See src/py_uma/_generated/FIRMWARE-LICENSE.
"""
import json

import pytest

from py_uma.bench_diagnostics import decode_state, pb
from validation.device_state_fixture import FIXTURES, differences, is_default


def test_the_state_reads_as_the_bridges_json_did():
    """Every field under its JSON name and in its JSON place, numbers as numbers (64-bit ones
    too), the fields the encoding leaves out at their defaults: firmware and the two heap totals
    at the top, the log tags split into a list and a map, the clock's time a decimal string."""
    expected = json.loads((FIXTURES / "full.json").read_text(encoding="utf-8"))
    body = (FIXTURES / "full.pb").read_bytes()
    assert differences(decode_state(body), expected) == []


def _assert_defaults(empty, populated, path=()):
    assert type(empty) is type(populated), path
    if path == ("log", "levels"):
        assert empty == {}, path
    elif path == ("clock", "now_ns"):
        assert empty == "0", path
    elif isinstance(populated, dict):
        assert empty.keys() == populated.keys(), path
        for key, value in populated.items():
            _assert_defaults(empty[key], value, (*path, key))
    else:
        assert is_default(empty), path


def test_an_empty_state_has_the_populated_states_fields_at_their_defaults():
    body = (FIXTURES / "full.pb").read_bytes()
    _assert_defaults(decode_state(b""), decode_state(body))


def test_the_state_reads_ethernet_fields_from_the_wire():
    expected = {"running": True, "link": True, "speed_mbps": 100, "full_duplex": True,
                "ip": "192.0.2.22"}
    state = pb.DeviceState(ethernet=expected)
    ethernet = decode_state(state.SerializeToString())["ethernet"]
    assert ethernet.keys() == expected.keys()
    assert differences(ethernet, expected) == []


def test_the_comparison_sees_a_wrong_type_a_lost_key_and_a_key_out_of_place():
    """The check above: 37 is not True or "37", a key the JSON had must be there, and a key of
    the decoded state's own fails unless it is at its default."""
    written = {"a": {"b": 37, "c": "x"}}
    assert differences({"a": {"b": 37, "c": "x", "new": 0}}, written) == []
    assert differences({"a": {"b": True, "c": "x"}}, written) == ["a.b: True, where the JSON had 37"]
    assert differences({"a": {"b": "37"}}, written) == ["a.c: missing",
                                                         "a.b: '37', where the JSON had 37"]
    assert differences({"a": {"b": 37, "c": "x", "d": 1}}, written) == [
        "a.d: 1, which the JSON did not have"]


def test_a_body_that_does_not_decode_is_a_value_error():
    """As a body that was not JSON was: the readers that wait out a restarting speaker catch it."""
    with pytest.raises(ValueError, match="does not decode as bridge.DeviceState"):
        decode_state(b'{"wifi": {"connected": true}}')

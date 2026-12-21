# SPDX-FileCopyrightText: 2026 x-tech UG (haftungsbeschränkt)
# SPDX-License-Identifier: Apache-2.0

"""Check how the bench decodes the bridge.DeviceState from GET /api/system/state.

Adapted from tools/hil/tests/test_state_decode.py at firmware 3d26eaeaecad7ae9a33a1241ec08d3eff3357b45.
"""
import json
from pathlib import Path

import pytest

from py_uma.device_state import decode_state, pb

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "device-state"


def _differences(read, written, path: str = "") -> list[str]:
    """Where @p read, the decoded state, differs from @p written, the JSON: a value or a type
    (1, 1.0, True and "1" all differ), a key it lacks, or a key of its own that is not at its
    default."""
    if isinstance(read, dict) and isinstance(written, dict):
        found = [f"{path}{key}: missing" for key in written if key not in read]
        found += [f"{path}{key}: {read[key]!r}, which the JSON did not have" for key in read
                  if key not in written and not _default(read[key])]
        for key in read.keys() & written.keys():
            found += _differences(read[key], written[key], f"{path}{key}.")
        return found
    if isinstance(read, list) and isinstance(written, list) and len(read) == len(written):
        return [line for index, (item, expected) in enumerate(zip(read, written))
                for line in _differences(item, expected, f"{path}{index}.")]
    if type(read) is not type(written) or read != written:
        return [f"{path.rstrip('.')}: {read!r}, where the JSON had {written!r}"]
    return []


def _default(value) -> bool:
    return all(map(_default, value.values())) if isinstance(value, dict) else not value


def test_the_state_reads_as_the_bridges_json_did():
    """Every field under its JSON name and in its JSON place, numbers as numbers (64-bit ones
    too), the fields the encoding leaves out at their defaults: firmware and the two heap totals
    at the top, the log tags split into a list and a map, the clock's time a decimal string."""
    expected = json.loads((FIXTURES / "full.json").read_text(encoding="utf-8"))
    body = (FIXTURES / "full.pb").read_bytes()
    assert _differences(decode_state(body), expected) == []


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
        assert _default(empty), path


def test_an_empty_state_has_the_populated_states_fields_at_their_defaults():
    body = (FIXTURES / "full.pb").read_bytes()
    _assert_defaults(decode_state(b""), decode_state(body))


def test_the_state_reads_ethernet_fields_from_the_wire():
    expected = {"running": True, "link": True, "speed_mbps": 100, "full_duplex": True,
                "ip": "192.0.2.22"}
    state = pb.DeviceState(ethernet=expected)
    ethernet = decode_state(state.SerializeToString())["ethernet"]
    assert ethernet.keys() == expected.keys()
    assert _differences(ethernet, expected) == []


def test_microphone_privacy_preserves_unknown_and_explicit_false():
    state = pb.DeviceState(speaker={"catalog_revision": 1})
    assert "microphone_privacy" not in decode_state(state.SerializeToString())["speaker"]
    for muted in (False, True):
        state.speaker.microphone_privacy = muted
        assert decode_state(state.SerializeToString())["speaker"]["microphone_privacy"] is muted


def test_the_comparison_sees_a_wrong_type_a_lost_key_and_a_key_out_of_place():
    """The check above: 37 is not True or "37", a key the JSON had must be there, and a key of
    the decoded state's own fails unless it is at its default."""
    written = {"a": {"b": 37, "c": "x"}}
    assert _differences({"a": {"b": 37, "c": "x", "new": 0}}, written) == []
    assert _differences({"a": {"b": True, "c": "x"}}, written) == ["a.b: True, where the JSON had 37"]
    assert _differences({"a": {"b": "37"}}, written) == ["a.c: missing",
                                                          "a.b: '37', where the JSON had 37"]
    assert _differences({"a": {"b": 37, "c": "x", "d": 1}}, written) == [
        "a.d: 1, which the JSON did not have"]


def test_a_body_that_does_not_decode_is_a_value_error():
    """As a body that was not JSON was: the readers that wait out a restarting speaker catch it."""
    with pytest.raises(ValueError, match="does not decode as bridge.DeviceState"):
        decode_state(b'{"wifi": {"connected": true}}')

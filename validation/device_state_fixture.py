# SPDX-License-Identifier: LicenseRef-Proprietary

"""Compare the pinned firmware DeviceState fixture with its legacy JSON.

Originally adapted from tools/hil/tests/test_state_decode.py at firmware
3d26eaeaecad7ae9a33a1241ec08d3eff3357b45. See src/py_uma/_generated/FIRMWARE-LICENSE.
"""

from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "device-state"


def differences(read, written, path: str = "") -> list[str]:
    """Report a missing field, a type or value change, or a new non-default field."""
    if isinstance(read, dict) and isinstance(written, dict):
        found = [f"{path}{key}: missing" for key in written if key not in read]
        found += [f"{path}{key}: {read[key]!r}, which the JSON did not have" for key in read
                  if key not in written and not is_default(read[key])]
        for key in read.keys() & written.keys():
            found += differences(read[key], written[key], f"{path}{key}.")
        return found
    if isinstance(read, list) and isinstance(written, list) and len(read) == len(written):
        return [line for index, (item, expected) in enumerate(zip(read, written))
                for line in differences(item, expected, f"{path}{index}.")]
    if type(read) is not type(written) or read != written:
        return [f"{path.rstrip('.')}: {read!r}, where the JSON had {written!r}"]
    return []


def is_default(value) -> bool:
    return all(map(is_default, value.values())) if isinstance(value, dict) else not value

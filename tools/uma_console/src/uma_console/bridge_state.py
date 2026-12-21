# SPDX-FileCopyrightText: 2026 x-tech UG (haftungsbeschränkt)
# SPDX-License-Identifier: Apache-2.0

"""Prints the state of the bridge at ADDRESS (HIL_BRIDGE by default) as JSON. A Debug build's
GET /api/system/state answers a serialized bridge.DeviceState, which this decodes as the bench
reads it (hil.decode_state). It only reads, like curl, and takes no bench lease.

    uma-bridge-state [ADDRESS]
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from py_uma.device_state import read_http_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("address", nargs="?", help="the bridge's address (default: HIL_BRIDGE)")
    args = parser.parse_args(argv)
    address = args.address or os.environ.get("HIL_BRIDGE")
    if not address:
        print("set HIL_BRIDGE to the bridge's address", file=sys.stderr)
        return 1
    try:
        state = read_http_state(address, timeout=5.0)
    except (OSError, ValueError) as error:
        print(f"bridge_state: {error}", file=sys.stderr)
        return 1
    json.dump(state, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())

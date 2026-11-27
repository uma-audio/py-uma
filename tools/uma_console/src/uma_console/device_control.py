# SPDX-License-Identifier: LicenseRef-Proprietary

"""Bridge device controls over Conductor UDP; no HTTP requests."""

import argparse
import json
import sys

from py_uma.device_control import ACTIONS, MEDIA_ACTIONS, MEDIA_SUBMIT, DeviceControlError, run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--address", help="Bluetooth address for forget")
    parser.add_argument("--name", help="speaker display name for set-name")
    parser.add_argument("--url", help="HTTP(S) media URL for play-music or play-announcement")
    parser.add_argument(
        "--id", help="media operation ID, generated for a new submission when omitted"
    )
    parser.add_argument("--gain", type=int, help="announcement gain, between 0 and 100")
    parser.add_argument("--port", type=int, default=4011)
    parser.add_argument("--node-id", help="refuse commands unless this node ID matches")
    parser.add_argument("--tag", default="*")
    parser.add_argument("--level", default="info")
    parser.add_argument("--module", type=int, default=0, help="STM32 module ID, 0 = all")
    args = parser.parse_args(argv)
    try:
        if args.action in MEDIA_ACTIONS:
            submit = args.action in MEDIA_SUBMIT
            if args.id == "" or (args.id is None and not submit):
                raise ValueError(f"{args.action} requires an operation ID")
            if submit and not args.url:
                raise ValueError(f"{args.action} requires a media URL")
        result = run(
            args.host,
            args.action,
            address=args.address,
            port=args.port,
            expected_node=args.node_id,
            tag=args.tag,
            level=args.level,
            module=args.module,
            name=args.name,
            operation=args.id,
            url=args.url,
            gain=args.gain,
        )
    except (ValueError, OSError, DeviceControlError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

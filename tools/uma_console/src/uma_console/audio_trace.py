# SPDX-FileCopyrightText: 2026 x-tech UG (haftungsbeschränkt)
# SPDX-License-Identifier: Apache-2.0

"""Record audio buffer and timing samples from one or more speakers as JSON Lines.

By default each speaker pushes its audio part on Conductor's device topic.
--interval-ms polls just that part over a persistent HTTP connection (Debug firmware).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import math
import socket
import sys
import threading
import time
from collections import defaultdict, deque

from google.protobuf.json_format import MessageToDict  # type: ignore[import-untyped]
from py_uma import conductor
from py_uma.device_state import BRIDGE_DEVICE_SCHEMA, parse_device_state


class Capture:
    def __init__(self):
        self.seen = defaultdict(lambda: deque(maxlen=16))
        self.lock = threading.Lock()

    def sample(self, address, state):
        if not state.HasField("audio_trace"):
            return False
        trace = state.audio_trace
        with self.lock:
            key = (trace.node_id, trace.sample_us)
            if key not in self.seen[address]:
                # A UDP callback also runs when another part of the sample arrives.
                self.seen[address].append(key)
                row = {"address": address, "host_time_ns": time.time_ns()}
                for field in ("audio_trace", "sink", "clock", "conductor"):
                    if state.HasField(field):
                        row[field] = MessageToDict(
                            getattr(state, field),
                            preserving_proto_field_name=True,
                            always_print_fields_with_no_presence=True,
                        )
                print(json.dumps(row, separators=(",", ":")), flush=True)
        return True

    def device(self, subscription):
        device = subscription.device
        if device and device["schema"] == BRIDGE_DEVICE_SCHEMA:
            # Each audio part is self-contained. Never merge readings from different packets.
            for body in device["parts"].values():
                try:
                    if self.sample(subscription.address, parse_device_state(body)):
                        break
                except ValueError:
                    continue


def read_audio(connection):
    connection.request("GET", "/api/system/state?part=audio")
    response = connection.getresponse()
    body = response.read()
    if response.status != 200:
        raise ValueError(f"HTTP {response.status}")
    try:
        state = parse_device_state(body)
    except ValueError as exc:
        # The original recorder printed the underlying protobuf decode error.
        raise ValueError(str(exc.__cause__ or exc)) from exc
    if not state.HasField("audio_trace"):
        raise ValueError("firmware returned no audio_trace")
    return state


def poll(address, interval, stop, capture):
    connection = http.client.HTTPConnection(address, timeout=2)
    last_error = None
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                capture.sample(address, read_audio(connection))
                last_error = None
            except (OSError, http.client.HTTPException, ValueError) as exc:
                connection.close()
                if str(exc) != last_error:
                    print(f"{address}: {exc}", file=sys.stderr)
                    last_error = str(exc)
            # One outstanding read per speaker. Do not catch up after a stall.
            stop.wait(max(0, started + interval - time.monotonic()))
    finally:
        connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("addresses", nargs="+", metavar="ADDRESS", help="speaker IP or hostname")
    parser.add_argument("--duration", type=float, metavar="SECONDS", help="default: until Ctrl-C")
    parser.add_argument(
        "--interval-ms",
        type=int,
        metavar="MS",
        help="use the Debug HTTP audio snapshot at this interval (100 ms or longer)",
    )
    args = parser.parse_args(argv)
    if args.duration is not None and not (math.isfinite(args.duration) and args.duration > 0):
        parser.error("--duration must be finite and positive")
    if args.interval_ms is not None and args.interval_ms < 100:
        parser.error("--interval-ms must be at least 100")
    try:
        addresses = list(dict.fromkeys(socket.gethostbyname(a) for a in args.addresses))
    except OSError as exc:
        parser.error(str(exc))

    capture = Capture()
    stop = threading.Event()
    client = None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(addresses)) as pool:
            workers = []
            try:
                if args.interval_ms is None:
                    client = conductor.ControlClient(on_device=capture.device)
                    for address in addresses:
                        client.watch(address, topics=conductor.TOPICS["device"])
                else:
                    workers = [
                        pool.submit(poll, a, args.interval_ms / 1000, stop, capture)
                        for a in addresses
                    ]
                # Give feedback even on an open-ended UDP capture of unreachable or older firmware.
                started = time.monotonic()
                end = started + args.duration if args.duration else math.inf
                warned = False
                while time.monotonic() < end:
                    stop.wait(min(1, end - time.monotonic()))
                    for worker in workers:
                        if worker.done():
                            worker.result()
                    if not warned and time.monotonic() - started >= 5:
                        with capture.lock:
                            missing = set(addresses) - capture.seen.keys()
                        if missing:
                            print(
                                f"Waiting for audio_trace from {', '.join(sorted(missing))}",
                                file=sys.stderr,
                            )
                        warned = True
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
    finally:
        if client:
            client.close()
    missing = set(addresses) - capture.seen.keys()
    if missing:
        print(f"No audio_trace received from {', '.join(sorted(missing))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

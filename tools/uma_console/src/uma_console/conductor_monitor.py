"""Prints a node's resource monitor (docs/control.md): CPU per core and per task, memory.

Subscribes to the `monitor` topic only and prints every sample the node sends, once a second:

    uma-conductor-monitor <address> [--port 4011] [--json]

`--json` prints one JSON object per sample and line (the decoded `Monitor`), for plotting.
"""

from __future__ import annotations

import argparse
import json
import queue
import sys
import time

from py_uma import conductor


def table(monitor: dict) -> str:
    cores = "  ".join(f"core {i} {load:6.1%}" for i, load in enumerate(monitor["cores"]))
    lines = [
        f"uptime {monitor['uptime_ms'] / 1000:9.1f} s  over {monitor['interval_ms']} ms  {cores}  "
        f"sampling took {monitor['sample_us']} us"
    ]
    for kind, region in monitor["memory"].items():
        used = region["total"] - region["free"]
        lines.append(
            f"  {kind:8} {used / 1024:8.1f} of {region['total'] / 1024:8.1f} KiB used, "
            f"{region['free'] / 1024:7.1f} free (min {region['min_free'] / 1024:7.1f}, "
            f"largest block {region['largest_free'] / 1024:7.1f})"
        )
    lines.append(f"  {'task':16} {'core':>4} {'prio':>4} {'state':9} {'cpu':>7} {'stack free':>10}")
    for task in sorted(monitor["tasks"], key=lambda t: -t["cpu"]):
        core = "any" if task["core"] is None else str(task["core"])
        stack = f"{task['stack_free']}{' ext' if task['external_stack'] else ''}"
        lines.append(
            f"  {task['name']:16} {core:>4} {task['priority']:4} {task['state']:9} {task['cpu']:7.2%} "
            f"{stack:>10}"
        )
    if monitor["total_tasks"] > len(monitor["tasks"]):
        lines.append(
            f"  ({monitor['total_tasks'] - len(monitor['tasks'])} more tasks not in the packet)"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("address")
    parser.add_argument("--port", type=int, default=conductor.DEFAULT_PORT)
    parser.add_argument("--json", action="store_true", help="one JSON object per sample")
    arguments = parser.parse_args(argv)
    samples: queue.Queue[dict] = queue.Queue()

    def collect(subscription: conductor.Subscription) -> None:
        if subscription.monitor is not None:
            samples.put(subscription.monitor)

    client = conductor.ControlClient(on_monitor=collect)
    try:
        subscription = client.watch(arguments.address, arguments.port, conductor.TOPICS["monitor"])
        while True:
            try:
                monitor = samples.get(timeout=5.0)
            except queue.Empty:
                granted = subscription.granted
                reason = (
                    "the node has no resource monitor"
                    if granted is not None and not granted & conductor.TOPICS["monitor"]
                    else subscription.error(time.monotonic()) or "no sample"
                )
                print(f"{arguments.address}: {reason}", file=sys.stderr)
                continue
            print(json.dumps(monitor) if arguments.json else table(monitor) + "\n", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

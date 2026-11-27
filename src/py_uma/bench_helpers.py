# SPDX-License-Identifier: LicenseRef-Proprietary

"""Synchronous state and group readbacks for bench callers.

Adapted from tools/hil/hil/{__init__,soak,media}.py in firmware at
3d26eaeaecad7ae9a33a1241ec08d3eff3357b45. See _generated/FIRMWARE-LICENSE.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from . import bench


def watch(
    control: bench.ControlClient, address: str, port: int = bench.DEFAULT_PORT, timeout: float = 5.0
) -> dict:
    """Watch State and Debug and wait until both have arrived."""
    control.watch(address, port)
    state = control.wait_for_state(address, port, timeout=timeout, predicate=lambda s: bool(s["counters"]))
    if state is None:
        raise RuntimeError(f"no state from {address}:{port}")
    return state


def next_debug(
    control: bench.ControlClient,
    address: str,
    port: int = bench.DEFAULT_PORT,
    timeout: float = 3.0,
    *,
    after: int | None = None,
) -> dict:
    """Read a Debug sample newer than the supplied sequence or the sample seen on entry."""
    subscription = control.subscription(address, port)
    if subscription is None:
        raise RuntimeError(f"{address}:{port} is not watched, so no Debug sample comes from it")
    seen = subscription.debug_sequence if after is None else after
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        subscription = control.subscription(address, port)
        debug = subscription.debug if subscription is not None else None
        if debug is not None and debug["sequence"] != seen:
            return debug
        time.sleep(0.02)
    raise RuntimeError(f"no Debug sample from {address}:{port} within {timeout:g} s")


def node_values(state: dict, debug: dict | None = None) -> dict:
    """Project the node fields and optional Debug counters used by bench state readers."""
    if debug is not None:
        state = bench.merge_debug(state, debug)
    leader, clock = state["leader"], state["clock"]
    values = {
        "role": state["role"],
        "playing": leader["playing"],
        "followers": len(leader["followers"]),
        "selected_source": leader["selected_source"],
        "stream_codec": state["stream_codec"],
        "muted": state["volume"]["muted"],
        "sync_state": clock["sync_state"],
    }
    if state["counters"]:
        values.update(
            sync_diff_ns=clock["sync_diff_ns"], one_way_samples=clock["one_way_samples"],
            counters=dict(state["counters"]),
        )
    return values


class Node:
    """Own one State and Debug subscription until the caller closes it."""

    def __init__(
        self,
        address: str,
        port: int = bench.DEFAULT_PORT,
        timeout: float = 5.0,
        *,
        client_factory: Callable[[], bench.ControlClient] = bench.ControlClient,
    ) -> None:
        self.addr, self.port = address, port
        self.client = client_factory()
        try:
            self.client.watch(address, port)
            if self.client.wait_for_state(address, port, timeout=timeout) is None:
                raise RuntimeError(f"no state from {address}:{port}")
        except BaseException:
            self.client.close()
            raise

    def values(self, *, fresh: bool = False, timeout: float = 3.0) -> dict:
        """Read the latest State, optionally waiting for the next Debug sample."""
        debug = next_debug(self.client, self.addr, self.port, timeout) if fresh else None
        state = self.client.state(self.addr, self.port)
        if state is None:
            raise RuntimeError(f"no state from {self.addr}:{self.port}")
        return node_values(state, debug)

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Node:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def fresh_state(
    control: bench.ControlClient, address: str, port: int = bench.DEFAULT_PORT, *, now: float | None = None
) -> dict | None:
    """Read the latest State if it arrived within the control client's freshness window."""
    subscription = control.subscription(address, port)
    if subscription is None:
        return None
    if (time.monotonic() if now is None else now) - subscription.last_state > bench.STALE_AFTER:
        return None
    return subscription.state


def follower_locked(state: dict, leader_id: str | None = None) -> bool:
    """Check lock and subscription, optionally against a specific leader's wire ID."""
    return (
        state["role"] == "follower"
        and (leader_id is None or state["follower"]["leader_id"] == leader_id)
        and state["follower"]["subscribed"]
        and state["clock"]["state"] == "locked"
    )


def wait_for_join(
    control: bench.ControlClient,
    endpoint: tuple[str, int],
    leader_id: str,
    *,
    refused: bool = False,
    timeout: float = 30.0,
) -> str:
    """Wait for a locked follower or a full response without admission, and return the node ID."""
    def joined(state: dict) -> bool:
        if refused:
            return state["follower"]["last_reply"] == "full" and not state["follower"]["subscribed"]
        return follower_locked(state, leader_id)

    state = control.wait_for_state(*endpoint, predicate=joined, timeout=timeout)
    if state is None:
        outcome = "report full" if refused else "subscribe and lock"
        raise RuntimeError(f"{endpoint} did not {outcome}")
    return state["id"]

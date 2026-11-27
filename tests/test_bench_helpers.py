# SPDX-License-Identifier: LicenseRef-Proprietary

"""Bench readbacks adapted from the pinned firmware's host suites.

Node and Debug fixtures come from tools/hil/tests/test_node_values.py, and group
refusal assertions from tools/hil/tests/test_media_checks.py, at firmware
3d26eaeaecad7ae9a33a1241ec08d3eff3357b45. See src/py_uma/_generated/FIRMWARE-LICENSE.
"""

from types import SimpleNamespace

import pytest

from py_uma import bench as cc
from py_uma import bench_helpers


def debug_sample(*, sync_state: str = "no_sync", sync_diff_ns: int = 0, one_way_samples: int = 0,
                 counters: dict[str, int] | None = None, sequence: int = 1) -> dict:
    """A Debug sample (`bench_helpers.next_debug`), decoded from the protobuf the node sends: every counter
    0 unless @p counters names it."""
    values = dict.fromkeys(cc.COUNTER_NAMES, 0)
    unknown = set(counters or {}) - set(values)
    assert not unknown, f"Conductor counts no {sorted(unknown)}"
    values.update(counters or {})
    clock = cc.pb.Clock(sync_state=cc.SYNC_STATES.index(sync_state), sync_diff_ns=sync_diff_ns,
                        one_way_samples=one_way_samples)
    message = cc.pb.Debug(sequence=sequence, clock=clock,
                          counters=cc.pb.Counters(values=list(values.values())))
    return cc.decode_debug(1, message.SerializeToString())


def control_state(*, role: str = "leader", playing: bool = False, selected_source: int = 0,
                  followers: int = 0, stream_codec: str = "opus", muted: bool = False,
                  sync_state: str = "no_sync", sync_diff_ns: int = 0, one_way_samples: int = 0,
                  counters: dict[str, int] | None = None, debug: bool = True) -> dict:
    """A control client's state of a node (`c.state()`, `hil.watch`), decoded from the State the
    node sends with its node and group sections, and with @p debug its Debug sample
    (`debug_sample`) merged in."""
    node = cc.pb.Node(role=cc.ROLES.index(role), playing=playing, selected_source=selected_source,
                      stream_codec=cc.CODECS.index(stream_codec), muted=muted,
                      sync_state=cc.SYNC_STATES.index(sync_state))
    group = cc.pb.Group(followers=[cc.pb.GroupMember(id=i + 1) for i in range(followers)])
    state = cc.decode_state(1, cc.pb.State(sequence=1, revision=1, node=node,
                                           group=group).SerializeToString())
    if not debug:
        return state
    return cc.merge_debug(state, debug_sample(sync_state=sync_state, sync_diff_ns=sync_diff_ns,
                                              one_way_samples=one_way_samples, counters=counters))


# --- bench_helpers.node_values -----------------------------------------------------------------------------------
def test_the_node_values_come_from_state_and_debug_under_the_names_readers_take():
    """Before the first Debug sample only State's values are there, so a check on a Debug value
    fails on its absence (`Window.delta`), never on a 0; a Debug sample given counts over the one
    the State holds."""
    node = dict(role="follower", playing=True, selected_source=2, followers=3, stream_codec="flac",
                muted=True, sync_state="beatlock_fixed")
    state = control_state(**node, sync_diff_ns=-800, one_way_samples=12,
                          counters={"blocks_late": 4})
    assert bench_helpers.node_values(state) == node | {
        "sync_diff_ns": -800, "one_way_samples": 12,
        "counters": dict.fromkeys(cc.COUNTER_NAMES, 0) | {"blocks_late": 4}}
    assert bench_helpers.node_values(control_state(**node, debug=False)) == node
    later = debug_sample(counters={"blocks_late": 9}, sequence=2)
    assert bench_helpers.node_values(state, later)["counters"]["blocks_late"] == 9


# --- bench_helpers.Node and the reads that merge its values -----------------------------------------------
class _Client:
    """A control client of the one node every `bench_helpers.Node` reaches (`speaker`): its State and latest
    Debug sample count `speaker.sent` blocks sent, the next sample 50 more. The node plays from
    its `speaker.playing_from`-th State on, and sends none without `speaker.answers`."""

    def __init__(self, speaker):
        self.speaker, self.watched, self.closed = speaker, [], False

    def watch(self, addr, port):
        self.watched.append((addr, port))

    def wait_for_state(self, addr, port, timeout):
        return self.state(addr, port) if self.speaker.answers else None

    def state(self, addr, port):
        self.speaker.states += 1
        return control_state(playing=self.speaker.states >= self.speaker.playing_from,
                             counters={"blocks_sent": self.speaker.sent})

    def subscription(self, addr, port):
        return SimpleNamespace(debug_sequence=1, debug=debug_sample(
            counters={"blocks_sent": self.speaker.sent + 50}, sequence=2))

    def close(self):
        self.closed = True


@pytest.fixture
def speaker():
    """The node, with every control client a `bench_helpers.Node` opens to it in `clients`."""
    speaker = SimpleNamespace(sent=100, playing_from=0, answers=True, states=0, clients=[])

    def client():
        speaker.clients.append(_Client(speaker))
        return speaker.clients[-1]
    speaker.client_factory = client
    return speaker


def test_a_node_subscription_reads_the_latest_state_and_when_fresh_the_next_debug(speaker):
    with bench_helpers.Node("192.0.2.1", client_factory=speaker.client_factory) as node:
        (client,) = speaker.clients
        assert client.watched == [("192.0.2.1", cc.DEFAULT_PORT)]
        assert node.values()["counters"]["blocks_sent"] == 100
        assert node.values(fresh=True)["counters"]["blocks_sent"] == 150
        with pytest.raises(RuntimeError, match="no Debug sample"):  # none after sample 2 yet
            bench_helpers.next_debug(client, "192.0.2.1", timeout=0.05, after=2)
        assert not client.closed
    assert client.closed
    speaker.answers = False
    with pytest.raises(RuntimeError, match="no state from 192.0.2.1"):
        bench_helpers.Node("192.0.2.1", timeout=0.01, client_factory=speaker.client_factory)
    assert speaker.clients[-1].closed, "a node that sends no State keeps its slot"


def test_watch_requires_debug_at_the_requested_endpoint():
    address = ("192.0.2.1", 9021)
    state = control_state()
    calls = []

    def wait(host, port, *, timeout, predicate):
        assert (host, port, timeout) == (*address, 0.1)
        assert not predicate(control_state(debug=False))
        assert predicate(state)
        return state

    client = SimpleNamespace(watch=lambda *args: calls.append(args), wait_for_state=wait)
    assert bench_helpers.watch(client, *address, timeout=0.1) is state
    assert calls == [address]
    client.wait_for_state = lambda *_args, **_kwargs: None
    with pytest.raises(RuntimeError, match="no state from 192.0.2.1:9021"):
        bench_helpers.watch(client, *address, timeout=0.1)


def test_missing_endpoint_and_freshness_cutoff():
    address = ("192.0.2.1", 9021)
    state = control_state()
    sample = SimpleNamespace(state=state, last_state=10.0)
    client = SimpleNamespace(subscription=lambda *key: sample if key == address else None)
    assert bench_helpers.fresh_state(client, *address, now=10.0 + cc.STALE_AFTER) is state
    assert bench_helpers.fresh_state(client, *address, now=10.01 + cc.STALE_AFTER) is None
    assert bench_helpers.fresh_state(client, address[0], now=10.0) is None
    with pytest.raises(RuntimeError, match="192.0.2.1:4011 is not watched"):
        bench_helpers.next_debug(client, address[0])


@pytest.mark.parametrize("reply,subscribed,success", [
    ("full", False, True), ("cookie_required", False, False),
    ("accepted", True, False), ("full", True, False),
])
def test_a_refusal_needs_a_full_reply_and_no_admission(reply, subscribed, success):
    endpoint = ("192.0.2.1", 9021)
    state = {"id": "0000000000000001", "follower": {"last_reply": reply, "subscribed": subscribed}}

    def wait(host, port, *, timeout, predicate):
        assert (host, port, timeout) == (*endpoint, 2)
        return state if predicate(state) else None

    control = SimpleNamespace(wait_for_state=wait)
    leader_id = "0000000000000002"
    if success:
        assert bench_helpers.wait_for_join(control, endpoint, leader_id, refused=True, timeout=2) == state["id"]
    else:
        with pytest.raises(RuntimeError, match="report full"):
            bench_helpers.wait_for_join(control, endpoint, leader_id, refused=True, timeout=2)


def test_join_readback_requires_subscription_lock_and_the_right_leader():
    endpoint = ("192.0.2.1", 9021)
    leader_id = "0000000000000002"
    state = {
        "id": "0000000000000001", "role": "follower",
        "follower": {"leader_id": leader_id, "subscribed": True}, "clock": {"state": "locked"},
    }
    control = SimpleNamespace(wait_for_state=lambda *_, predicate, **kw: state if predicate(state) else None)
    assert bench_helpers.wait_for_join(control, endpoint, leader_id) == state["id"]
    with pytest.raises(RuntimeError, match="subscribe and lock"):
        bench_helpers.wait_for_join(control, endpoint, "0000000000000003")
    state["clock"]["state"] = "unlocked"
    assert not bench_helpers.follower_locked(state, leader_id)
    state["clock"]["state"] = "locked"
    state["follower"]["subscribed"] = False
    assert not bench_helpers.follower_locked(state, leader_id)

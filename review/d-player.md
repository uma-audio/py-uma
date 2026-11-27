# D Player and groups

D starts at `2c865db` with discovery fixes from `90e46b2`. Astra approved original
player, projection and fixture code, with private changes to carry first-send time
and watch provenance through the existing bench adapter. No files were transferred
from the upstream repositories. The Conductor source references are pinned at
`21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7`.

- Discovery selects the verified route before projection receives each State. Both
  subscribers attach before browsing starts, including with a borrowed Zeroconf on
  a different event loop. Snapshot projection preserves the protobuf topic and
  optional field presence.
- Commands use the wire Ack and a State received after first send. The State must be
  from the same watch and subscription epoch with a wrap-safe revision at least as
  recent as the Ack. Conductor can send State before its Ack. A no-op can be confirmed
  by a same-revision heartbeat received after dispatch. [Control v1](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/control.md).
- A join waits until the follower and leader simultaneously report the requested
  topology and the joining former leader's observable members have detached. Leave
  checks both sides where the former leader or members can be observed. A bounded
  failure carries the latest snapshots and any known IDs from the prior group.
  [Group protocol](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/protocol.md#dissolving-a-group).
- The group volume request goes to the leader once. The loudest known speaker reaches
  the target with a 1/256 floor. Other known volumes scale proportionately. Readbacks
  include the leader's follower reports and fresh physical observations for reachable
  followers with reported volume. Ratio bounds account for the leader's retained
  float precision when it scales up from low wire levels.
  [Group volume](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/protocol.md#volume).
- Forwarded source playback is confirmed on the leader. A forwarded skip requires
  observable track metadata to change after dispatch because Conductor provides no
  leader Ack to the controller. Metadata-free forwarded skips can remain uncertain.
  [Playback commands](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/protocol.md#playback-commands).

`tests/test_player.py` drives `UmaClient` through its normal runtime, with real
loopback UDP sockets and multicast DNS. `validation/udp_group.py` exposes two peers,
an application handler and real DNS-SD registration for E's combined provider smoke.
The fixture assigns unique IDs and DNS names to each speaker so concurrent
loopback multicast tests can resolve and control their own pair.
The runtime tests cover readback order, lost or inconsistent membership, unchanged
heartbeats and reboot, external topology and track changes, presence, coalescing,
member and group volume, capabilities, priority, codec, settings and flush.

Ruff, mypy and pytest passed on Python 3.12.3 and 3.14.10. The test runs required
the pinned native Conductor fixture and each passed 110 tests and two subtests.
The runtime reconciliation with F at `96db9f3` uses the same transport and verified
discovery registry for player state and diagnostics topic grants.

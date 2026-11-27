# Foundation integration

`UmaClient` owns one event-loop-local `NodeDirectory`. It enters its private
`open_runtime(ClientConfig, NodeDirectory)` context once and delegates typed
operations to the collaborators in `Runtime`. The shared namespace, protocol
contracts, exports and assembly point are coordinated in `client.py`,
`_runtime.py` and `__init__.py`. Runtime assembly should use an
`AsyncExitStack` and close consumers and browsers before the shared transport.
Keep imports of new implementation modules in their assembly step. A supplies
a local no-network context for clean package tests. Default discovery requires
an implementation.

| Row | Owned modules and integration |
| --- | --- |
| B | `bench.py`, `_transport.py`, and Conductor binding/tests. Provide one concrete async transport instance as `Runtime.transport`. Implement `Transport.command(node_id, endpoint, (kind, arguments), *, timeout)` returning `CommandAck`. B verifies current peer identity again before dispatch. The async watch interface should accept a resolved endpoint, optional expected ID and requested topic mask, offer unwatch, and deliver authenticated-by-endpoint-and-sender updates on the event loop. State updates include revision and watch generation. Grant/liveness/diagnostic updates carry their own type and freshness. |
| C | `_discovery.py` and discovery tests. Own the registry of candidate addresses and watch generations, resolving manual hosts and managing browser start, removal and cancellation. Implement `Discovery.connect(endpoint, *, expected_node_id, timeout)`. Attach discovery to the open transport using an event-loop subscription. Reconcile address/candidate changes against their generations before binding a verified IPv4 route. Keep host-owned zeroconf open. |
| D | `_player.py` and typed state integration tests. Attach `Player` to the transport and directory. Project validated UDP state and discovery metadata to snapshots. Implement command/readback barriers using matching State revisions and qualifying observations on both nodes. |
| E | `_device.py`, `_media.py`, device/media tests, bridge binding if assigned. Attach `Media` to the transport and same node directory, including music leader selection and physical acceptor tracking. Bench/admin entry points preserve public import and error behavior in coordination with B. |
| F | `_diagnostics.py` and diagnostics tests, bridge binding if assigned. Attach `Diagnostics` to the same transport and directory. Expose timestamped parts, merged state and diagnostic subscriptions for HIL through a supported bench module. Coordinate with E on one exact reviewed bridge binding before the first consumer requires it. |

Use `NodeDirectory.bind(node_id, Endpoint(...))` only after transport verification.
`resolve(node_id)` gives the current route, while `lookup(node_id)` returns
last-known UI state, which can be offline and can outlive the route. Commands
must pass the resolved address **and** expected node ID to the transport.
`unbind(node_id, old_endpoint)` is conditional and ignores a superseded route.
A verified replacement node at the same IPv4/control port invalidates the
previous node's route. The registry owns the watch generation of late callbacks,
including those for an address that reappears. DNS-SD record removal alone
does not establish UDP offline state.

D calls `publish(snapshot, revision=wire_revision)` for a validated node State
projection. Discovery and reachability updates call `publish(snapshot)` without
a revision. `observe(node_id)` gives a local observation generation and revision
for barriers. `wait_for(node_id, after=generation, predicate=…, timeout=…)`
requires a fresher wire observation, even when the visible snapshot is unchanged.
Capture the pre-dispatch generation and check the expected topology, wrapped
revision and transport session as needed. A generation of zero means the
directory has yet to see a valid wire State for that node. Public
`watch_nodes()` yields coalesced snapshots on the caller's event loop.

`validation/provider_smoke.py` exercises discovery of two known ID targets,
group confirmation on both, physical volume/mute, group volume on the leader,
music submission through a follower ID, follower-only announcement, stop and
ungroup. The second of D/E can reuse `run_provider_smoke` with its deterministic
fixture client. The hardware gate runs it from an installed provider environment
with independently confirmed audio, protected bench access and reachable media.

# py-uma first release

A Music Assistant provider must be able to discover two production Uma speakers, group them, play a URL on both, adjust individual and group volume, announce in one room and ungroup them using only the public async API. Ship the existing Python control tools and client tests here. Package the interactive terminal separately.

## Protocol baseline

- [Contracts at 36e7071](https://github.com/uma-audio/contracts/tree/36e70719d71d3a2ff4977796454f8bf78d9357f6) covers cloud check-in and updates. Boot, factory and release tooling have their own consumers.
- Firmware pins Conductor [control v1](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/control.md) and [group protocol](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/protocol.md) at 21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7. Use that schema, Python client and native fixture. 936f752 had the same tree at inspection.
- [Production control](https://github.com/uma-audio/firmware/blob/3d26eaeaecad7ae9a33a1241ec08d3eff3357b45/ESP/esp32-comms-bridge/docs/device-control.md) and [media playback](https://github.com/uma-audio/firmware/blob/3d26eaeaecad7ae9a33a1241ec08d3eff3357b45/ESP/esp32-comms-bridge/docs/media-playback.md) at 3d26eaeaecad7ae9a33a1241ec08d3eff3357b45 govern bridge.DeviceCommand in Conductor command kind 10 and bridge.DeviceReply in the Ack. The speaker fetches the media URL. Production LAN control works with device HTTP disabled.

## Package boundaries

- Root pyproject.toml explicitly allowlists src/py_uma. Include private generated bindings and source pins. Build a wheel and sdist without sibling checkouts, compilers or network schema downloads. The canonical upstream schemas govern generation.
- tools/uma_console has separate metadata, tests and entry points. Textual provides the TUI and argparse preserves the script interfaces. Exclude it from both core archives. Console, bench and Music Assistant consume the core independently.
- One async context-managed UmaClient per controller. Public API uses typed immutable snapshots and stable node ID lookup. Represent availability, capabilities, role, leader, members, volume/mute, selected source, playback, metadata and optional position. Preserve absent versus zero. Deliver cancellable, coalesced notifications on the caller's event loop.
- Use the reviewed synchronous Conductor engine for multiplexing UDP, retries and bench compatibility. Wrap blocking work off-loop. Bridge callbacks thread-safely. Serialize per-node commands before dispatch. Cancelled queued calls never send. Cancelled in-flight calls keep their slot until completion or expiry. Put low-level bench API in a named submodule. Public provider API has no protobufs or bench dictionaries.
- Async DNS-SD via zeroconf supports a supplied instance and manual IPv4/host endpoints. Use stdlib dataclasses, enums, clocks and UUIDs. Choose compatible protobuf and zeroconf runtime ranges, exact pins for tool/test environments. Verify Python 3.12 for the bench and 3.14 for Music Assistant. See [MA dependencies](https://github.com/music-assistant/server/blob/dev/pyproject.toml), [zeroconf](https://python-zeroconf.readthedocs.io/en/latest/api.html) and [Textual testing](https://textual.textualize.io/guide/testing/).

## Execution and ownership

Seed unborn main with this plan. Each row requires one gpt-6.2-sol implementer and a separate gpt-6.2-astra reviewer, both xhigh, including migration and validation. Use a feature branch/worktree per task. Assign task ID, dependency commits, sources, files and acceptance cases. Start once dependencies merge, concurrently up to runner capacity.

Before any transfer, list source revision and path, destination, consumers, behavior to retain, tests and relevant notices. Read selected source, establish baseline against existing tests and obtain Astra selection/adaptation approval before incorporating files. Keep decisions in review. Sol implements and tests. Astra compares diff to protocol, examines failures and reproduces acceptance. Return findings to same Sol and repeat until Astra explicitly approves exact commit and tests pass. Reconcile with current main and review any additional changes before merging. Use local reviews when no remote is configured. Keep shared exports/metadata under foundation/coordinator ownership. Route final gate fixes through the same cycle.

| Task | Depends on | Ownership and acceptance |
| --- | --- | --- |
| A Foundation and inventory | Plan | Core packaging, facade signatures, shared node lookup, typed models, provider smoke scenario, build/install checks, test config, generator/runtime pins. Record reviewed transfer map and baseline selections for Conductor, firmware and scripts. Clean install imports. |
| B Conductor client | A | Reviewed codec, binding, transport/bench engine, migrated client tests and async lifecycle tests. Two nodes progress independently, one RPC per node, identity validation, cancellation, shutdown. |
| C Discovery | A | DNS-SD and registry. Add/update/remove, rename, duplicates, address changes, missing/incompatible cv, custom ports, manual endpoints and host instance lifetime. |
| D Player and groups | B, C | Connect discovery/subscriptions to snapshots. Member volume/mute, group volume, join/leave/dissolve, source capabilities/actions, priority, flush, codec and settings. Two-node convergence, failed joins and external changes. |
| E Device and media | B | Bridge bindings, command builders/reply parsing, operator commands, typed operations, URLs/announcements. Wire parity, refusals, recovery and stop/replacement ordering. Inject A's node lookup before D. Second of D/E runs combined public scenario including follower-ID music submission. |
| F Diagnostics and artwork | B | Monitor/debug/device/log/artwork read paths. Grants, reordered/missing parts, gaps, bounds and reboot. Expose both timestamped parts and merged state for HIL. |
| G Operator tools and TUI | D, E, F | Separate console project. Discovery/manual connection, live state, membership, volume/mute, URL controls, local announcements, diagnostics. Preserve device CLI, monitor and trace/state interfaces. Headless Textual and executable CLI parity tests. Publicly supported imports only. |
| H Consumer migration | D, E, F | Reusable HIL helpers and tests, firmware hash-pinned test dependency, Conductor client suite run against native fixture from source under test. Old/new parity before removal. Firmware/Conductor may use separate pairs. |
| I Retire upstream copies | G, H | Remove superseded clients, scripts, redundant tests, stale docs, CI and generation refs in dependency order below. Validate fresh checkouts. |
| J Release gate | I | Sol runs complete integrated gate. Independent Astra verifies evidence, mandatory selections and package contents. All required checks must pass. |

### B and C

Browse _conductor._udp.local. SRV is the audio port for joins. TXT ctl requires cv=1. Key by 64-bit node ID. Cross-check packet sender and endpoint before accepting node updates or mutations. Manual control defaults to 4011 and permits an explicit leader audio port. Rebind on address change. DNS removal alone cannot mark a live UDP peer offline.

Check 16-byte little-endian CNDR header, control v1, zero reserved/flags, protobuf presence, schema limits and 1384-byte cap. Caller-persistable installation ID, nonzero session, rotating cookie challenge, granted topic mask. Keepalive every 1 s, at most one immediate challenge per period, stale at 3 s and offline at 8 s of silence, retry full/silent every 5 s. Partial grants and last-known freshness matter.

Retry identical command bytes with same nonzero request ID after 150, 300, 600 ms, then at 1 s intervals to default 3 s deadline starting on dispatch. Match endpoint, sender, pending ID and first valid Ack. Wrap-safe revision/sequence ordering, reset after loss/reboot. Renew session on stale, handshake on not_subscribed. Never blindly replay skip/reset/start across session loss. Surface uncertainty separately from busy, refusal, unsupported and offline. Honor operation-specific deadlines and keepalives. Close wakes waiters, releases sockets, unsubscribes best effort and disposes owned resources.

### D

Join is sent to prospective follower with leader's IPv4 audio endpoint. Reject self-join and a known follower as target. Confirmed repeated join is harmless. Joining a group leader dissolves its old group, visible to caller. Leave member to remove one, leave leader to dissolve. Bound convergence checks on follower leader ID plus subscribed, and leader membership. Preserve undiscovered member IDs. Report partial convergence on disappearance. Ack alone is insufficient.

Normalize volume once at boundary and encode 0..65535. Preserve optional false and zero. Send group volume once to leader to preserve ratios. Confirm physical volume with fresher state and Ack revision. Route source play/pause/next/previous by reported capabilities. Forwarded awaits leader confirmation. Music Assistant owns its queue and track selection.

### E

Music starts on the current leader, announcement on selected physical speaker. Return accepting node, operation ID and kind. Support caller ID, status after reconnect, music pause/resume and stop for both. Refresh topology before retry on definitive not_leader. On ambiguous reply query original acceptor with same operation ID. Never move an uncertain start to another node.

Direct HTTP(S) URLs up to 1200 ASCII bytes, no credentials, fragments or redirects. Preserve signed path/query exactly. IDs match [A-Za-z0-9_-]{1,64}. Optional announcement gain 0..100. Music accepts stereo 48 kHz 16-bit native FLAC or PCM WAV. Announcements accept mono 48 kHz 16-bit PCM WAV. Provider supplies reachable URL and handles transcoding/seeking.

Report accepted, buffering, rendering, paused, stopping, finished, cancelled, failed from media_status. Position uses 48 kHz frames. Preserve device error. Poll accepting node with deadline across leader changes. Wait terminal stop before replacing music. Test identical submissions, changed args under one ID, volatile 8-entry history, eviction/reboot, local source takeover and concurrent music/announcement. Preserve operation ID on timeout, wire Ack status, device error and failure details. Reject successful Ack with missing media result.

### F

Subscribe to four core state topics by default; request other topics on demand. Keep newest valid body per bridge.DeviceState part and merge into fresh protobuf. Missing part retains older fields, empty part clears them. Reset on reboot/schema change. Bound log storage, report sequence gaps, preserve monitor units and artwork URL metadata. Artwork chunk limits: four outstanding, 1024 bytes per chunk, 64 KiB total, 5 s deadline.

## Migration and cutover

Search tracked imports, subprocess calls, docs, generator manifests, requirements includes, hooks and CI in each owner. Follow callers. Record every replacement invocation with executable parity case.

- Conductor tools/cli/conductor_control.py, generated module and test_conductor_control.py move to core/tests. Console monitor retains table, continuous JSONL, topic refusal feedback and exit behavior. Run codec vectors and native conductor_control_fixture.
- Firmware bridge tools/device_control.py and test_device_control_client.py: preserve arguments, JSON, stderr, exit codes, expected-node check, pairing/bonds, name, restart/reset, Wi-Fi clear, log levels, updates and media. Administrative fixtures and 65 s update allowance required.
- Review firmware tools/hil/hil/__init__.py, device.py, followers.py, media.py, logfeed.py, api.py, audio_http.py, audio_trace.py, bridge_state.py and related tests/callers. Move shared wire/control/decode, subscriptions, waits and portable fixtures. Move standalone capture/state commands to console, preserving JSON/JSONL and Debug HTTP capture. Retain physical measurement, host orchestration, volume guards, board ID checks and independent device-side oracles in firmware.
- Canonical .proto/.options, C/C++ generation and native fixture remain upstream. py-uma owns generated Python and freshness checking. Update Conductor tools/proto/generate.py, firmware ESP/esp32-comms-bridge/tools/generate_device.py, manifests and generator tests together with removal.

Establish parity at pins. Publish immutable candidate wheel via projects' artifact mechanism with SHA-256 pin. Fresh installs, including firmware --require-hashes. Provide an immutable test archive for Conductor if needed. Upstream dependency is test-only. Core cannot install either source repo. Switch firmware consumers at old Conductor pin. Switch Conductor checks and remove its copies after passing replacement checks. Then advance firmware submodule and generator integration before retiring old firmware tools. Update tools/hil/requirements.txt, suite_venv, both owners' hooks, CTest and docs. Exercise exact intermediate revision pairs. Rollback dependency/submodule with callers. Keep previous working artifacts. Repin and retest exact final wheel if it changes.

## Required gates

make validate runs repeatable host checks. make validate-release includes host, consumer and hardware checks. Missing fixtures/hardware, empty or skipped required selections and subprocess failures make release incomplete. Record commits, wheel hash, Python/firmware versions, hardware IDs and results.

1. Lint, type check, unit tests. Build wheel/sdist, rebuild sdist, install clean and run provider smoke outside checkout. Inspect both archives, dependencies and entry points. Verify core without console/Textual, bench, Music Assistant, source trees or protoc. Install console separately and run headless interactions against same wheel.
2. Build pinned native fixture and exercise installed core over loopback UDP. Deterministic fixtures for lost Subscribe/State/Ack, duplicate/late/reordered packets, counter wrap, slot full, wrong node, reboot during RPC, address change, close/cancel. Bound completion and verify execution counts. C++ fixture echoes app bytes; exercise actual firmware semantics with bridge fixtures and hardware.
3. Run Conductor CTest with interop, both schema freshness checks, firmware make test-conductor test-bridge test-hil-host test-collect, CLI/JSON parity and fresh-checkout searches for retired paths/import hacks. Compare executed assertions and selections against A baseline.
4. Two identified speakers with compatible production-capable firmware, wheel-installed provider process and speaker-reachable origin. Use bench guards/audio capture. Discover two, group and confirm both sides. Play stereo WAV and native FLAC, verify output on both. Check individual volume/mute and group scaling, pause/resume/stop, and follower-only announcement during continuing music. Interrupt controller link, reconnect and confirm topology and operation state. Remove follower, regroup, dissolve from leader and confirm standalone. Record audio/position and readbacks. Restore bench state on exit.

Release docs cover installation, one working provider example, media limits, operation/error semantics and console commands. Comments explain enduring protocol constraints. Keep review decisions and run history in review or validation results.

# Conductor control transport

Task B starts at foundation `0792a0c` and uses Conductor
`21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7`. The pre-transfer source suite
passed 35 tests with the ASan native fixture, including 12 codec, 15 fake
UDP and 8 native cases. Astra approved the selections and adaptations
before the transfer.

| Source path | Destination | Preserved behavior |
| --- | --- | --- |
| `tools/cli/conductor_control.py` | `src/py_uma/bench.py` | Synchronous callers, plain dict results, callbacks, codecs and command builders, keepalives, request IDs and retry bytes, per-endpoint serialization and artwork bounds. |
| `tools/cli/conductor_control_pb2.py` | `src/py_uma/_generated/conductor_control_pb2.py` | Byte-identical protoc 33.5 output with the original protobuf 6.33.5 banner and SHA-256 `598b851cee2be0f20e663a296c553bb57c128698ef544823336f5a3c7b5db45c`. |
| `tools/cli/test_conductor_control.py` | `tests/test_conductor_control.py` | All 35 cases and their assertions. Imports use the package and native cases fail without a fixture path when `CONDUCTOR_CONTROL_FIXTURE_REQUIRED=1`. |

Conductor's `docs/licenses.md` records no project license or SPDX declaration.
It lists BSD-3-Clause for the protobuf Python dependency. The schema, nanopb
options and notices, native fixture and generation manifest remain with Conductor.
The Python pin and hashes are recorded in `_generated/source-pins.toml`.

The async runtime owns one engine and guards writes by verified sender,
IPv4 control endpoint and current watch generation. Each node ID has its own
command lane. Queued cancellation is checked up to the first UDP send, and
cancelled in-flight calls keep the lane until Ack, invalidation or expiry.
No command is replayed across subscription loss. The synchronous API retains
endpoint-only access for a caller that has neither watched nor supplied an
expected ID. Provider observations require a valid SubscribeReply before
publishing State or diagnostics and preserve the validated wire payload.

`tests/test_transport.py` exercises packet caps and proto presence, partial
grants, sender and endpoint mismatches, first valid Ack, wrapped and reordered
State, liveness and recovery, reboot during RPC, cancellation and expiry,
parallel nodes, rebinding and close. The native async case drops the first Ack
and uses the fixture's execution count to verify that retransmitting the same
request does not execute it twice.

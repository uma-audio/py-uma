# F Diagnostics and artwork

Base B and C at 2c865db3c76cfb60d18ed2fc7e7e40635540a268, with the exact E bridge binding and firmware notice shared at a8186edd8f5a9a90eb14fc8546c2a10bb3bc911d. Astra approved the selections before adaptation. The source revisions and baseline were confirmed before implementation.

| Source at pin | Destination and consumers | Behavior and evidence |
| --- | --- | --- |
| Conductor 21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7 `tools/cli/conductor_control.py`, `tools/cli/conductor_control_pb2.py`, `tools/cli/test_conductor_control.py` | Reuse B's `bench.py`, `_transport.py`, packaged Conductor binding and tests in place. Used by async runtime, bench, console and test consumers. | Retain Debug merge and counter names, Monitor units, device part ordering, Log wire fields, artwork correlation and limits, and eight required native fixture cases. B's migration review records the Conductor notice decision. |
| Firmware 3d26eaeaecad7ae9a33a1241ec08d3eff3357b45 `ESP/esp32-comms-bridge/tools/bridge_device_pb2.py` and `LICENSE` | Reuse E's exact packaged bridge binding and `_generated/FIRMWARE-LICENSE`. Used by device/media, diagnostics, bench and console. | Retain generated presence, pinned schema and exact LicenseRef-Proprietary notice. |
| Firmware 3d26eaeaecad7ae9a33a1241ec08d3eff3357b45 `tools/hil/hil/__init__.py` | Adapt `_fields`, `decode_state` and portable HTTP GET to `py_uma.bench_diagnostics`. Console and HIL can also merge received parts and inspect protobuf presence there. | Preserve defaults and integer precision, firmware/heap flattening, log tags/levels, decimal clock time and GET `/api/system/state`. Pinned `test_state_decode.py` and populated `full.pb` / `full.json` remained external oracles. |
| Firmware 3d26eaeaecad7ae9a33a1241ec08d3eff3357b45 `tools/hil/hil/logfeed.py` | Adapt monotonic/wall arrival timestamps, ordered lines and the unit/tag selector to `py_uma.diagnostics`. Bench recorders and console share the verified async connection. | Return bounded packet history with sequence gaps and cumulative application drops. Board setup, capture slots and physical HIL checks stay in firmware. |

`UmaClient.diagnostics.subscribe(node_id, *topics)` shares the verified node's watch with the four core topics. Overlapping contexts combine masks and release the optional bits on exit. `wait_for_grant()` reports the granted and denied bits for that context. `updates()` supplies one event per accepted sample or changed accepted grant, with per-context bounded storage and an explicit eviction count. The snapshot holds the latest values and up to 256 log packets. Diagnostics reset on route or subscription epoch changes and recover on a newly verified route. An offline watch that can retry retains its requested mask while the snapshot has no route. Synchronous Conductor bench callers keep B's historical State-plus-Debug default.

Validated bridge device protobuf bodies replace parts by index. Each event is timestamped on reception and includes its sequence, index, declared count, schema and raw body. A missing part leaves its previous valid body and an empty body clears its fields when merging into a fresh message. A newer schema starts a new sample. Foreign schemas remain opaque to the Conductor transport. Log gaps count missing wire line numbers independently of application drops and local history evictions. The line counter wraps at 32 bits.

The artwork path uses the checked Conductor watch and B's single-transfer engine. The 5 s maximum covers time queued for the worker and the exchange. Requests are limited to four outstanding 1024-byte chunks and the advertised image to 64 KiB. URL-backed artwork retains revision, URL and content type for the consumer.

The Conductor v1 grant has a session and a granted mask. When a request changes in the same session, the transport associates grants with the most recently sent mask. The wire cannot distinguish a delayed same-session reply that arrives after the replacement request from that request's reply.

## Evidence

- Original firmware host selections at the pinned firmware and Conductor revisions. `test_state_decode.py` and `test_node_values.py` passed 12 tests.
- B baseline `pytest -q tests/test_conductor_control.py tests/test_transport.py` with the required native fixture passed 47 tests and 2 subtests on Python 3.12.3.
- Complete core `pytest -q` with `CONDUCTOR_CONTROL_FIXTURE=/tmp/py-uma-validation/conductor/tests/conductor_control_fixture` passed 102 tests and 2 subtests on each of Python 3.12.3 and 3.14.10. Eight diagnostics tests cover the public async route, grant release, address change, reboot and loss, device ordering and empty parts, monitor units, log gaps/wrap/bounds, artwork window/identity/deadline/cancellation, and waiting reader shutdown.
- Both interpreters compared the new decoder with the original upstream `full.pb` and `full.json` using the original strict comparison and default-value assertions. Ruff and mypy passed on both interpreters.
- The wheel built from the local sdist includes both supported diagnostics modules, the runtime collector and the firmware notice.

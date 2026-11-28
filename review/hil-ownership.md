# HIL helper ownership

The transfer starts at py-uma `ec7127b`, firmware `b199d617` and Conductor
`c7d2569`. The reviewer inspected the APIs, callers, original tests and notices
before the implementation moved any files.

| Source in py-uma at `ec7127b` | Destination | Consumers and retained assertions |
| --- | --- | --- |
| `src/py_uma/bench.py` | py-uma `src/py_uma/conductor.py` | The async transport, operator console and firmware HIL use synchronous UDP sessions, command encoding, retries, subscriptions and callbacks. The 35 client cases include eight exchanges with the native fixture. |
| `src/py_uma/bench_diagnostics.py`, `tests/test_bench_state.py` | py-uma `src/py_uma/device_state.py`, `tests/test_device_state.py` | The transport parses DeviceState. Console and HIL callers read Debug HTTP or decode the state body. Five golden binary/JSON cases and the installed console parity test cover decoding. |
| `src/py_uma/bench_helpers.py`, `tests/test_bench_helpers.py` | firmware `tools/hil/hil/bench_helpers.py`, `tools/hil/tests/test_bench_helpers.py` | The HIL harness checks node values, subscription freshness, refusal and both sides of a join. All nine cases move with their assertions and run under the host marker. |
| `src/py_uma/bench_media.py`, `tests/test_bench_media.py` | firmware `tools/hil/hil/bench_media.py`, `tools/hil/tests/test_bench_media.py` | Bench tests generate deterministic WAV/FLAC, check sample and encoder arguments, and poll device operations. The three original cases run in the firmware host suite. |

The firmware-derived files retain their proprietary notice and refer to the
firmware repository license. The remaining device-state implementation retains
the packaged firmware notice. The provider's async interface and the Conductor
v1 wire schema stay the same.

## Before the move

The original installed core and separate console wheels passed all 207 core
cases and two subtests, and all 45 console cases, on Python 3.12.3. The
original firmware lock passed all 302 selected affected HIL host cases.
Both the old and new test peers ran in Docker with only loopback available.

## Candidate and consumer checks

The core release tag points to `3244540c472b17b3b7814a8f47098aef67b027e6`.
Its wheel SHA-256 is
`50a4f9a9d79eb3770341cc64f078f4615eefc1a818375e26beda3adf796ab2a0`.
The separate console tag points to `177d58d0179449c4b25231e6a8803e59e6d0fc03`.
Both repositories' CI downloads use byte-identical copies of the wheel and
interop archive. See the [gate inputs](j-validation.md#prepare-the-inputs)
for the artifact IDs and hashes.

The installed core, console and bridge-state parity cases passed together
on Python 3.12.3 and 3.14.10, with 241 tests and two subtests on each.
The reviewer independently ran the 195 core cases, 45 console cases and
golden fixture checks on 3.14. An archive check compares both distributions
to the sources and rejects any bench module in the core wheel or sdist.

Firmware `81b4196a9abbe3e72506f5981c49b2020cd37ddd` uses the RC2 core with
the previous Conductor gitlink. Its private CI stages both artifact sets.
Conductor `fdeb81d18f60b864032a72a9199df38fc582cc17` uses the RC2 interop
suite. Firmware `9be402f5c9f2800ee7db30c94c72bfb0d5039870` advances the
gitlink and preloads the RC2 assets alone. Revert the firmware gitlink and
its associated CI fetch changes together to reproduce the intermediate
pair. The preceding candidate artifacts remain available.

The final firmware host suite passed all 1,524 cases. Collection returned
1,791 cases across all tiers. The 12 added IDs correspond to the transferred
cases. Removing them reproduces the previous host and all-tier selections.
The full host and all-tier ID digests are
`7d07a4096d7ae4df48a01f9862875819c602b119aae8896bcd77ec83770def40`
and `141ef339a75d2acaffe753f0fc4ccd18b8a64eca362a420777c705db1f71c609`.

The guarded two-speaker qualification is delegated to the physical bench.

The integrated consumer gate passed at py-uma `880bcc3` with the final
firmware and Conductor revisions above. It rebuilt and checked both schemas,
passed all 600 Conductor CTests and 23 bridge ingress tests, ran the 12
installed device assertions, and verified the complete HIL selections.
The intermediate firmware/Conductor pair also passed all four firmware
Make targets with the two artifact sets preloaded.

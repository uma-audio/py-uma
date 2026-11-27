# C Discovery

Foundation dependency `0792a0c`. The independent selection review approved an
original implementation and tests. No upstream files were transferred.

- Conductor `21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7` defines the service type,
  instance name, node ID and SRV audio port, plus the independent control
  version and `ctl` port. Firmware's ESP-IDF publisher updates TXT as
  announcements change. [Discovery protocol](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/protocol.md#discovery),
  [control compatibility](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/control.md#discovery-and-compatibility),
  [service record builder](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/src/service_record.cpp),
  [ESP-IDF publisher](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/port/posix/esp_idf_integration.cpp).
- Zeroconf `0.151.5` supplies browsing and service resolution. Operations on a
  host's background Zeroconf instance run on its event loop. Registry and
  transport callbacks run on the Uma client's event loop.
  [python-zeroconf API](https://python-zeroconf.readthedocs.io/en/latest/api.html).

`open_discovery(config, nodes, transport)` attaches to B's watch/unwatch and
ordered subscription interface. D enters it after the shared transport and
before its state projection subscriber. `accepts(update)` gates projection by
the selected IPv4 route, watch generation and subscription epoch. Manual
`connect` waits for an accepted grant and the first State when any core topic
was granted. A compatible live UDP route survives a DNS goodbye. A newly
advertised incompatible control record withdraws its discovery-only route.

The independent review reproduced a service returning with incompatible
control TXT after its goodbye. The registry now withdraws that provider's
retained route unless a compatible alias or manual source still supports it.
Regression tests cover both an in-place update and a re-announcement.

Validation combines Ruff, mypy, the structural transport compatibility check,
and `pytest -q` on Python 3.12 and 3.14. The suite includes three UDP loopback
cases for supplied same-loop Zeroconf, AsyncZeroconf and threaded Zeroconf.
Deterministic cases cover sender validation, IPv4 and version selection, manual
name resolution, duplicate and renamed services, address rebinding, withdrawal,
and stale DNS and UDP callbacks. Hardware validation remains at the release gate.

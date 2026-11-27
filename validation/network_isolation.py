"""Keep simulated DNS-SD advertisements inside an isolated loopback namespace."""

import socket


def require_isolated_network() -> None:
    try:
        interfaces = {name for _, name in socket.if_nameindex()}
    except OSError:
        interfaces = set()
    if interfaces != {"lo"}:
        raise RuntimeError(
            "Simulated speaker DNS-SD requires a loopback-only network namespace. "
            "Run make validate with the isolated Docker test image."
        )

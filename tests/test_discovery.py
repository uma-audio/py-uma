import asyncio
import socket
from dataclasses import dataclass
from uuid import uuid4

import pytest
import pytest_asyncio
from zeroconf import IPVersion, ServiceInfo, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

from py_uma import Availability, Endpoint, NodeUnavailable
from py_uma import _discovery as discovery
from py_uma._nodes import NodeDirectory
from py_uma._runtime import ClientConfig
from validation.network_isolation import require_isolated_network

_SERVICE_TYPE = "_conductor._udp.local."
_CTL = {b"id": b"00000000000000a1", b"cv": b"1", b"ctl": b"4055", b"v": b"4"}
_NODE = 0xA1
_IP = "192.0.2.2"


@dataclass(frozen=True)
class Update:
    kind: str
    endpoint: Endpoint
    generation: int
    node_id: int | None
    epoch: int = 1
    status: str | None = None
    topics: int | None = None
    availability: Availability | None = None
    name: str | None = None


class Transport:
    def __init__(self):
        self.watches = {}
        self.installed = []
        self.removed = []
        self.callbacks = []

    def subscribe(self, callback):
        self.callbacks.append(callback)
        return lambda: self.callbacks.remove(callback)

    def watch(self, endpoint, *, expected_node_id, topics):
        generation = len(self.installed) + 1
        assert (endpoint.host, endpoint.control_port) not in self.watches
        self.watches[(endpoint.host, endpoint.control_port)] = (
            endpoint,
            generation,
            expected_node_id,
        )
        self.installed.append((endpoint, generation, expected_node_id, topics))
        return generation

    def unwatch(self, endpoint, *, generation):
        assert self.watches.pop((endpoint.host, endpoint.control_port))[:2] == (
            endpoint,
            generation,
        )
        self.removed.append(generation)

    def send(self, update):
        for callback in tuple(self.callbacks):
            callback(update)

    def grant(self, endpoint, node_id=_NODE, *, epoch=1, status="accepted", topics=15):
        _, generation, _ = self.watches[(endpoint.host, endpoint.control_port)]
        self.send(Update("grant", endpoint, generation, node_id, epoch, status, topics))
        return generation

    def ready(self, endpoint, node_id=_NODE, *, epoch=1):
        generation = self.grant(endpoint, node_id, epoch=epoch)
        self.state(endpoint, node_id, epoch=epoch)
        return generation

    def state(self, endpoint, node_id=_NODE, *, epoch=1, name=None):
        _, generation, _ = self.watches[(endpoint.host, endpoint.control_port)]
        self.send(Update("state", endpoint, generation, node_id, epoch, name=name))

    def liveness(self, endpoint, availability, node_id=_NODE, *, epoch=1):
        _, generation, _ = self.watches[(endpoint.host, endpoint.control_port)]
        self.send(
            Update("liveness", endpoint, generation, node_id, epoch, availability=availability)
        )


class Mdns:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.records = {}
        self.browsers = []

    async def async_wait_for_start(self):
        pass

    async def async_get_service_info(self, type_, name):
        result = self.records[name]
        return await result() if callable(result) else result

    def signal(self, label, change=ServiceStateChange.Added):
        for browser in self.browsers:
            browser.changed(
                zeroconf=self,
                service_type=_SERVICE_TYPE,
                name=label + "." + _SERVICE_TYPE,
                state_change=change,
            )

    def record(self, label, info, change=ServiceStateChange.Added):
        self.records[label + "." + _SERVICE_TYPE] = info
        self.signal(label, change)


class Browser:
    def __init__(self, zeroconf, service_type, *, handlers):
        assert service_type == _SERVICE_TYPE
        self.source = zeroconf
        (self.changed,) = handlers
        zeroconf.browsers.append(self)

    async def async_cancel(self):
        self.source.browsers.remove(self)


def _info(label, *, addresses=(_IP,), port=4070, txt=None):
    return ServiceInfo(
        _SERVICE_TYPE,
        label + "." + _SERVICE_TYPE,
        port=port,
        properties=_CTL if txt is None else txt,
        parsed_addresses=list(addresses),
        server="speaker.local.",
    )


def _config(*, browse=False, zeroconf=None, endpoints=()):
    return ClientConfig(1, browse, endpoints, zeroconf)


async def _until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


@pytest_asyncio.fixture
async def mdns(monkeypatch):
    monkeypatch.setattr(discovery, "AsyncServiceBrowser", Browser)
    return Mdns()


@pytest.mark.asyncio
async def test_cached_dns_sd_uses_ipv4_srv_port_and_verified_sender(mdns):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, 4055, 4070)
    async with discovery.open_discovery(_config(browse=True, zeroconf=mdns), nodes, transport):
        loop = asyncio.get_running_loop()
        previous_factory = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            mdns.record("Sound Room", _info("Sound Room", addresses=(_IP, "2001:db8::2")))
            await _until(lambda: bool(transport.watches))
        finally:
            loop.set_task_factory(previous_factory)
        assert transport.installed == [(endpoint, 1, _NODE, 0x20F)]
        transport.grant(endpoint, node_id=0xB2)
        transport.grant(endpoint, status="cookie_required")
        transport.liveness(endpoint, Availability.ONLINE)
        assert nodes.snapshots() == ()
        transport.ready(endpoint)
        assert nodes.resolve(_NODE) == endpoint
        assert nodes.lookup(_NODE).name == "Sound Room"
        assert nodes.lookup(_NODE).availability is Availability.ONLINE
    assert mdns.browsers == []
    assert transport.watches == {}
    assert transport.callbacks == []


@pytest.mark.parametrize(
    "patch",
    [
        {b"v": None},
        {b"v": b""},
        {b"v": b"2"},
        {b"v": b"3"},
        {b"V": b"3"},
        {b"v": b"04"},
        {b"v": b"9"},
        {b"cv": None},
        {b"cv": b"0"},
        {b"cv": b"2"},
        {b"CV": b"2"},
        {b"cv": b"01"},
        {b"cv": b"1\x00"},
        {b"ctl": None},
        {b"ctl": b"0"},
        {b"ctl": b"65536"},
        {b"ctl": b" 4055"},
        {b"id": None},
        {b"id": b"a1"},
        {b"id": b"0000000000000000"},
        {b"id": b"00000000000000ZZ"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_control_advertisement_is_not_watched(mdns, patch):
    transport, nodes = Transport(), NodeDirectory()
    async with discovery.open_discovery(
        _config(browse=True, zeroconf=mdns), nodes, transport
    ) as registry:
        txt = {key: value for key, value in {**_CTL, **patch}.items() if value is not None}
        mdns.record("Bad", _info("Bad", txt=txt))
        await _until(
            lambda: ("bad." + _SERVICE_TYPE) in registry._services and not registry._lookups
        )
        assert transport.installed == []
        assert nodes.snapshots() == ()


@pytest.mark.parametrize(
    ("port", "text", "expected_audio"),
    [
        (0, _CTL, None),
        (4070, {key.upper(): value for key, value in _CTL.items()}, 4070),
    ],
)
@pytest.mark.asyncio
async def test_current_advertisement_audio_port_and_uppercase_keys(
    mdns, port, text, expected_audio
):
    transport, nodes = Transport(), NodeDirectory()
    async with discovery.open_discovery(_config(browse=True, zeroconf=mdns), nodes, transport):
        mdns.record("Audio", _info("Audio", port=port, txt=text))
        await _until(lambda: bool(transport.watches))
        assert transport.installed == [(Endpoint(_IP, 4055, expected_audio), 1, _NODE, 0x20F)]


@pytest.mark.asyncio
async def test_dns_rename_deduplicates_and_goodbye_keeps_verified_udp(mdns):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, 4055, 4070)
    async with discovery.open_discovery(_config(browse=True, zeroconf=mdns), nodes, transport):
        mdns.record("Original", _info("Original"))
        await _until(lambda: bool(transport.watches))
        generation = transport.ready(endpoint)
        mdns.record("Renamed", _info("Renamed"))
        await _until(lambda: nodes.lookup(_NODE).name == "Renamed")
        mdns.signal("Original", ServiceStateChange.Removed)
        mdns.signal("Renamed", ServiceStateChange.Removed)
        await asyncio.sleep(0)
        assert len(transport.installed) == 1
        assert nodes.lookup(_NODE).availability is Availability.ONLINE
        assert nodes.resolve(_NODE) == endpoint
        transport.liveness(endpoint, Availability.STALE, epoch=2)
        assert nodes.lookup(_NODE).availability is Availability.STALE
        transport.liveness(endpoint, Availability.OFFLINE, epoch=2)
        assert nodes.lookup(_NODE).availability is Availability.OFFLINE
        assert transport.removed == [generation]
        with pytest.raises(NodeUnavailable):
            nodes.resolve(_NODE)


@pytest.mark.asyncio
async def test_dns_rebind_waits_for_verification_and_rejects_old_watch(mdns):
    transport, nodes = Transport(), NodeDirectory()
    old = Endpoint(_IP, 4055, 4070)
    new = Endpoint("192.0.2.3", 4155, 4170)
    async with discovery.open_discovery(
        _config(browse=True, zeroconf=mdns), nodes, transport
    ) as registry:
        mdns.record("Speaker", _info("Speaker"))
        await _until(lambda: bool(transport.watches))
        old_generation = transport.ready(old)

        mdns.record(
            "Speaker",
            _info(
                "Speaker", addresses=(new.host,), port=new.audio_port, txt={**_CTL, b"ctl": b"4155"}
            ),
            ServiceStateChange.Updated,
        )
        await _until(lambda: len(transport.watches) == 2)
        assert nodes.resolve(_NODE) == old
        new_generation = transport.ready(new)
        assert nodes.resolve(_NODE) == new
        assert transport.removed == [old_generation]
        wrong = Update("state", old, old_generation, _NODE, name="Stale")
        transport.send(wrong)
        assert not registry.accepts(wrong)
        assert registry.accepts(Update("state", new, new_generation, _NODE))
        assert nodes.lookup(_NODE).name == "Speaker"


@pytest.mark.asyncio
async def test_dns_multiple_ipv4_and_duplicate_instances_fail_over(mdns):
    transport, nodes = Transport(), NodeDirectory()
    first = Endpoint(_IP, 4055, 4070)
    second = Endpoint("192.0.2.3", 4055, 4070)
    async with discovery.open_discovery(
        _config(browse=True, zeroconf=mdns), nodes, transport
    ) as registry:
        mdns.record("Multi", _info("Multi", addresses=(first.host, second.host)))
        mdns.record("Duplicate", _info("Duplicate", addresses=(second.host,)))
        await _until(lambda: len(transport.watches) == 2 and not registry._lookups)
        transport.ready(first)
        second_generation = transport.ready(second)
        assert nodes.resolve(_NODE) == first
        assert len(nodes.snapshots()) == 1
        assert not registry.accepts(Update("state", second, second_generation, _NODE))
        transport.liveness(first, Availability.STALE, epoch=2)
        assert nodes.resolve(_NODE) == second
        assert nodes.lookup(_NODE).availability is Availability.ONLINE
        assert registry.accepts(Update("state", second, second_generation, _NODE))


@pytest.mark.parametrize("goodbye", [False, True])
@pytest.mark.parametrize("version", [b"v", b"cv"])
@pytest.mark.asyncio
async def test_dns_wrong_version_withdraws_discovery_control_route(mdns, goodbye, version):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, 4055, 4070)
    async with discovery.open_discovery(_config(browse=True, zeroconf=mdns), nodes, transport):
        mdns.record("Speaker", _info("Speaker"))
        await _until(lambda: bool(transport.watches))
        generation = transport.ready(endpoint)
        if goodbye:
            mdns.signal("Speaker", ServiceStateChange.Removed)
            await asyncio.sleep(0)
            assert nodes.resolve(_NODE) == endpoint
        mdns.record(
            "Speaker",
            _info("Speaker", txt={**_CTL, version: b"2"}),
            ServiceStateChange.Added if goodbye else ServiceStateChange.Updated,
        )
        await _until(lambda: not transport.watches)
        with pytest.raises(NodeUnavailable):
            nodes.resolve(_NODE)
        assert nodes.lookup(_NODE).availability is Availability.STALE
        transport.send(Update("grant", endpoint, generation, _NODE, status="accepted", topics=15))
        assert nodes.lookup(_NODE).availability is Availability.STALE


@pytest.mark.parametrize("other_source", ["manual", "dns"])
@pytest.mark.parametrize("patch", [{b"v": b"3"}, {b"cv": b"2"}])
@pytest.mark.asyncio
async def test_dns_wrong_version_blocks_alias_until_corrected(mdns, other_source, patch):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, 4055, 4070)
    async with discovery.open_discovery(
        _config(browse=True, zeroconf=mdns), nodes, transport
    ) as registry:
        mdns.record("Speaker", _info("Speaker"))
        await _until(lambda: bool(transport.watches))
        generation = transport.grant(endpoint, topics=0)
        if other_source == "manual":
            await registry.connect(endpoint, expected_node_id=_NODE, timeout=1)
        else:
            mdns.record("Alias", _info("Alias"))
            await _until(lambda: nodes.lookup(_NODE).name == "Alias")
        mdns.record("Speaker", _info("Speaker", txt={**_CTL, **patch}), ServiceStateChange.Updated)
        await _until(lambda: not transport.watches)
        assert transport.removed == [generation]
        with pytest.raises(NodeUnavailable):
            nodes.resolve(_NODE)
        assert nodes.lookup(_NODE).availability is Availability.STALE
        with pytest.raises(TimeoutError):
            await registry.connect(endpoint, expected_node_id=None, timeout=0.05)
        assert not transport.watches
        mdns.record("Speaker", _info("Speaker"), ServiceStateChange.Updated)
        await _until(lambda: bool(transport.watches))
        assert transport.ready(endpoint) != generation
        assert nodes.resolve(_NODE) == endpoint
        assert nodes.lookup(_NODE).availability is Availability.ONLINE


@pytest.mark.asyncio
async def test_conflicting_version_from_other_identity_cannot_withdraw_valid_service(mdns):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, 4055, 4070)
    async with discovery.open_discovery(
        _config(browse=True, zeroconf=mdns), nodes, transport
    ) as registry:
        mdns.record("Speaker", _info("Speaker"))
        await _until(lambda: bool(transport.watches))
        transport.ready(endpoint)
        wrong = {**_CTL, b"id": b"00000000000000b2", b"v": b"3"}
        mdns.record("Other", _info("Other", txt=wrong))
        await _until(
            lambda: "other." + _SERVICE_TYPE in registry._services and not registry._lookups
        )
        assert nodes.resolve(_NODE) == endpoint
        assert transport.removed == []


@pytest.mark.asyncio
async def test_dns_pending_generation_and_removed_resolver_cannot_bind(mdns):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, 4055, 4070)
    resolving = asyncio.Event()
    cancelled = asyncio.Event()
    finish = asyncio.Event()

    async def late_result():
        resolving.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await finish.wait()
        return _info("Speaker", addresses=("192.0.2.9",))

    async with discovery.open_discovery(_config(browse=True, zeroconf=mdns), nodes, transport):
        mdns.record("Speaker", _info("Speaker"))
        await _until(lambda: bool(transport.watches))
        mdns.record("Speaker", late_result, ServiceStateChange.Updated)
        await resolving.wait()
        assert transport.removed == [1]
        transport.send(Update("grant", endpoint, 1, _NODE, status="accepted", topics=15))
        assert nodes.snapshots() == ()
        mdns.signal("Speaker", ServiceStateChange.Removed)
        await cancelled.wait()
        mdns.record("Speaker", _info("Speaker"))
        await _until(lambda: bool(transport.watches))
        finish.set()
        await asyncio.sleep(0)
        assert transport.installed == [(endpoint, 1, _NODE, 0x20F), (endpoint, 2, _NODE, 0x20F)]
        transport.send(Update("grant", endpoint, 1, _NODE, status="accepted", topics=15))
        assert nodes.snapshots() == ()
        transport.ready(endpoint)
        assert nodes.resolve(_NODE) == endpoint


@pytest.mark.asyncio
async def test_manual_hostname_resolves_ipv4_and_waits_for_state(monkeypatch):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint("living-room.local", audio_port=4120)
    resolved = Endpoint(_IP, audio_port=4120)
    fallback = "192.0.2.7"

    async def getaddrinfo(host, port, *, family, type):
        assert (host, port, family, type) == (
            "living-room.local",
            4011,
            socket.AF_INET,
            socket.SOCK_DGRAM,
        )
        return [
            (family, type, socket.IPPROTO_UDP, "", (address, port))
            for address in (fallback, _IP, _IP)
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    async with discovery.open_discovery(_config(), nodes, transport) as registry:
        connect = asyncio.create_task(registry.connect(endpoint, expected_node_id=_NODE, timeout=1))
        await _until(lambda: len(transport.watches) == 2)
        assert all(expected == _NODE for _, _, expected, _ in transport.installed)
        transport.grant(resolved, node_id=0xB2)
        transport.grant(resolved)
        await asyncio.sleep(0)
        assert not connect.done()
        assert nodes.lookup(0xB2) is None
        transport.state(resolved, name="Manual")
        snapshot = await connect
        assert snapshot.name == "Manual"
        assert snapshot.endpoint == resolved
        assert snapshot.availability is Availability.ONLINE
        with pytest.raises(NodeUnavailable):
            await registry.connect(resolved, expected_node_id=0xB2, timeout=1)
        assert nodes.resolve(_NODE) == resolved
        assert transport.removed == []


@pytest.mark.asyncio
async def test_manual_ipv4_startup_needs_no_zeroconf_or_host_lookup(monkeypatch):
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP, control_port=4999)

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected DNS")

    monkeypatch.setattr(discovery, "AsyncZeroconf", unexpected)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", unexpected)
    async with discovery.open_discovery(
        _config(endpoints=(endpoint,)), nodes, transport
    ) as registry:
        await _until(lambda: bool(transport.watches))
        generation = transport.grant(endpoint, topics=0)
        assert nodes.resolve(_NODE) == endpoint
        assert await registry.connect(endpoint, expected_node_id=_NODE, timeout=1) == nodes.lookup(
            _NODE
        )
        assert len(transport.installed) == 1
    assert transport.removed == [generation]


@pytest.mark.asyncio
async def test_manual_connect_timeout_retires_provisional_route():
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP)
    async with discovery.open_discovery(_config(), nodes, transport) as registry:
        connect = asyncio.create_task(
            registry.connect(endpoint, expected_node_id=_NODE, timeout=0.05)
        )
        await _until(lambda: bool(transport.watches))
        transport.grant(endpoint)
        with pytest.raises(TimeoutError):
            await connect
        assert transport.watches == {}
        assert nodes.lookup(_NODE) is None


@pytest.mark.asyncio
async def test_manual_close_cancels_host_lookup_and_wakes_connect(monkeypatch):
    transport, nodes = Transport(), NodeDirectory()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def getaddrinfo(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    async with discovery.open_discovery(_config(), nodes, transport) as registry:
        pending = asyncio.create_task(
            registry.connect(Endpoint("pending.local"), expected_node_id=None, timeout=1)
        )
        await started.wait()
    assert cancelled.is_set()
    with pytest.raises(RuntimeError, match="closed"):
        await pending
    assert transport.installed == []


@pytest.mark.asyncio
async def test_manual_reacceptance_requires_fresh_state_and_can_replace_sender():
    transport, nodes = Transport(), NodeDirectory()
    endpoint = Endpoint(_IP)
    async with discovery.open_discovery(
        _config(endpoints=(endpoint,)), nodes, transport
    ) as registry:
        await _until(lambda: bool(transport.watches))
        generation = transport.ready(endpoint)
        assert nodes.lookup(_NODE).availability is Availability.ONLINE
        transport.grant(endpoint, epoch=2, status="cookie_required")
        transport.liveness(endpoint, Availability.ONLINE, epoch=2)
        assert nodes.lookup(_NODE).availability is Availability.STALE
        pending = asyncio.create_task(registry.connect(endpoint, expected_node_id=None, timeout=1))
        transport.grant(endpoint, epoch=2)
        assert nodes.lookup(_NODE).availability is Availability.STALE
        with pytest.raises(NodeUnavailable):
            nodes.resolve(_NODE)
        assert registry.current_watch(_NODE) is None
        transport.send(Update("state", endpoint, generation, _NODE, epoch=1))
        await asyncio.sleep(0)
        assert not pending.done()
        transport.state(endpoint, epoch=2)
        assert (await pending).node_id == _NODE

        transport.liveness(endpoint, Availability.OFFLINE, epoch=3)
        assert nodes.lookup(_NODE).availability is Availability.OFFLINE
        transport.send(
            Update("grant", endpoint, generation, _NODE, epoch=2, status="accepted", topics=15)
        )
        with pytest.raises(NodeUnavailable):
            nodes.resolve(_NODE)
        assert transport.ready(endpoint, node_id=0xB2, epoch=3) == generation
        assert nodes.resolve(0xB2) == endpoint
        assert nodes.lookup(_NODE).availability is Availability.OFFLINE


@pytest.mark.asyncio
async def test_owned_zeroconf_is_closed_on_success_and_startup_failure(monkeypatch):
    transport, nodes = Transport(), NodeDirectory()
    opened = []

    class Owned:
        def __init__(self, *, ip_version):
            assert ip_version is IPVersion.V4Only
            self.zeroconf = Mdns()
            self.closed = False
            opened.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            assert not self.zeroconf.browsers
            self.closed = True

    monkeypatch.setattr(discovery, "AsyncZeroconf", Owned)
    monkeypatch.setattr(discovery, "AsyncServiceBrowser", Browser)
    async with discovery.open_discovery(_config(browse=True), nodes, transport):
        assert len(opened[0].zeroconf.browsers) == 1
    assert opened[0].closed

    def fail(*args, **kwargs):
        raise OSError("browser initialization failed")

    monkeypatch.setattr(discovery, "AsyncServiceBrowser", fail)
    with pytest.raises(OSError, match="browser initialization failed"):
        async with discovery.open_discovery(_config(browse=True), nodes, transport):
            pytest.fail("startup must propagate failure")
    assert opened[1].closed
    assert transport.callbacks == []


@pytest.mark.parametrize("host_kind", ["plain", "async", "foreign"])
@pytest.mark.asyncio
async def test_application_owned_zeroconf_keeps_other_browser(host_kind):
    require_isolated_network()
    # Start a threaded host only in the foreign case, with its own asyncio loop.
    if host_kind == "foreign":
        host = await asyncio.to_thread(
            Zeroconf, interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only
        )
    else:
        host = AsyncZeroconf(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only)
    zeroconf = host.zeroconf if isinstance(host, AsyncZeroconf) else host
    supplied = host if host_kind != "plain" else zeroconf
    peer = AsyncZeroconf(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only)
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    other_type = "_py-uma-proof._udp.local."
    tag = uuid4().hex[:12]
    label = f"Alive-{tag}." + other_type

    def seen(**update):
        if update["name"] == label and update["state_change"] is ServiceStateChange.Added:
            loop.call_soon_threadsafe(ready.set)

    async def on_host(operation):
        if zeroconf.loop is loop:
            return await operation()
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(operation(), zeroconf.loop)
        )

    async def start_other():
        await zeroconf.async_wait_for_start()
        return AsyncServiceBrowser(zeroconf, other_type, handlers=[seen])

    other = await on_host(start_other)
    try:
        transport, nodes = Transport(), NodeDirectory()
        async with discovery.open_discovery(
            _config(browse=True, zeroconf=supplied), nodes, transport
        ) as registry:
            announced = _info(f"Loopback-{tag}", addresses=("127.0.0.1",))
            await (await peer.async_register_service(announced))
            endpoint = Endpoint("127.0.0.1", 4055, 4070)
            socket_key = endpoint.host, endpoint.control_port
            await _until(lambda: socket_key in transport.watches)
            watched, _, expected = transport.watches[socket_key]
            assert (watched, expected) == (endpoint, _NODE)
            transport.ready(endpoint)
            await (await peer.async_unregister_service(announced))
            await _until(lambda: announced.name.lower() not in registry._services)
            assert nodes.resolve(_NODE) == endpoint
        assert not zeroconf.done
        assert transport.watches == {}
        info = ServiceInfo(
            other_type, label, port=4232, parsed_addresses=["127.0.0.1"], server="alive.local."
        )
        await (await peer.async_register_service(info))
        await asyncio.wait_for(ready.wait(), timeout=2)
    finally:
        await on_host(other.async_cancel)
        await peer.async_close()
        if isinstance(host, AsyncZeroconf):
            await host.async_close()
        else:
            await asyncio.to_thread(host.close)

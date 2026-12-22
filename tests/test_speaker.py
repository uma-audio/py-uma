"""Native speaker protocol on a verified Conductor loopback connection."""

import asyncio
from contextlib import aclosing

import pytest
from test_diagnostics import connected, grant, push_part
from test_transport import CLIENT_ID, Peer

from py_uma import (
    AckStatus,
    CommandRejected,
    CommandUncertain,
    FeatureKind,
    MediaFormat,
    NodeUnavailable,
    PlayerAction,
    PlayerState,
    Quantity,
    SpeakerPlayback,
    SpeakerResult,
    conductor,
    device_control,
    device_state,
)
from py_uma._generated import bridge_device_pb2 as pb
from py_uma._generated import conductor_control_pb2 as control
from py_uma.diagnostics import DiagnosticTopic

REVISION = (1 << 64) - 7
URL = "https://media.example/tone.wav?token=redacted%2Bquery"
ACCEPTED = pb.DeviceReply(speaker_result=pb.SPEAKER_ACCEPTED)
STALE = pb.DeviceReply(speaker_result=pb.SPEAKER_STALE_CATALOG, error=259)
TEMPERATURE = pb.Feature(
    id=2,
    key="amp_temperature",
    kind="NUMBER",
    unit="°C",
    decimals=1,
    measurement=True,
    diagnostic=True,
    quantity="TEMPERATURE",
)
FIRMWARE = pb.Feature(id=5, key="main_firmware_revision", kind="TEXT")
HEATER = pb.Feature(id=9, key="panel_heater", kind="SELECT", choices=["off", "low"])
FUTURE = pb.Feature(id=12, key="future", kind=99)


def info(revision=REVISION):
    return pb.DeviceReply(
        speaker_info=pb.SpeakerInfo(
            manufacturer="Uma",
            model="Test",
            player_actions=[pb.PlayerCommand.PLAY, 99],
            formats=[
                pb.MediaFormat(
                    format="wav",
                    sample_rate_hz=48000,
                    channels=1,
                    bits_per_sample=16,
                    announcement=True,
                )
            ],
            catalog_revision=revision,
        )
    )


def page(*features, cursor=0, revision=REVISION):
    return pb.DeviceReply(
        feature_page=pb.FeaturePage(
            catalog_revision=revision,
            next_cursor=cursor,
            features=features,
        )
    )


def sample(revision=REVISION, **fields):
    return pb.DeviceState(
        speaker=pb.SpeakerSnapshot(
            catalog_revision=revision,
            player={"playback": "ANNOUNCING"},
            **fields,
        )
    ).SerializeToString()


async def answer(peer, action, result, *, status=control.ACK_STATUS_OK):
    command, packet, endpoint = await peer.command()
    assert command.WhichOneof("kind") == "application"
    request = pb.DeviceCommand.FromString(command.application)
    assert request.WhichOneof("action") == action
    if result is not None:
        peer.send(
            endpoint,
            conductor.ACK,
            control.Ack(
                request_id=command.request_id,
                status=status,
                application=result if isinstance(result, bytes) else result.SerializeToString(),
            ),
        )
    return getattr(request, action), packet


async def serve_catalog(peer):
    await answer(peer, "speaker_info", info())
    request, _ = await answer(peer, "feature_page", page(TEMPERATURE, FIRMWARE, cursor=2))
    assert request.catalog_revision == REVISION and request.cursor == 0
    request, _ = await answer(peer, "feature_page", page(HEATER, FUTURE))
    assert request.catalog_revision == REVISION and request.cursor == 2


@pytest.mark.asyncio
async def test_device_samples_follow_their_catalog_and_clear_missing_readings():
    with Peer() as peer:
        async with connected(peer) as (client, address, session):
            async with aclosing(client.watch_speaker(peer.node_id)) as updates:
                pending = asyncio.create_task(anext(updates))
                assert (await grant(peer, DiagnosticTopic.DEVICE)).session == session
                await serve_catalog(peer)
                push_part(peer, address, 1, 0, count=6)
                body = sample(
                    numbers=[{"id": 2}],
                    texts=[{"id": 5, "value": "v1"}],
                    selections=[{"id": 9}, {"id": 12}],
                    microphone_privacy=False,
                )
                push_part(peer, address, 1, 4, body, count=6)
                first = await pending
                assert first.node_id == peer.node_id
                assert first.microphone_privacy is False
                assert first.player == PlayerState(SpeakerPlayback.ANNOUNCING, 0, False)
                catalog = first.catalog
                assert catalog.info.player_actions == (PlayerAction.PLAY,)
                assert catalog.info.formats == (MediaFormat("wav", 48000, 1, 16, True),)
                assert catalog.catalog_revision == REVISION
                temp = catalog.features["amp_temperature"]
                assert temp.kind == FeatureKind.NUMBER and temp.unit == "°C"
                assert temp.quantity is Quantity.TEMPERATURE
                assert temp.measurement and temp.diagnostic and temp.decimals == 1
                assert catalog.features["panel_heater"].choices == ("off", "low")
                assert first.values == {
                    "amp_temperature": 0.0,
                    "main_firmware_revision": "v1",
                    "panel_heater": "off",
                }
                with pytest.raises(TypeError):
                    first.values["panel_heater"] = "low"

                write = asyncio.create_task(
                    client.set_feature(
                        peer.node_id,
                        "panel_heater",
                        "low",
                        catalog=catalog,
                    )
                )
                command, _ = await answer(peer, "set_feature", ACCEPTED)
                assert command == pb.FeatureWrite(catalog_revision=REVISION, id=9, choice=1)
                assert await write is SpeakerResult.ACCEPTED
                assert first.values["panel_heater"] == "off"

                # An unavailable reading replaces the previous value, including after a lost part.
                push_part(peer, address, 3, 4, sample(), count=6)
                second = await anext(updates)
                assert second.microphone_privacy is None
                assert second.catalog is catalog and second.values == dict.fromkeys(first.values)
                push_part(peer, address, 2, 4, body, count=6)
                pending = asyncio.create_task(anext(updates))
                push_part(
                    peer,
                    address,
                    4,
                    4,
                    sample(42, numbers=[{"id": 2, "value": 21}], microphone_privacy=True),
                    count=6,
                )
                await answer(peer, "speaker_info", info(42))
                await answer(peer, "feature_page", page(TEMPERATURE, revision=42))
                latest = await pending
                assert latest.microphone_privacy is True
                assert latest.catalog.catalog_revision == 42
                assert latest.values == {"amp_temperature": 21}
            released, _ = await peer.subscribe(conductor.PLAYER_TOPICS)
            assert released.session == session


@pytest.mark.asyncio
async def test_catalog_uses_advertised_quantities_and_keeps_unclassified_sensors():
    cycle = pb.Feature(id=3, key="cycle", kind="NUMBER", unit="s", quantity="DURATION")
    probe = pb.Feature(id=4, key="probe", kind="NUMBER", measurement=True, quantity=99)
    count = pb.Feature(id=6, key="count", kind="NUMBER", quantity="QUANTITY_UNSPECIFIED")
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            loading = asyncio.create_task(client.speaker_catalog(peer.node_id))
            await answer(peer, "speaker_info", info())
            await answer(peer, "feature_page", page(cycle, probe, cursor=2))
            await answer(peer, "feature_page", page(count))
            features = (await loading).features
            assert features["count"].quantity is None
            assert features["cycle"].quantity is Quantity.DURATION
            assert not features["cycle"].measurement
            assert features["probe"].quantity is None
            assert features["probe"].measurement


@pytest.mark.asyncio
async def test_panel_change_restarts_reads_but_never_replays_writes():
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            loading = asyncio.create_task(client.speaker_catalog(peer.node_id))
            await answer(peer, "speaker_info", info(1))
            await answer(peer, "feature_page", page(FIRMWARE, cursor=1, revision=1))
            await answer(peer, "feature_page", STALE, status=control.ACK_STATUS_FAILED)
            await answer(peer, "speaker_info", info())
            await answer(peer, "feature_page", page(HEATER))
            catalog = await loading
            assert list(catalog.features) == ["panel_heater"]
            for choice in (-1, 2, False, "high"):
                with pytest.raises(ValueError):
                    await client.set_feature(peer.node_id, "panel_heater", choice, catalog=catalog)
            with pytest.raises(ValueError):
                await client.set_feature(peer.node_id, "absent", 0, catalog=catalog)
            write = asyncio.create_task(
                client.set_feature(peer.node_id, "panel_heater", 0, catalog=catalog)
            )
            request, _ = await answer(peer, "set_feature", STALE, status=control.ACK_STATUS_FAILED)
            assert request.HasField("choice") and request.choice == 0
            with pytest.raises(CommandRejected) as refused:
                await write
            assert refused.value.speaker_result is SpeakerResult.STALE_CATALOG
            assert refused.value.status is AckStatus.FAILED
            assert refused.value.device_error == 259
            # The next explicit write resolves the stable key against the new ID.
            write = asyncio.create_task(client.set_feature(peer.node_id, "panel_heater", "off"))
            await answer(peer, "speaker_info", info(42))
            changed = pb.Feature(id=7, key="panel_heater", kind="SELECT", choices=["low", "off"])
            await answer(peer, "feature_page", page(changed, revision=42))
            request, _ = await answer(peer, "set_feature", ACCEPTED)
            assert request == pb.FeatureWrite(catalog_revision=42, id=7, choice=1)
            assert await write is SpeakerResult.ACCEPTED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_page",
    [
        page(HEATER, cursor=1),
        page(TEMPERATURE),
        page(HEATER, revision=1),
        page(),
    ],
)
async def test_incomplete_or_inconsistent_catalog_is_never_returned(bad_page):
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            loading = asyncio.create_task(client.speaker_catalog(peer.node_id))
            await answer(peer, "speaker_info", info())
            await answer(peer, "feature_page", page(TEMPERATURE, cursor=1))
            await answer(peer, "feature_page", bad_page)
            with pytest.raises(CommandUncertain):
                await loading


@pytest.mark.asyncio
async def test_native_player_actions_and_reads_keep_zero_and_false():
    arguments = {
        PlayerAction.SET_VOLUME: {"volume": 0.0},
        PlayerAction.SET_MUTED: {"muted": False},
        PlayerAction.PLAY_URL: {"url": URL},
        PlayerAction.ANNOUNCE: {"url": URL},
    }
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            for action in PlayerAction:
                args = arguments.get(action, {})
                task = asyncio.create_task(client.player_command(peer.node_id, action, **args))
                request, _ = await answer(peer, "player_command", ACCEPTED)
                assert request == pb.PlayerCommand(action=action.name, **args)
                assert request.WhichOneof("argument") == next(iter(args), None)
                assert await task is SpeakerResult.ACCEPTED
            for value, expected in [(2, SpeakerPlayback.BUFFERING), (88, SpeakerPlayback.UNKNOWN)]:
                task = asyncio.create_task(client.player_state(peer.node_id))
                await answer(peer, "player_state", pb.DeviceReply(player_state={"playback": value}))
                assert await task == PlayerState(expected, 0, False)


@pytest.mark.asyncio
async def test_refusals_and_unknown_results_never_echo_urls():
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            bad_request = asyncio.create_task(client.speaker_info(peer.node_id))
            await answer(peer, "speaker_info", b"", status=control.ACK_STATUS_BAD_REQUEST)
            with pytest.raises(CommandRejected) as refused:
                await bad_request
            assert refused.value.status is AckStatus.BAD_REQUEST
            assert refused.value.speaker_result is None
            for result, status, error in [
                (
                    pb.DeviceReply(speaker_result=pb.SPEAKER_CONFLICT),
                    control.ACK_STATUS_FAILED,
                    CommandRejected,
                ),
                (pb.DeviceReply(player_state={}), control.ACK_STATUS_OK, CommandUncertain),
                (pb.DeviceReply(speaker_result=99), control.ACK_STATUS_OK, CommandUncertain),
                (b"\x80", control.ACK_STATUS_OK, CommandUncertain),
            ]:
                task = asyncio.create_task(
                    client.player_command(peer.node_id, PlayerAction.PLAY_URL, url=URL)
                )
                await answer(peer, "player_command", result, status=status)
                with pytest.raises(error) as failure:
                    await task
                assert "token=" not in str(failure.value)
                if error is CommandRejected:
                    assert failure.value.speaker_result == SpeakerResult.CONFLICT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,second", [(None, ACCEPTED), (b"", ACCEPTED), (b"", b""), (b"", None)]
)
async def test_loss_and_busy_retry_the_identical_datagram(first, second):
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            task = asyncio.create_task(
                client.player_command(
                    peer.node_id,
                    PlayerAction.VOLUME_UP,
                    timeout=0.35,
                )
            )
            _, packet = await answer(peer, "player_command", first, status=control.ACK_STATUS_BUSY)
            status = control.ACK_STATUS_OK if second is ACCEPTED else control.ACK_STATUS_BUSY
            _, retry = await answer(peer, "player_command", second, status=status)
            assert packet == retry
            if second is ACCEPTED:
                assert await task is SpeakerResult.ACCEPTED
            else:
                with pytest.raises(CommandUncertain):
                    await task


async def delayed_busy(peer, accepted, duplicate):
    command, first, endpoint = await peer.command()
    if duplicate:
        peer.ack(endpoint, command.request_id, status=control.ACK_STATUS_BUSY)
    _, retry, _ = await peer.command()
    assert first == retry
    # A late BUSY can be the original refusal or a duplicate.
    peer.ack(endpoint, command.request_id, status=control.ACK_STATUS_BUSY)
    if accepted:
        peer.send(
            endpoint,
            conductor.ACK,
            control.Ack(
                request_id=command.request_id,
                application=ACCEPTED.SerializeToString(),
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("duplicate", [False, True])
async def test_late_busy_after_retransmission_does_not_prove_a_refusal(accepted, duplicate):
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            task = asyncio.create_task(
                client.player_command(
                    peer.node_id,
                    PlayerAction.VOLUME_UP,
                    timeout=0.35,
                )
            )
            await delayed_busy(peer, accepted, duplicate)
            if accepted:
                assert await task is SpeakerResult.ACCEPTED
            else:
                with pytest.raises(CommandUncertain):
                    await task


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("duplicate", [False, True])
async def test_sync_late_busy_after_retransmission_waits_for_a_final_ack(accepted, duplicate):
    with Peer() as peer:
        client = conductor.ControlClient(client_id=CLIENT_ID)
        try:
            request = device_control.command("player-command", player_action="volume_up")
            task = asyncio.create_task(
                asyncio.to_thread(
                    client.command,
                    peer.endpoint.host,
                    peer.endpoint.control_port,
                    *request,
                    retry_busy=True,
                    timeout=0.35,
                )
            )
            await delayed_busy(peer, accepted, duplicate)
            ack = await task
            assert ack["status"] == ("ok" if accepted else "timeout")
        finally:
            await asyncio.to_thread(client.close)


@pytest.mark.asyncio
async def test_queued_busy_write_cannot_retry_past_the_callers_deadline():
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            read = asyncio.create_task(client.player_state(peer.node_id))
            command, _, endpoint = await peer.command()
            write = asyncio.create_task(
                client.player_command(
                    peer.node_id,
                    PlayerAction.VOLUME_UP,
                    timeout=0.2,
                )
            )
            # Leave less than the first 150 ms retry interval for the queued write.
            await asyncio.sleep(0.1)
            peer.send(
                endpoint,
                conductor.ACK,
                control.Ack(
                    request_id=command.request_id,
                    application=pb.DeviceReply(player_state={}).SerializeToString(),
                ),
            )
            await read
            await answer(peer, "player_command", b"", status=control.ACK_STATUS_BUSY)
            with pytest.raises(CommandRejected) as refused:
                await write
            assert refused.value.status is AckStatus.BUSY
            with pytest.raises(TimeoutError):
                await peer.receive(conductor.COMMAND, timeout=0.25)


@pytest.mark.asyncio
async def test_denied_device_stream_reports_unavailable():
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            async with aclosing(client.watch_speaker(peer.node_id)) as updates:
                pending = asyncio.create_task(anext(updates))
                await grant(peer, DiagnosticTopic.DEVICE, 0)
                with pytest.raises(NodeUnavailable):
                    await pending


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["missing_info", "missing_sample", "bad_request"])
async def test_first_sample_budget_includes_grant_and_catalog_and_releases_topic(reply):
    with Peer() as peer:
        async with connected(peer) as (client, _, session):
            async with aclosing(client.watch_speaker(peer.node_id, timeout=0.3)) as updates:
                pending = asyncio.create_task(anext(updates))
                requested, address = await peer.subscribe(
                    conductor.PLAYER_TOPICS | DiagnosticTopic.DEVICE
                )
                await asyncio.sleep(0.13)
                peer.accept(
                    address,
                    requested.session,
                    topics=conductor.PLAYER_TOPICS | DiagnosticTopic.DEVICE,
                )
                if reply == "bad_request":
                    await answer(peer, "speaker_info", b"", status=control.ACK_STATUS_BAD_REQUEST)
                    with pytest.raises(CommandRejected) as refused:
                        await pending
                    assert refused.value.status is AckStatus.BAD_REQUEST
                else:
                    if reply == "missing_info":
                        await answer(peer, "speaker_info", None)
                    else:
                        await answer(peer, "speaker_info", info())
                        await asyncio.sleep(0.08)
                        await answer(peer, "feature_page", page(HEATER))
                    # The 0.3 s budget started before waiting for the grant.
                    async with asyncio.timeout(0.24):
                        with pytest.raises(NodeUnavailable):
                            await pending
                released, _ = await peer.subscribe(conductor.PLAYER_TOPICS)
                assert released.session == session


def test_synchronous_native_actions_and_exact_revision_round_trip():
    for field in ("speaker_info", "player_state"):
        assert pb.DeviceCommand.FromString(
            device_control.command(field.replace("_", "-"))[1]
        ).HasField(field)

    def decode(action, reply):
        return device_control.decode_reply(
            action, {"status": "ok", "application": reply.SerializeToString()}
        )

    revision = decode("speaker-info", info())["speaker_info"]["catalog_revision"]
    request = device_control.command("feature-page", catalog_revision=revision)
    assert pb.DeviceCommand.FromString(request[1]).feature_page.catalog_revision == REVISION
    features = decode("feature-page", page(HEATER))["feature_page"]
    request = device_control.command(
        "set-feature",
        catalog_revision=features["catalog_revision"],
        feature_id=features["features"][0]["id"],
        choice=0,
    )
    assert pb.DeviceCommand.FromString(request[1]).set_feature == pb.FeatureWrite(
        catalog_revision=REVISION,
        id=9,
        choice=0,
    )
    request = device_control.command("player-command", player_action="set_muted", muted=False)
    assert pb.DeviceCommand.FromString(request[1]).player_command.HasField("muted")
    assert decode("player-command", ACCEPTED)["speaker_result"] == "accepted"
    assert decode("player-state", pb.DeviceReply(player_state={}))["player_state"] == {
        "volume": 0.0,
        "muted": False,
        "playback": "UNKNOWN",
    }
    with pytest.raises(device_control.DeviceControlError, match="stale_catalog"):
        device_control.decode_reply(
            "set-feature", {"status": "failed", "application": STALE.SerializeToString()}
        )
    assert "speaker" not in device_state.decode_state(b"")
    assert device_state.decode_state(sample())["speaker"]["catalog_revision"] == REVISION


@pytest.mark.parametrize(
    "action,arguments",
    [
        ("player-command", {"player_action": "unknown"}),
        ("player-command", {"player_action": "set_muted"}),
        ("player-command", {"player_action": "set_muted", "muted": 0}),
        ("player-command", {"player_action": "set_volume", "volume": float("nan")}),
        ("player-command", {"player_action": "set_volume", "volume": 1.01}),
        ("player-command", {"player_action": "set_volume", "volume": False}),
        ("player-command", {"player_action": "play_url", "url": URL + "#bad"}),
        ("player-command", {"player_action": "announce", "url": URL, "gain": 50}),
        ("player-command", {"player_action": "pause", "muted": False}),
        ("player-command", {"player_action": "play", "operation": "provider"}),
        ("set-feature", {"catalog_revision": 1, "feature_id": 1}),
        ("set-feature", {"catalog_revision": 1, "feature_id": 0, "choice": 0}),
        ("set-feature", {"catalog_revision": 1, "feature_id": 1, "choice": -1}),
        ("feature-page", {"catalog_revision": 0}),
        ("feature-page", {"catalog_revision": 2**64}),
        ("feature-page", {"catalog_revision": 1, "cursor": True}),
        ("player-state", {"volume": 0.0}),
        ("speaker-info", {"catalog_revision": 1}),
        ("restart", {"choice": 0}),
    ],
)
def test_mismatched_arguments_are_rejected_locally(action, arguments):
    with pytest.raises(ValueError) as failure:
        device_control.command(action, **arguments)
    assert "token=" not in str(failure.value)

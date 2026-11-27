"""Run the full provider scenario through DNS-SD and two UDP speakers."""

from collections import defaultdict

import pytest
from test_media import MediaBoard

from py_uma import UmaClient
from py_uma._generated import bridge_device_pb2 as bridge
from validation.provider_smoke import run_provider_smoke
from validation.udp_group import open_udp_group

MUSIC_URL = "https://player.local:8097/track.flac?signature=a%2Fb%3D"
ANNOUNCEMENT_URL = "http://player.local/clip.wav"


@pytest.mark.asyncio
async def test_public_provider_scenario_over_udp():
    boards = defaultdict(MediaBoard)

    def application(node, payload):
        request = bridge.DeviceCommand.FromString(payload)
        status, reply = boards[node.node_id].handle(node, request)
        return status, reply.SerializeToString()

    async with open_udp_group(application=application) as speakers:
        leader, follower = speakers.leader, speakers.follower
        volumes_before = (leader.volume, follower.volume)

        async with speakers.advertise() as zeroconf, UmaClient(zeroconf=zeroconf) as client:
            await run_provider_smoke(
                client,
                leader.node_id,
                follower.node_id,
                MUSIC_URL,
                ANNOUNCEMENT_URL,
                timeout=5,
            )

        (music,) = boards[leader.node_id].history.values()
        (announcement,) = boards[follower.node_id].history.values()
        assert (music.action, music.url, music.state) == ("play_music", MUSIC_URL, "cancelled")
        assert (announcement.action, announcement.url, announcement.state) == (
            "play_announcement",
            ANNOUNCEMENT_URL,
            "finished",
        )
        assert (leader.volume, follower.volume) == volumes_before
        assert follower.leader_id == follower.node_id
        assert not leader.members

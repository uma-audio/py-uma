"""Tests for the control-channel client (needs the protobuf package).

The codec tests run anywhere. The interop tests run the C++ endpoint over fake and real nodes
(`tests/interop/control_fixture.cpp`, path in CONDUCTOR_CONTROL_FIXTURE, set by ctest).
Set CONDUCTOR_CONTROL_FIXTURE_REQUIRED=1 to fail interop when the path is missing.
"""

import os
import socket
import struct
import subprocess
import threading
import time
import types
import unittest
from functools import cached_property
from unittest import mock

from py_uma import conductor as cc
from py_uma._generated import conductor_control_pb2 as pb


def header(packet_type: int, sender: int = 0x0102030405060708) -> bytes:
    return struct.pack("<4sBBBBQ", b"CNDR", 1, packet_type, 0, 0, sender)


def fixed32(field: int, value: int) -> bytes:
    return bytes([field << 3 | 5]) + struct.pack("<I", value)


def node(**fields) -> pb.Node:
    defaults = dict(name="Desk", role=pb.ROLE_FOLLOWER, sink_channels=1, channel_selection=pb.CHANNEL_SELECTION_RIGHT,
                    clock_state=pb.CLOCK_STATE_LOCKED, subscribed=True, last_reply=pb.LEADER_REPLY_ACCEPTED,
                    level=65535, latency_ms=500, leader_id=0xAA, leader=pb.Endpoint(address=0x0A000001, port=4010),
                    leader_instance=9, single_speaker=False,
                    codec=pb.CodecSettings(codec=pb.CODEC_OPUS, opus_bitrate_kbps=192, opus_complexity=7,
                                           opus_loss_percent=15),
                    stream_codec=pb.CODEC_OPUS)
    defaults.update(fields)
    return pb.Node(**defaults)


class Codec(unittest.TestCase):
    def test_header_and_subscribe_layout(self):
        datagram = cc.encode_subscribe(0x0102030405060708, 0xC00C, 0x5E55, topics=0x21)
        self.assertEqual(datagram[:16], header(cc.SUBSCRIBE))
        self.assertEqual(datagram[16:], fixed32(1, 0xC00C) + fixed32(2, 0x5E55) + fixed32(4, 0x21))
        # Cookie and topics are sent also when 0.
        self.assertEqual(len(cc.encode_subscribe(1, 0, 5, topics=0)), 16 + 15)
        self.assertIsNone(cc.decode_header(b"CNDR"))
        self.assertIsNone(cc.decode_header(b"XNDR" + datagram[4:]))
        self.assertIsNone(cc.decode_header(datagram[:4] + b"\x02" + datagram[5:]))  # version 2
        self.assertIsNone(cc.decode_header(datagram[:6] + b"\x01" + datagram[7:]))  # a reserved flag

    def test_header_version_and_packet_type_must_match_the_channel(self):
        for packet_type in range(256):
            control = 0x30 <= packet_type <= 0x3D
            audio = 1 <= packet_type <= 3 or 0x10 <= packet_type <= 0x1E or packet_type in (0x20, 0x21, 0x22, 0x23)
            for version in (0, 1, 2, 3, 4, 5):
                datagram = cc.HEADER.pack(b"CNDR", version, packet_type, 0, 0, 7) + b"payload"
                decoded = (packet_type, 7, b"payload")
                self.assertEqual(cc.decode_header(datagram), decoded if control and version == 1 else None)
                self.assertEqual(cc.decode_audio_header(datagram), decoded if audio and version == 4 else None)
        audio_header = cc.HEADER.pack(b"CNDR", 4, 0x10, 0, 0, 7)
        self.assertIsNotNone(cc.decode_audio_header(audio_header + bytes(1384)))
        self.assertIsNone(cc.decode_audio_header(audio_header + bytes(1385)))
        with self.assertRaises(ValueError):
            cc.encode(7, 0x10, b"")

    def test_commands(self):
        builders = {"set_volume": cc.command_set_volume(0.5, True), "set_group_volume": cc.command_set_group_volume(0.5),
                    "playback": cc.command_playback("previous"),
                    "set_source_priority": cc.command_set_source_priority(2, 9),
                    "set_source_latency": cc.command_set_source_latency(2, 175),
                    "join": cc.command_join("10.0.0.7", 4010), "leave": cc.command_leave(), "flush": cc.command_flush(),
                    "set_settings": cc.command_set_settings(channel_selection="left", clock_sync="both"),
                    "set_codec": cc.command_set_codec("opus", 192, 3, 10),
                    "set_group_input_order": cc.command_set_group_input_order(1, [(7, 2)]),
                    "set_single_speaker": cc.command_set_single_speaker(True),
                    "edit_group": cc.command_edit_group("detach", 1, 2),
                    "set_group_name": cc.command_set_group_name("bond", 2, "Room"),
                    "application": cc.command_application(b"\x08\x01")}
        self.assertEqual(set(builders), set(cc.COMMAND_KINDS))  # a builder for every kind
        self.assertEqual(builders["set_source_latency"][0], 12)
        self.assertEqual(builders["set_single_speaker"][0], 13)
        self.assertEqual(builders["set_group_name"][0], 16)
        for name, (kind, arguments) in builders.items():
            self.assertEqual(kind, cc.COMMAND_KINDS[name])
            datagram = cc.encode_command(1, 99, kind, arguments)
            self.assertLessEqual(len(datagram), 16 + 32)
            command = pb.Command.FromString(datagram[16:])
            self.assertEqual((command.request_id, command.WhichOneof("kind")), (99, name))
        for audio_port in (4010, 4012):
            join = cc.command_join("10.0.0.7", audio_port)
            command = pb.Command.FromString(cc.encode_command(1, 7, *join)[16:])
            self.assertEqual((command.join.leader.address, command.join.leader.port), (0x0A000007, audio_port))
        volume = pb.SetVolume.FromString(cc.command_set_volume(0.5)[1])
        self.assertEqual((volume.level, volume.HasField("muted")), (32768, False))
        volume = pb.SetVolume.FromString(cc.command_set_volume(muted=True)[1])
        self.assertEqual((volume.HasField("level"), volume.HasField("muted"), volume.muted), (False, True, True))
        settings = pb.SetSettings.FromString(cc.command_set_settings(channel_selection="right")[1])
        self.assertEqual(settings, pb.SetSettings(channel_selection=pb.CHANNEL_SELECTION_RIGHT))
        self.assertNotIn(1, pb.SetSettings.DESCRIPTOR.fields_by_number)
        for name, mode in (("beatlock_float", pb.CLOCK_SYNC_MODE_BEATLOCK_FLOAT),
                           ("beatlock_fixed", pb.CLOCK_SYNC_MODE_BEATLOCK_FIXED)):
            settings = pb.SetSettings.FromString(cc.command_set_settings(clock_sync=name)[1])
            self.assertEqual(settings, pb.SetSettings(clock_sync=mode))
        codec = pb.SetCodec.FromString(cc.command_set_codec("flac", fallback=False)[1]).codec
        self.assertEqual((codec.codec, codec.opus_bitrate_kbps, codec.opus_complexity, codec.fallback),
                         (pb.CODEC_FLAC, 256, 5, False))
        limit = cc.MAX_APPLICATION_COMMAND
        packet = cc.encode_command(1, 7, *cc.command_application(bytes(limit)))
        self.assertLessEqual(len(packet), 1384)
        application = pb.Command.FromString(packet[16:])
        self.assertEqual(application.application, bytes(limit))
        with self.assertRaises(ValueError):
            cc.command_application(bytes(limit + 1))
        with self.assertRaises(ValueError):
            cc.encode_command(1, 7, cc.COMMAND_KINDS["application"], bytes(limit + 1))
        # A kind the schema does not know is still sent, as an unknown field.
        unknown = pb.Command.FromString(cc.encode_command(1, 7, 0x55, b"")[16:])
        self.assertIsNone(unknown.WhichOneof("kind"))

    def test_scoped_name_command_requires_explicit_name_and_revision(self):
        full = "x" * 27 + "🎶"
        _, body = cc.command_set_group_name("playback", 0xFFFFFFFF, "\ufeff\t" + full + "\u2007 ")
        self.assertEqual(pb.SetGroupName.FromString(body), pb.SetGroupName(
            scope=pb.GROUP_NAME_SCOPE_PLAYBACK, revision=0xFFFFFFFF, name=full,
        ))
        for blank in ("", " \u3000\n"):
            clear = pb.SetGroupName.FromString(cc.command_set_group_name("bond", 1, blank)[1])
            self.assertEqual(clear.scope, pb.GROUP_NAME_SCOPE_BOND)
            self.assertTrue(clear.HasField("name"))
            self.assertEqual(clear.name, "")
        for scope in ("", "unspecified", "group", 1, None):
            with self.assertRaises(ValueError):
                cc.command_set_group_name(scope, 1, "")
        for revision in (None, False, True, 1.0, -1, 0, 2**32):
            with self.assertRaises(ValueError):
                cc.command_set_group_name("playback", revision, "")
        for name in (None, b"", full + "a", "a\x00b", "a\nb", "\x1c", "\x7f", "\ud800", "\ufffe", "\uffff"):
            with self.assertRaises(ValueError):
                cc.command_set_group_name("bond", 1, name)

    def test_topology_names_require_valid_canonical_text_and_an_owner(self):
        report = pb.GroupTopology(
            sequence=7, revision=19, leader_id=1, leader_instance=8, representative=1,
            members=[1, 2], capacity=3,
            playback=[pb.GroupPeer(id=1, representative=1), pb.GroupPeer(id=2, representative=1),
                      pb.GroupPeer(id=3)],
        )

        def decode(sender=1):
            return cc.decode_group_topology(sender, report.SerializeToString())

        _, unnamed = decode()
        self.assertIsNone(unnamed.group_name)
        self.assertIsNone(unnamed.bond_name)
        report.group_name = "Downstairs"
        report.bond_name = "x" * 27 + "🎶"
        sequence, both = decode()
        self.assertEqual(sequence, 7)
        self.assertEqual((both.group_name, both.bond_name), ("Downstairs", report.bond_name))
        for field in ("group_name", "bond_name"):
            saved = getattr(report, field)
            for bad in ("", " ", " padded", "label\u00a0", "é" * 16, "a\x00b", "a\nb", "\x7f", "\uffff"):
                setattr(report, field, bad)
                self.assertIsNone(decode(), (field, bad))
            setattr(report, field, saved)
        self.assertIsNone(cc.decode_group_topology(1, report.SerializeToString() + b"\x62\x01\xff"))
        del report.playback[-1]
        report.free_slots = 1
        self.assertIsNone(decode())  # only the local bond survives
        report.leader_id = 3
        report.free_slots = 0
        report.ClearField("playback")
        self.assertIsNone(decode())  # the representative cannot name the host's playback
        report.ClearField("group_name")
        self.assertEqual(decode()[1].bond_name, report.bond_name)
        self.assertIsNone(decode(2))  # another member cannot publish the bond name

    def test_topics(self):
        self.assertEqual(cc.topics_of("node, monitor"), 0x21)
        self.assertEqual(cc.topics_of("device,log"), 0xC0)
        self.assertEqual(cc.topic_names(0x21 | 0x8000_0000), ["node", "monitor"])
        with self.assertRaises(KeyError):
            cc.topics_of("node,volume")

    def test_replies(self):
        reply = pb.SubscribeReply(status=pb.SUBSCRIBE_STATUS_COOKIE_REQUIRED, session=5, cookie=9)
        self.assertEqual(cc.decode_subscribe_reply(reply.SerializeToString()),
                         {"status": "cookie_required", "session": 5, "cookie": 9, "topics": None})
        reply = pb.SubscribeReply(status=pb.SUBSCRIBE_STATUS_ACCEPTED, session=5, cookie=9, topics=0x1F)
        self.assertEqual(cc.decode_subscribe_reply(reply.SerializeToString())["topics"], 0x1F)
        reply = pb.SubscribeReply(status=pb.SUBSCRIBE_STATUS_FULL, session=5)
        self.assertEqual(cc.decode_subscribe_reply(reply.SerializeToString())["status"], "full")
        self.assertIsNone(cc.decode_subscribe_reply(b"\x08\x09"))  # no such status
        self.assertIsNone(cc.decode_subscribe_reply(b"\x15\x01"))  # truncated
        ack = pb.Ack(request_id=7, status=pb.ACK_STATUS_NOT_SUPPORTED, revision=44)
        self.assertEqual(cc.decode_ack(ack.SerializeToString()), {"request_id": 7, "status": "not_supported", "revision": 44})
        self.assertEqual(cc.decode_ack(pb.Ack(request_id=7, status=2).SerializeToString()),
                         {"request_id": 7, "status": "stale", "revision": 0})
        self.assertEqual(cc.decode_ack(pb.Ack(request_id=7, status=10).SerializeToString())["status"], "busy")
        self.assertEqual(cc.decode_ack(pb.Ack(request_id=7, status=11).SerializeToString())["status"], "stale_revision")
        self.assertEqual(cc.decode_ack(pb.Ack(request_id=7, status=12).SerializeToString())["status"], "incomplete")
        self.assertIsNone(cc.decode_ack(pb.Ack(request_id=7, status=14).SerializeToString()))
        self.assertEqual(cc.decode_ack(pb.Ack(request_id=7, status=13).SerializeToString())["status"], "pending")
        chunk = pb.ArtworkChunk(source=2, revision=7, offset=0, total_size=3, data=b"abc")
        self.assertEqual(cc.decode_artwork_chunk(chunk.SerializeToString())["bytes"], b"abc")
        self.assertIsNone(cc.decode_artwork_chunk(chunk.SerializeToString()[:-1]))

    def test_monitor(self):
        monitor = pb.Monitor(sequence=4, uptime_ms=9000, interval_ms=1000, sample_us=250, core_load=[10_000, 2_500],
                             memory=[pb.MemoryRegion(kind=pb.MEMORY_KIND_EXTERNAL, total=16 << 20, free=8 << 20,
                                                     min_free=7 << 20, largest_free=6 << 20)],
                             total_tasks=33,
                             tasks=[pb.Task(id=7, name="wifi", priority=5, state=pb.TASK_STATE_BLOCKED,
                                            external_stack=True, cpu=1_234, stack_free=3_000)])
        decoded = cc.decode_monitor(0xAB, monitor.SerializeToString())
        self.assertEqual(decoded["cores"], [1.0, 0.25])
        self.assertEqual(decoded["memory"], {"external": {"total": 16 << 20, "free": 8 << 20, "min_free": 7 << 20,
                                                          "largest_free": 6 << 20}})
        self.assertEqual(decoded["tasks"], [{"id": 7, "name": "wifi", "core": None, "priority": 5, "state": "blocked",
                                             "external_stack": True, "cpu": 0.1234, "stack_free": 3_000}])
        self.assertEqual((decoded["sequence"], decoded["sample_us"], decoded["total_tasks"]), (4, 250, 33))
        self.assertIsNone(cc.decode_monitor(0xAB, monitor.SerializeToString()[:-1]))

    def test_state_skips_unknown_fields_and_rejects_truncation(self):
        state = pb.State(sequence=3, revision=2, node=node(),
                         group=pb.Group(followers=[pb.GroupMember(id=0xBB)]))
        payload = state.SerializeToString() + b"\xf8\x01\x05"  # field 31, a varint, unknown to this client
        decoded = cc.decode_state(0xAB, payload)
        self.assertEqual(decoded["name"], "Desk")
        self.assertEqual(decoded["role"], "follower")
        self.assertIs(decoded["single_speaker"], False)
        state.node.ClearField("single_speaker")
        self.assertIsNone(cc.decode_state(0xAB, state.SerializeToString()))
        for enabled in (False, True):
            state.node.single_speaker = enabled
            self.assertIs(cc.decode_state(0xAB, state.SerializeToString())["single_speaker"], enabled)
        self.assertEqual(decoded["follower"]["leader"], "10.0.0.1:4010")
        self.assertEqual(decoded["follower"]["last_reply"], "accepted")
        # A follower whose leader asked for a cookie: LeaderReply 5.
        waiting = cc.decode_state(0xAB, pb.State(node=node(last_reply=5)).SerializeToString())
        self.assertEqual(waiting["follower"]["last_reply"], "cookie_required")
        # LeaderReply 6, the last value, which no node reports (its follower leaves at once).
        closed = cc.decode_state(0xAB, pb.State(node=node(last_reply=6)).SerializeToString())
        self.assertEqual(closed["follower"]["last_reply"], "closed")
        unassigned = cc.decode_state(0xAB, pb.State(node=node(last_reply=4)).SerializeToString())
        self.assertIsNone(unassigned)
        self.assertEqual((decoded["sink_channels"], decoded["channel_selection"]), (1, "right"))
        self.assertEqual(decoded["codec"], {"codec": "opus", "opus_bitrate_kbps": 192, "opus_complexity": 7,
                                            "opus_loss_percent": 15, "fallback": False})
        self.assertEqual(decoded["stream_codec"], "opus")
        self.assertEqual(decoded["clock"], {"state": "locked", "mode": "beatlock_float", "preference": "beatlock_float",
                                            "sync_state": "no_sync"})
        self.assertEqual((decoded["sequence"], decoded["revision"]), (3, 2))
        self.assertEqual(decoded["leader"]["followers"], [{"id": "00000000000000bb", "volume": None}])
        # Sections of topics not subscribed to are absent.
        self.assertEqual((decoded["sources"], decoded["now_playing"]), ([], None))
        self.assertIsNone(cc.decode_state(0xAB, state.SerializeToString()[:-1]))

    def test_an_unknown_source_kind_reads_as_other(self):
        sources = pb.Sources()
        for index, kind in enumerate((pb.SOURCE_KIND_BLUETOOTH, 2, 9), start=1):
            sources.sources.add(id=index, kind=kind, latency_ms=500, capabilities=3)
        decoded = cc.decode_state(0xAB, pb.State(sources=sources).SerializeToString())
        self.assertEqual([source["kind"] for source in decoded["sources"]], ["bluetooth", "other", "other"])

    def test_sources_require_unique_ids_capabilities_and_input_latency(self):
        state = pb.State(node=node())
        state.sources.sources.add(id=1, latency_ms=50, capabilities=3)
        source = state.sources.sources.add(id=2, latency_ms=65535, capabilities=3)
        self.assertIsNotNone(cc.decode_state(0xAB, state.SerializeToString()))
        for field, values in (("id", (0, 1, 65536)), ("latency_ms", (0, 49, 65536)), ("capabilities", (0, 1, 2))):
            original = getattr(source, field)
            for value in values:
                setattr(source, field, value)
                self.assertIsNone(cc.decode_state(0xAB, state.SerializeToString()))
            setattr(source, field, original)

    def test_group_lists_ten_and_an_empty_one(self):
        group = pb.Group(followers=[pb.GroupMember(id=i, volume=pb.Volume(level=65535, muted=True))
                                    for i in range(1, 11)])
        state = pb.State(group=group)
        decoded = cc.decode_state(0xAB, state.SerializeToString())
        self.assertEqual(decoded["leader"]["followers"],
                         [{"id": f"{i:016x}", "volume": {"level": 1.0, "muted": True}}
                          for i in range(1, 11)])
        state.group.Clear()
        decoded = cc.decode_state(0xAB, state.SerializeToString())
        self.assertEqual(decoded["leader"]["followers"], [])

    def test_now_playing(self):
        playing = pb.NowPlaying(source=2, state=pb.PLAYBACK_STATE_PLAYING, title="Teardrop", duration_ms=0,
                                artwork=pb.Artwork(revision=7, size=3000, content_type="image/jpeg"))
        decoded = cc.decode_state(0xAB, pb.State(now_playing=playing).SerializeToString())["now_playing"]
        self.assertEqual((decoded["title"], decoded["artist"], decoded["state"]), ("Teardrop", None, "playing"))
        self.assertEqual((decoded["duration_ms"], decoded["position_ms"]), (0, None))  # presence, not value
        self.assertEqual(decoded["artwork"], {"kind": "bytes", "revision": 7, "size": 3000,
                                              "content_type": "image/jpeg", "url": None})
        playing = pb.NowPlaying(artwork=pb.Artwork(revision=1, url="http://x/y.jpg"))
        decoded = cc.decode_state(0xAB, pb.State(now_playing=playing).SerializeToString())["now_playing"]
        self.assertEqual((decoded["artwork"]["kind"], decoded["artwork_url"]), ("url", "http://x/y.jpg"))

    def test_debug_merges_into_the_state(self):
        debug = pb.Debug(sequence=5, clock=pb.Clock(state=pb.CLOCK_STATE_LOCKED, offset_ns=-12, phase_error_ns=400,
                                                    missing_blocks=3),
                         counters=pb.Counters(values=[1, 2]), control=pb.Counters(values=[9] * 19))
        decoded = cc.decode_debug(0xAB, debug.SerializeToString())
        self.assertIsNone(decoded["clock"]["raw_offset_ns"])
        debug.clock.raw_offset_ns = -25
        self.assertEqual(cc.decode_debug(0xAB, debug.SerializeToString())["clock"]["raw_offset_ns"], -25)
        self.assertEqual((decoded["clock"]["offset_ns"], decoded["clock"]["phase_error_ns"]), (-12, 400))
        self.assertEqual(decoded["counters"], {"packets_received": 1, "packets_invalid": 2})
        self.assertEqual((decoded["control"]["log_packets"], decoded["control"]["counter_18"]), (9, 9))
        state = cc.decode_state(0xAB, pb.State(node=node()).SerializeToString())
        merged = cc.merge_debug(state, decoded)
        self.assertEqual((merged["name"], merged["clock"]["state"], merged["clock"]["offset_ns"]), ("Desk", "locked", -12))
        self.assertEqual((merged["counters"]["packets_invalid"], merged["follower"]["missing_blocks"]), (2, 3))
        self.assertEqual(merged["follower"]["leader"], "10.0.0.1:4010")
        self.assertEqual(state["counters"], {})  # a copy
        self.assertIsNone(cc.decode_debug(0xAB, b"\x12\x05"))

    def test_the_states_clock_mode_and_state_win_over_an_older_debug(self):
        # A command's ack names the State that shows its result; the Debug sample before it may
        # be a second old and must not take the change back, then or at the next merge.
        floating = (pb.CLOCK_SYNC_MODE_BEATLOCK_FLOAT, pb.SYNC_STATE_BEATLOCK_FLOAT, "beatlock_float")
        fixed = (pb.CLOCK_SYNC_MODE_BEATLOCK_FIXED, pb.SYNC_STATE_BEATLOCK_FIXED, "beatlock_fixed")
        for (mode, sync, name), (old_mode, old_sync, old_name) in ((fixed, floating), (floating, fixed)):
            with self.subTest(state=name, debug=old_name):
                debug = pb.Debug(clock=pb.Clock(state=pb.CLOCK_STATE_ACQUIRING, mode=old_mode, sync_state=old_sync))
                stale = cc.decode_debug(0xAB, debug.SerializeToString())
                message = pb.State(node=node(clock_sync_mode=mode, clock_sync_preference=old_mode, sync_state=sync))
                state = cc.decode_state(0xAB, message.SerializeToString())
                self.assertEqual(state["clock"]["preference"], old_name)
                for _ in range(2):
                    state = cc.merge_debug(state, stale)
                    clock = state["clock"]
                    self.assertEqual((clock["mode"], clock["sync_state"], clock["state"]), (name, name, "locked"))
                # Without a node section, Debug supplies the clock.
                bare = cc.merge_debug(cc.decode_state(0xAB, pb.State().SerializeToString()), stale)
                clock = bare["clock"]
                self.assertEqual((clock["mode"], clock["sync_state"], clock["state"]), (old_name, old_name, "acquiring"))
                newer = cc.decode_debug(0xAB, pb.Debug(clock=pb.Clock(state=pb.CLOCK_STATE_LOCKED)).SerializeToString())
                self.assertEqual(cc.merge_debug(bare, newer)["clock"]["state"], "locked")

    def test_device_and_log(self):
        part = pb.Device(sequence=3, part=1, parts=2, schema="conductor.control.Node", body=node(name="").SerializeToString())
        self.assertEqual(cc.decode_device(part.SerializeToString())["part"], 1)
        self.assertIsNone(cc.decode_device(pb.Device(part=2, parts=2).SerializeToString()))
        device = {"sequence": 3, "schema": "conductor.control.Node",
                  "parts": {1: pb.Node(latency_ms=250).SerializeToString(), 0: pb.Node(name="X").SerializeToString()}}
        merged = cc.merge_device(device, pb.Node())
        self.assertEqual((merged.name, merged.latency_ms), ("X", 250))
        log = pb.Log(first_line=7, dropped=1, lines=[pb.LogLine(unit="esp", tag="wifi", level=pb.LOG_LEVEL_WARN,
                                                                uptime_us=12, text="weak"),
                                                     pb.LogLine(unit="stm32", text="boot", level=pb.LOG_LEVEL_INFO)])
        self.assertEqual(cc.decode_log(log.SerializeToString()),
                         {"first_line": 7, "dropped": 1, "lines": [
                             {"unit": "esp", "tag": "wifi", "level": "warn", "uptime_us": 12, "text": "weak"},
                             {"unit": "stm32", "tag": "", "level": "info", "uptime_us": None, "text": "boot"}]})
        log.lines[1].level = 9
        self.assertIsNone(cc.decode_log(log.SerializeToString()))


class NodeRestart(unittest.TestCase):
    """A node that restarts numbers its States from the start again; the client must not take
    them for reordered old ones."""

    NODE_ID = 0xF1C5

    def setUp(self):
        self.node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.node.bind(("127.0.0.1", 0))
        self.node.settimeout(3.0)
        self.port = self.node.getsockname()[1]
        self.client = cc.ControlClient(bind_address="127.0.0.1")

    def tearDown(self):
        self.client.close()
        self.node.close()

    def reply(self, to, status, cookie, session, topics=cc.DEFAULT_TOPICS):
        reply = pb.SubscribeReply(status=cc.SUBSCRIBE_STATUS.index(status), session=session, cookie=cookie,
                                  topics=topics if status == "accepted" else 0)
        self.node.sendto(cc.encode(self.NODE_ID, cc.SUBSCRIBE_REPLY, reply.SerializeToString()), to)

    def push_state(self, to, sequence, name):
        state = pb.State(sequence=sequence, revision=1,
                         node=pb.Node(name=name, level=0x8000, leader_id=self.NODE_ID, single_speaker=False),
                         sources=pb.Sources(), group=pb.Group())
        if name is None:
            state.node.ClearField("single_speaker")
        self.node.sendto(cc.encode(self.NODE_ID, cc.STATE, state.SerializeToString()), to)

    def subscribe(self, cookie, sequence, name):
        """Answers Subscribes until one carries `cookie`, then accepts it with a State."""
        while True:
            datagram, source = self.node.recvfrom(2048)
            packet_type, _, payload = cc.decode_header(datagram)
            if packet_type != cc.SUBSCRIBE:
                continue
            subscribe = pb.Subscribe.FromString(payload)
            if subscribe.cookie != cookie:
                self.reply(source, "cookie_required", cookie, subscribe.session)
                continue
            self.reply(source, "accepted", cookie, subscribe.session, subscribe.topics)
            self.push_state(source, sequence, name)
            return source

    def test_reacquires_each_stream_after_a_late_pre_restart_packet(self):
        subscription = self.client.watch("127.0.0.1", self.port, topics=cc.PLAYER_TOPICS)
        self.subscribe(cookie=11, sequence=50_000, name="before")
        source = self.subscribe(cookie=22, sequence=1, name="after")

        def wait_until(predicate):
            deadline = time.monotonic() + 2.0
            while not predicate():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

        def topology(sequence):
            report = pb.GroupTopology(
                sequence=sequence, revision=1, leader_id=self.NODE_ID, leader_instance=7,
                capacity=5, free_slots=4, playback=[pb.GroupPeer(id=self.NODE_ID)],
            )
            self.node.sendto(cc.encode(self.NODE_ID, cc.GROUP_TOPOLOGY, report.SerializeToString()), source)

        wait_until(lambda: subscription.sequence == 1)
        for kind in (cc.STATE, cc.GROUP_TOPOLOGY):
            with self.subTest(kind=kind):
                def push(sequence):
                    if kind == cc.STATE:
                        self.push_state(source, sequence, "delayed")
                    else:
                        topology(sequence)

                def current():
                    return subscription.sequence if kind == cc.STATE else subscription.topology_sequence

                original = subscription.session
                push(50_001)
                wait_until(lambda: current() == 50_001)
                push(2)
                time.sleep(0.12)
                self.assertEqual(current(), 50_001)
                self.assertEqual(subscription.session, original)
                # The rejected packet cannot itself become a fresh sample.
                with mock.patch.object(cc, "STALE_AFTER", 0.10):
                    push(3)
                    wait_until(lambda: subscription.session != original)
                self.assertIsNone(subscription.state)
                self.assertIsNone(subscription.topology)
                self.assertFalse(subscription.subscribed)
                self.subscribe(cookie=22, sequence=4, name="reacquired")
                topology(4)
                wait_until(lambda: subscription.sequence == subscription.topology_sequence == 4)
                self.assertEqual(subscription.state["name"], "reacquired")

    def test_takes_the_states_of_a_restarted_node(self):
        subscription = self.client.watch("localhost", self.port)
        self.subscribe(cookie=11, sequence=50_000, name="before")
        self.assertIsNotNone(self.client.wait_for_state("127.0.0.1", self.port, 3.0,
                                                        lambda s: s["name"] == "before"))
        # The restarted node has a new secret: the keepalive's cookie no longer verifies, and
        # its States count from 1 again.
        source = self.subscribe(cookie=22, sequence=1, name=None)
        deadline = time.monotonic() + 2.0
        while not subscription.subscribed or subscription.cookie != 22:
            self.assertLess(time.monotonic(), deadline, "no grant after restart")
            time.sleep(0.01)
        self.assertIsNone(self.client.wait_for_state("127.0.0.1", self.port, 0.1))
        self.assertEqual(subscription.last_state, 0.0)
        blocked = self.client.command("127.0.0.1", self.port, *cc.command_set_volume(0.15))
        self.assertEqual(blocked["status"], "unavailable")
        self.push_state(source, 1, "after")
        self.assertIsNotNone(self.client.wait_for_state("127.0.0.1", self.port, 3.0,
                                                        lambda s: s["name"] == "after"),
                             "the restarted node's State was dropped as an old one")


class CookieRequired(unittest.TestCase):
    """A `cookie_required` is answered at once, but once per keepalive period: a node that asks for
    a cookie every time costs the newcomer bucket two Subscribes per keepalive, not one per round
    trip."""

    NODE_ID = 0xC00C

    def setUp(self):
        self.node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.node.bind(("127.0.0.1", 0))
        self.node.settimeout(0.05)
        self.port = self.node.getsockname()[1]
        self.client = cc.ControlClient(bind_address="127.0.0.1")

    def tearDown(self):
        self.client.close()
        self.node.close()

    def subscribes(self, seconds):
        """The Subscribes that arrive within `seconds`, as (arrival, Subscribe, source)."""
        received = []
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            try:
                datagram, source = self.node.recvfrom(2048)
            except socket.timeout:
                continue
            header_ = cc.decode_header(datagram)
            if header_ is not None and header_[0] == cc.SUBSCRIBE:
                received.append((time.monotonic(), pb.Subscribe.FromString(header_[2]), source))
        return received

    def cookie_required(self, subscribe, source, cookie):
        reply = pb.SubscribeReply(status=cc.SUBSCRIBE_STATUS.index("cookie_required"), session=subscribe.session,
                                  cookie=cookie)
        self.node.sendto(cc.encode(self.NODE_ID, cc.SUBSCRIBE_REPLY, reply.SerializeToString()), source)

    def test_the_first_contact_is_answered_at_once(self):
        with mock.patch.object(cc, "KEEPALIVE", 30.0):  # no keepalive after the first within the test
            subscription = self.client.watch("127.0.0.1", self.port)
            # The watch's Subscribe and the keepalive loop's first, which schedules the next.
            deadline = time.monotonic() + 2.0
            while subscription.next_keepalive < time.monotonic() + 10.0:
                self.assertLess(time.monotonic(), deadline, "no keepalive")
                time.sleep(0.01)
            first = self.subscribes(0.1)
            self.assertEqual([subscribe.cookie for _, subscribe, _ in first], [0, 0])
            _, subscribe, source = first[0]
            self.cookie_required(subscribe, source, 0x7777)
            # The next keepalive is 30 s away: a Subscribe now is the answer.
            answer = self.subscribes(1.0)
        self.assertEqual([subscribe.cookie for _, subscribe, _ in answer], [0x7777])

    def test_a_node_that_always_asks_for_a_cookie_gets_two_subscribes_per_keepalive(self):
        keepalive, duration = 0.2, 1.5
        cookie = 0
        received = []
        with mock.patch.object(cc, "KEEPALIVE", keepalive):
            self.client.watch("127.0.0.1", self.port)
            deadline = time.monotonic() + duration
            while time.monotonic() < deadline:
                for arrival, subscribe, source in self.subscribes(0.01):
                    received.append(arrival)
                    cookie += 1  # a new secret every time: no cookie ever verifies
                    self.cookie_required(subscribe, source, cookie)
        # A keepalive per period, from the start and at the end, each answered once at once, and
        # the watch's own Subscribe. Unbounded, a round trip on loopback draws hundreds.
        periods = duration / keepalive + 1
        self.assertLessEqual(len(received), 2 * periods + 1)
        self.assertGreaterEqual(len(received), duration / keepalive / 2, "the client gave up")


class Reachability(unittest.TestCase):
    """Subscription.error() from the datagrams that come from the node. The client's clock
    (cc.time) is the test's own; the node answers only when the test does."""

    CLIENT_ID = 0x5EED

    def setUp(self):
        self.now = 1000.0
        clock = mock.patch.object(cc, "time", types.SimpleNamespace(monotonic=lambda: self.now, sleep=time.sleep))
        clock.start()
        self.addCleanup(clock.stop)
        self.node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.node.bind(("127.0.0.1", 0))
        self.node.settimeout(2.0)
        self.port = self.node.getsockname()[1]
        self.client = cc.ControlClient(client_id=self.CLIENT_ID, bind_address="127.0.0.1")

    def tearDown(self):
        self.client.close()
        self.node.close()

    def subscribe_at(self, now):
        """Sets the client's clock to `now`; the next Subscribe, sent once the keepalive loop saw it."""
        self.now = now
        while True:
            datagram, source = self.node.recvfrom(2048)
            header_ = cc.decode_header(datagram)
            if header_ is not None and header_[0] == cc.SUBSCRIBE:
                return pb.Subscribe.FromString(header_[2]), source

    def test_a_node_that_never_answers_becomes_unreachable_and_is_asked_every_5_s(self):
        subscription = self.client.watch("127.0.0.1", self.port)
        self.subscribe_at(1000.0)  # the watch's
        self.subscribe_at(1000.0)  # the keepalive loop's first
        self.assertEqual(subscription.error(self.now), "no state yet")
        self.subscribe_at(1000.0 + cc.STALE_AFTER + 1)
        self.assertEqual(subscription.error(self.now), "unreachable")
        self.subscribe_at(1000.0 + cc.OFFLINE_AFTER + 1)
        self.assertEqual(subscription.next_keepalive, self.now + 5.0)

    def test_full_reply_reaches_the_subscription_for_the_supplied_id(self):
        subscription = self.client.watch("127.0.0.1", self.port)
        datagram, source = self.node.recvfrom(2048)
        packet_type, sender, payload = cc.decode_header(datagram)
        self.assertEqual((packet_type, sender), (cc.SUBSCRIBE, self.CLIENT_ID))
        subscribe = pb.Subscribe.FromString(payload)
        reply = pb.SubscribeReply(status=pb.SUBSCRIBE_STATUS_FULL, session=subscribe.session)
        self.node.sendto(cc.encode(0x5EE, cc.SUBSCRIBE_REPLY, reply.SerializeToString()), source)
        deadline = time.monotonic() + 2.0
        while not subscription.last_reply and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(subscription.last_reply, "full")
        self.assertIsNone(subscription.state)

    def test_a_node_that_answers_a_subscription_without_state_is_reachable(self):
        subscription = self.client.watch("127.0.0.1", self.port, cc.TOPICS["monitor"])
        subscribe, source = self.subscribe_at(1000.0)
        reply = pb.SubscribeReply(status=cc.SUBSCRIBE_STATUS.index("accepted"), session=subscribe.session,
                                  cookie=5, topics=cc.TOPICS["monitor"])
        self.node.sendto(cc.encode(0x5EE, cc.SUBSCRIBE_REPLY, reply.SerializeToString()), source)
        deadline = time.monotonic() + 2.0
        while not subscription.subscribed:
            self.assertLess(time.monotonic(), deadline, "no acceptance")
            time.sleep(0.01)
        self.assertEqual(subscription.error(self.now), "")
        self.assertEqual(subscription.error(self.now + cc.STALE_AFTER), "stale")


class ArtworkBounds(unittest.TestCase):
    def setUp(self):
        self.node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.node.bind(("127.0.0.1", 0))
        self.node.settimeout(2)
        self.port = self.node.getsockname()[1]
        self.client = cc.ControlClient(bind_address="127.0.0.1")

    def tearDown(self):
        self.client.close()
        self.node.close()

    def send_chunk(self, **fields):
        chunk = pb.ArtworkChunk(**fields)
        self.node.sendto(cc.encode(1, cc.ARTWORK_CHUNK, chunk.SerializeToString()),
                         ("127.0.0.1", self.client.local_port))

    def test_oversized_remote_size_is_rejected_before_allocating_or_sending(self):
        for size in (-1, 0, 65537, 0xFFFFFFFF):
            self.assertIsNone(self.client.artwork("127.0.0.1", self.port, 2, 7, size))
        self.node.settimeout(0.05)
        with self.assertRaises(socket.timeout):
            self.node.recvfrom(2048)

    def test_unsolicited_wrong_source_and_short_chunks_are_not_retained(self):
        for revision in range(100, 132):
            self.send_chunk(source=2, revision=revision, offset=0, total_size=4, data=b"junk")
        result = []
        thread = threading.Thread(target=lambda: result.append(
            self.client.artwork("127.0.0.1", self.port, 2, 7, 4, timeout=1)))
        thread.start()
        try:
            request, _ = self.node.recvfrom(2048)
            self.assertEqual(cc.decode_header(request)[0], cc.ARTWORK_REQUEST)
            self.send_chunk(source=3, revision=7, offset=0, total_size=4, data=b"evil")
            self.send_chunk(source=2, revision=7, offset=0, total_size=4, data=b"x")
            self.send_chunk(source=2, revision=7, offset=0, total_size=4, data=b"abcd")
        finally:
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, [b"abcd"])
        self.assertEqual(self.client._chunks, {})
        self.assertEqual(self.client._artwork_requests, {})


class SerializedRpc(unittest.TestCase):
    """Exercise actual UDP sends and acknowledgements while concurrent callers compete."""

    def setUp(self):
        self.client = cc.ControlClient(bind_address="127.0.0.1")
        self.nodes = []
        self.threads = []
        self.node = self.new_node()

    def new_node(self):
        node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        node.bind(("127.0.0.1", 0))
        node.settimeout(2.0)
        self.nodes.append(node)
        return node

    def tearDown(self):
        self.client.close()
        for thread in self.threads:
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive(), "RPC caller remained blocked after close")
        for node in self.nodes:
            node.close()

    def start_call(self, node, builder, timeout=2.0, address="127.0.0.1"):
        result, started, done = {}, threading.Event(), threading.Event()

        def call():
            started.set()
            try:
                result.update(self.client.command(address, node.getsockname()[1], *builder, timeout=timeout))
            finally:
                done.set()

        thread = threading.Thread(target=call)
        self.threads.append(thread)
        thread.start()
        self.assertTrue(started.wait(1.0))
        return result, done

    def receive(self, node):
        datagram, source = node.recvfrom(2048)
        packet_type, _, payload = cc.decode_header(datagram)
        self.assertEqual(packet_type, cc.COMMAND)
        return pb.Command.FromString(payload), datagram, source

    def acknowledge(self, node, source, request_id):
        ack = pb.Ack(request_id=request_id, revision=1)
        node.sendto(cc.encode(1, cc.ACK, ack.SerializeToString()), source)

    def test_calls_of_different_kinds_wait_and_retries_keep_the_same_bytes(self):
        first, first_done = self.start_call(self.node, cc.command_set_volume(0.2))
        command, datagram, source = self.receive(self.node)
        second, second_done = self.start_call(self.node, cc.command_playback('next'), address="localhost")
        retried, retry_bytes, _ = self.receive(self.node)
        self.assertEqual(retry_bytes, datagram)
        self.assertEqual(retried.request_id, command.request_id)
        self.assertFalse(first_done.is_set())
        self.assertFalse(second_done.is_set())
        self.acknowledge(self.node, source, command.request_id)
        following, _, source = self.receive(self.node)
        self.assertEqual(following.request_id, command.request_id + 1)
        self.assertEqual(following.WhichOneof('kind'), 'playback')
        self.acknowledge(self.node, source, following.request_id)
        self.assertTrue(first_done.wait(1.0))
        self.assertTrue(second_done.wait(1.0))
        self.assertEqual((first['status'], second['status']), ('ok', 'ok'))

    def test_a_different_speaker_can_progress_while_the_first_waits(self):
        other = self.new_node()
        _, first_done = self.start_call(self.node, cc.command_leave())
        first, _, source = self.receive(self.node)
        result, other_done = self.start_call(other, cc.command_flush())
        second, _, other_source = self.receive(other)
        self.acknowledge(other, other_source, second.request_id)
        self.assertTrue(other_done.wait(1.0))
        self.assertEqual(result['status'], 'ok')
        self.assertFalse(first_done.is_set())
        self.acknowledge(self.node, source, first.request_id)
        self.assertTrue(first_done.wait(1.0))

    def test_an_ack_from_the_wrong_speaker_cannot_complete_an_rpc(self):
        other = self.new_node()
        result, done = self.start_call(self.node, cc.command_leave())
        command, _, source = self.receive(self.node)
        self.acknowledge(other, source, command.request_id)
        self.assertFalse(done.wait(0.05))
        self.acknowledge(self.node, source, command.request_id)
        self.assertTrue(done.wait(1.0))
        self.assertEqual(result['status'], 'ok')

    def test_timeout_releases_the_next_call_and_a_late_ack_is_ignored(self):
        result, done = self.start_call(self.node, cc.command_leave(), timeout=0.08)
        first, _, source = self.receive(self.node)
        following_result, following_done = self.start_call(self.node, cc.command_flush())
        following, _, _ = self.receive(self.node)
        self.assertEqual(following.request_id, first.request_id + 1)
        self.assertTrue(done.wait(1.0))
        self.assertEqual(result['status'], 'timeout')
        self.acknowledge(self.node, source, first.request_id)
        self.assertFalse(following_done.wait(0.05))
        self.acknowledge(self.node, source, following.request_id)
        self.assertTrue(following_done.wait(1.0))
        self.assertEqual(following_result['status'], 'ok')

    def test_the_first_ack_answers_and_a_later_not_subscribed_only_subscribes_again(self):
        """A node that stalls running a command can drop the slot meanwhile and answer the queued
        retransmission `not_subscribed` after the first copy's `ok`. The call returns `ok`."""
        port = self.node.getsockname()[1]
        subscription = self.client.watch("127.0.0.1", port, topics=0)
        while True:
            datagram, source = self.node.recvfrom(2048)
            if cc.decode_header(datagram)[0] == cc.SUBSCRIBE:
                break
        reply = pb.SubscribeReply(status=cc.SUBSCRIBE_STATUS.index("accepted"), session=subscription.session,
                                  cookie=7, topics=0)
        self.node.sendto(cc.encode(1, cc.SUBSCRIBE_REPLY, reply.SerializeToString()), source)
        deadline = time.monotonic() + 1.0
        while subscription.cookie != 7 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(subscription.cookie, 7)

        class LateWake(threading.Event):
            """Wakes the caller only after the receive thread handled the second Ack, whose
            `not_subscribed` clears the cookie: the order a busy caller thread sees."""

            def wait(self, timeout=None):
                woke = super().wait(timeout)
                until = time.monotonic() + 1.0
                while woke and subscription.cookie and time.monotonic() < until:
                    time.sleep(0.01)
                return woke

        pending = cc._Pending
        with mock.patch.object(cc, "_Pending", lambda request_id: pending(request_id, event=LateWake())):
            result, done = self.start_call(self.node, cc.command_join("192.0.2.1", 4010))
            while True:
                datagram, source = self.node.recvfrom(2048)
                packet_type, _, payload = cc.decode_header(datagram)
                if packet_type == cc.COMMAND:
                    break
            request_id = pb.Command.FromString(payload).request_id
            self.acknowledge(self.node, source, request_id)
            refused = pb.Ack(request_id=request_id, status=cc.ACK_STATUS.index("not_subscribed"))
            self.node.sendto(cc.encode(1, cc.ACK, refused.SerializeToString()), source)
            self.assertTrue(done.wait(2.0))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(subscription.cookie, 0, "the not_subscribed did not make the client subscribe again")

    def test_close_wakes_an_active_call_and_its_queued_successor(self):
        first, first_done = self.start_call(self.node, cc.command_leave())
        self.receive(self.node)
        queued, queued_done = self.start_call(self.node, cc.command_flush())
        self.client.close()
        self.assertTrue(first_done.wait(1.0))
        self.assertTrue(queued_done.wait(1.0))
        self.assertEqual((first['status'], queued['status']), ('closed', 'closed'))


class CallbackFailure(unittest.TestCase):
    """The callbacks run on the receive thread. One that raises ends neither the thread nor the
    answers it takes; the client's next command() and wait_for_state() raise the exception."""

    def setUp(self):
        self.node = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.node.bind(("127.0.0.1", 0))
        self.node.settimeout(2.0)
        self.port = self.node.getsockname()[1]
        self.failure = ValueError("the callback failed")
        self.states = []
        self.client = cc.ControlClient(bind_address="127.0.0.1", on_state=self.on_state)

    def tearDown(self):
        self.client.close()
        self.node.close()

    def on_state(self, subscription):
        self.states.append(subscription.state["sequence"])
        raise self.failure

    def test_the_receive_thread_goes_on_and_the_next_calls_raise(self):
        subscription = self.client.watch("127.0.0.1", self.port, topics=pb.TOPIC_NODE)
        _, source = self.node.recvfrom(2048)
        reply = pb.SubscribeReply(session=subscription.session, cookie=7, topics=pb.TOPIC_NODE)
        self.node.sendto(cc.encode(1, cc.SUBSCRIBE_REPLY, reply.SerializeToString()), source)
        for sequence in (1, 2):
            state = pb.State(sequence=sequence, revision=1,
                             node=pb.Node(name="node", level=0x8000, leader_id=1, single_speaker=False))
            self.node.sendto(cc.encode(1, cc.STATE, state.SerializeToString()), source)
        deadline = time.monotonic() + 2.0
        while len(self.states) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.states, [1, 2], "the first exception ended the receive thread")
        with self.assertRaises(ValueError) as raised:
            self.client.wait_for_state("127.0.0.1", self.port)
        self.assertIs(raised.exception, self.failure)
        with self.assertRaises(ValueError):
            self.client.command("127.0.0.1", self.port, *cc.command_flush())


@unittest.skipUnless(
    os.environ.get("CONDUCTOR_CONTROL_FIXTURE") or os.environ.get("CONDUCTOR_CONTROL_FIXTURE_REQUIRED") == "1",
    "needs the C++ control fixture (run via ctest)",
)
class Interop(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.client = cc.ControlClient(bind_address="127.0.0.1", on_log=lambda _, log: self.logs.append(log))
        self.addCleanup(self.client.close)

    def start_fixture(self, *args):
        path = os.environ.get("CONDUCTOR_CONTROL_FIXTURE")
        self.assertTrue(path, "CONDUCTOR_CONTROL_FIXTURE must point to the native fixture")
        process = subprocess.Popen([path, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, timeout=5)
        self.addCleanup(process.stdin.close)
        return process

    @cached_property
    def port(self):
        self.fixture = self.start_fixture()
        port = int(self.fixture.stdout.readline().split()[1])
        self.client.watch("127.0.0.1", port)
        return port

    def state(self, predicate=None):
        state = self.client.wait_for_state("127.0.0.1", self.port, 3.0, predicate)
        self.assertIsNotNone(state, "no matching state from the fixture")
        return state

    def command(self, builder):
        return self.client.command("127.0.0.1", self.port, *builder)

    def skip(self, milliseconds):
        self.fixture.stdin.write(f"skip {milliseconds}\n")
        self.fixture.stdin.flush()

    def wait(self, condition, what, timeout=4.0):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, f"no {what}")
            time.sleep(0.05)

    def test_real_nodes_share_group_and_bond_names_across_clients_and_restart(self):
        host = "127.0.0.1"
        leader = self.start_fixture("--node", "1")
        follower = self.start_fixture("--node", "2")
        control, audio = map(int, leader.stdout.readline().split()[1:])
        other = int(follower.stdout.readline().split()[1])
        second = cc.ControlClient(bind_address=host)
        self.addCleanup(second.close)
        a = self.client.watch(host, control, cc.PLAYER_TOPICS, expected_node_id=1)
        b = second.watch(host, control, cc.PLAYER_TOPICS, expected_node_id=1)
        mate = self.client.watch(host, other, cc.PLAYER_TOPICS, expected_node_id=2)
        self.wait(lambda: all(s.topology and s.state for s in (a, b, mate)), "initial snapshots")

        def send(client, command, port=control, expected="ok"):
            result = client.command(host, port, *command)
            self.assertEqual(result["status"], expected, result)

        send(self.client, cc.command_join(host, audio), other)
        self.wait(lambda: len(a.topology.playback) == 2 and mate.topology.leader_id == 1, "join")
        revision = a.topology.revision
        send(self.client, cc.command_set_group_name("playback", revision, "  Café  "))
        self.wait(lambda: a.topology.group_name == b.topology.group_name == "Café", "shared name")
        send(second, cc.command_set_group_name("playback", revision, "Stale"), expected="stale_revision")
        send(self.client, cc.command_set_group_name("playback", mate.topology.revision, "Wrong"), other,
             "not_supported")
        for invalid in (None, "Broken\0name", "é" * 16):
            body = pb.SetGroupName(scope=pb.GROUP_NAME_SCOPE_PLAYBACK, revision=b.topology.revision,
                                   name=invalid)
            send(second, (16, body.SerializeToString()), expected="bad_request")

        send(self.client, cc.command_set_single_speaker(True))
        self.wait(lambda: a.topology.bond_name == b.topology.bond_name == "Café"
                  and mate.topology.representative == 1, "transfer to bond")
        self.assertIsNone(b.topology.group_name)
        self.assertIsNone(mate.topology.bond_name)
        send(second, cc.command_set_group_name("bond", b.topology.revision, "Living Room"))
        self.wait(lambda: a.topology.bond_name == "Living Room", "bond rename")

        self.client.close()
        second.close()
        for process in (leader, follower):
            process.stdin.write("restart\n")
            process.stdin.flush()
        for process, port in ((leader, control), (follower, other)):
            self.assertEqual(int(process.stdout.readline().split()[1]), port)
        fresh = cc.ControlClient(bind_address=host)
        self.addCleanup(fresh.close)
        room = fresh.watch(host, control, cc.PLAYER_TOPICS, expected_node_id=1)
        self.wait(lambda: room.state and room.topology and room.topology.bond_name == "Living Room",
                  "saved name on fresh client")
        send(fresh, cc.command_set_group_name("bond", room.topology.revision, ""))
        self.wait(lambda: room.topology.bond_name is None, "cleared name")

    def test_subscribes_and_decodes_the_whole_state(self):
        # The counters come with Debug, once a second.
        self.state()
        self.skip(1000)
        state = self.client.wait_for_state("127.0.0.1", self.port, 4.0, lambda s: s["counters"])
        self.assertIsNotNone(state, "no state with counters")
        self.assertEqual(self.client.subscription("127.0.0.1", self.port).granted, cc.DEFAULT_TOPICS)
        self.assertEqual(state["id"], "000000000000f1c5")
        self.assertEqual(state["name"], "Fixture")
        self.assertIs(state["single_speaker"], False)
        self.assertEqual(state["role"], "leader")
        self.assertEqual(state["http_port"], 80)
        self.assertAlmostEqual(state["volume"]["level"], 0.5, places=4)
        self.assertEqual(state["sources"], [{"id": 2, "name": "bluetooth", "priority": 100, "active": True,
                                             "selected": True, "kind": "bluetooth", "latency_ms": 500,
                                             "capabilities": ["play", "pause", "next", "metadata", "artwork"]}])
        follower = state["leader"]["followers"][0]
        self.assertEqual(follower["id"], "00000000000000bb")
        self.assertNotIn("address", follower)
        self.assertEqual((state["sink_channels"], state["channel_selection"]), (1, "mono"))
        self.assertEqual(state["codec"], {"codec": "flac", "opus_bitrate_kbps": 256, "opus_complexity": 5,
                                          "opus_loss_percent": 20, "fallback": True})
        self.assertEqual(state["stream_codec"], "flac")
        self.assertTrue(follower["volume"]["muted"])
        playing = state["now_playing"]
        self.assertEqual((playing["title"], playing["artist"], playing["state"]), ("Teardrop", "Massive Attack", "paused"))
        self.assertEqual((playing["duration_ms"], playing["position_ms"]), (330_000, 12_000))
        self.assertEqual(playing["artwork"], {"kind": "bytes", "revision": 7, "size": 3000,
                                              "content_type": "image/jpeg", "url": None})
        self.assertEqual(state["counters"]["underruns"], 2)
        self.assertEqual(state["control"]["subscribers"], 1)
        self.assertEqual(state["clock"]["mode"], "beatlock_float")

    def test_commands_change_the_state(self):
        before = self.state()
        ack = self.command(cc.command_set_volume(0.25))
        self.assertEqual(ack["status"], "ok")
        self.assertGreater(ack["revision"], before["revision"])
        after = self.state(lambda s: s["revision"] >= ack["revision"])
        self.assertAlmostEqual(after["volume"]["level"], 0.25, places=4)
        self.assertEqual(self.command(cc.command_playback("play"))["status"], "ok")
        self.state(lambda s: s["now_playing"]["state"] == "playing")
        self.assertEqual(self.command(cc.command_playback("previous"))["status"], "not_supported")
        self.assertEqual(self.command(cc.command_set_source_priority(9, 1))["status"], "unknown_source")
        for enabled in (True, False):
            self.assertEqual(self.command(cc.command_set_single_speaker(enabled))["status"], "ok")
            self.state(lambda s: s["single_speaker"] is enabled)
            sub = self.client.watch("127.0.0.1", self.port, cc.DEFAULT_TOPICS | pb.TOPIC_GROUP_TOPOLOGY)
            self.wait(lambda: sub.topology and bool(sub.topology.representative) == enabled, "topology")
            self.assertEqual(sub.topology.capacity, 5)
            self.assertEqual(sub.topology.members, (0xF1C5, 0xBB) if enabled else ())
            self.assertEqual(sub.topology.free_slots, 3)
        self.assertEqual(self.command(cc.command_set_source_latency(2, 175))["status"], "ok")
        self.state(lambda s: s["sources"][0]["latency_ms"] == 175)
        # A reserved field invalidates the entire edit, even alongside a valid channel change.
        invalid = (cc.COMMAND_KINDS["set_settings"], b"\x08\x64\x10\x02")
        self.assertEqual(self.command(invalid)["status"], "bad_request")
        self.assertEqual(self.command(cc.command_set_settings(channel_selection="left"))["status"], "ok")
        self.state(lambda s: s["channel_selection"] == "left")
        # The fixture's policy offers BeatLock Float and BeatLock Fixed only.
        self.assertEqual(self.command(cc.command_set_settings(clock_sync="both"))["status"], "not_supported")
        ack = self.command(cc.command_set_settings(clock_sync="beatlock_fixed"))
        self.assertEqual(ack["status"], "ok")
        clock = self.state(lambda s: s["revision"] >= ack["revision"])["clock"]
        self.assertEqual((clock["preference"], clock["mode"]), ("beatlock_fixed", "beatlock_float"))
        ack = self.command(cc.command_set_codec("opus", 128, 2, 30))
        self.assertEqual(ack["status"], "ok")
        codec = self.state(lambda s: s["revision"] >= ack["revision"])["codec"]
        self.assertEqual(codec, {"codec": "opus", "opus_bitrate_kbps": 128, "opus_complexity": 2,
                                 "opus_loss_percent": 30, "fallback": True})
        ack = self.command(cc.command_set_codec("flac", fallback=False))
        self.assertEqual(self.state(lambda s: s["revision"] >= ack["revision"])["codec"]["fallback"], False)
        self.assertEqual(self.command(cc.command_set_codec("opus", 500))["status"], "bad_request")
        self.assertEqual(self.command((0x55, b""))["status"], "bad_request")  # a kind the node does not know
        self.assertEqual(self.command(cc.command_join("10.0.0.1", 4010))["status"], "ok")
        state = self.state(lambda s: s["role"] == "follower")
        self.assertEqual(state["follower"]["leader"], "10.0.0.1:4010")
        self.assertIsNone(state["now_playing"])
        self.assertEqual(self.command(cc.command_playback("next"))["status"], "forwarded")
        self.assertEqual(self.command(cc.command_set_group_volume(0.2))["status"], "not_leader")
        self.assertEqual(self.command(cc.command_leave())["status"], "ok")
        self.state(lambda s: s["role"] == "leader")

    def test_fetches_artwork_in_chunks(self):
        artwork = self.state()["now_playing"]["artwork"]
        image = self.client.artwork("127.0.0.1", self.port, 2, artwork["revision"], artwork["size"])
        self.assertEqual(image, bytes((i * 7) & 0xFF for i in range(3000)))
        self.assertIsNone(self.client.artwork("127.0.0.1", self.port, 2, 8, 3000, timeout=1.0))  # gone

    def test_topics_choose_what_arrives(self):
        self.state()
        self.assertIsNone(self.client.subscription("127.0.0.1", self.port).monitor)
        # Volume and the monitor only: the node section alone, and a sample a second.
        subscription = self.client.watch("127.0.0.1", self.port, cc.topics_of("node,monitor"))
        state = self.state(lambda s: s["sources"] == [] and s["now_playing"] is None and s["counters"] == {})
        self.assertEqual(state["name"], "Fixture")
        self.wait(lambda: subscription.granted == 0x21, "grant of node and monitor")
        self.skip(1000)
        # Let the first tick take the monitor baseline.
        time.sleep(0.1)
        self.skip(1000)
        self.wait(lambda: subscription.monitor is not None, "monitor sample")
        monitor = subscription.monitor
        self.assertEqual(monitor["cores"], [0.25, 0.75])
        self.assertEqual(monitor["memory"]["external"]["total"], 16_777_216)
        self.assertEqual([t["name"] for t in monitor["tasks"]], ["cnd_ingress", "IDLE0"])
        self.assertEqual((monitor["tasks"][0]["core"], monitor["tasks"][0]["cpu"]), (1, 0.16))
        self.assertTrue(monitor["tasks"][1]["external_stack"])
        self.assertEqual(monitor["total_tasks"], 30)
        # Back to everything: the sections return at once.
        self.client.watch("127.0.0.1", self.port, cc.DEFAULT_TOPICS)
        self.wait(lambda: subscription.granted == cc.DEFAULT_TOPICS, "grant of the default topics")
        self.skip(1000)
        self.assertEqual(self.state(lambda s: s["now_playing"] is not None and s["counters"])["counters"]["underruns"],
                         2)

    def test_device_and_log_topics(self):
        self.state()
        subscription = self.client.watch("127.0.0.1", self.port, cc.topics_of("device,log"))
        self.wait(lambda: subscription.granted == 0xC0, "grant of device and log")
        self.skip(1000)
        self.wait(lambda: subscription.device is not None and len(subscription.device["parts"]) == 2, "device sample")
        self.assertEqual(subscription.device["schema"], "conductor.control.Node")
        device = cc.merge_device(subscription.device, pb.Node())
        self.assertTrue(device.HasField("single_speaker"))
        self.assertIs(device.single_speaker, False)
        self.assertEqual((device.name, device.latency_ms), ("Fixture device", 250))
        self.wait(lambda: sum(len(log["lines"]) for log in self.logs) >= 3, "log lines")
        self.assertEqual((self.logs[0]["first_line"], self.logs[0]["dropped"]), (1, 4))
        lines = [line for log in self.logs for line in log["lines"]]
        self.assertEqual(lines, [
            {"unit": "fix", "tag": "main", "level": "info", "uptime_us": 1000, "text": "started"},
            {"unit": "fix", "tag": "main", "level": "warn", "uptime_us": 2000, "text": "low battery"},
            {"unit": "fix", "tag": "main", "level": "info", "uptime_us": None, "text": "ready"}])

    def test_resubscribes_after_being_forgotten(self):
        self.state()
        # Hold this client's keepalive and move the node's clock past the 3 s after the last
        # datagram at which it forgets a client. Once its tick has, the client hears so on its next
        # command, subscribes again at once and its commands work.
        self.client.subscription("127.0.0.1", self.port).next_keepalive = time.monotonic() + 60
        deadline = time.monotonic() + 3.0
        while True:
            self.skip(3500)
            status = self.command(cc.command_set_volume(0.3))["status"]
            if status == "not_subscribed":
                break
            self.assertEqual(status, "ok")
            self.assertLess(time.monotonic(), deadline, "never forgotten")
        deadline = time.monotonic() + 3.0
        while self.command(cc.command_set_volume(0.3))["status"] != "ok":
            self.assertLess(time.monotonic(), deadline, "never subscribed again")
            time.sleep(0.05)

    def test_a_stale_request_starts_a_new_session_that_clears_the_watermark(self):
        self.state()
        self.assertEqual(self.command(cc.command_set_volume(0.3))["status"], "ok")
        subscription = self.client.subscription("127.0.0.1", self.port)
        session = subscription.session
        # A request far ahead of this client's own, from its socket and with its ID: the node runs
        # it and its watermark jumps there, so the client's next request is older.
        ahead = (self.client._rpcs[("127.0.0.1", self.port)].next_request + 2**30) % 2**32 or 1
        self.client._send(("127.0.0.1", self.port),
                          cc.encode_command(self.client.client_id, ahead, *cc.command_set_volume(0.2)))
        self.wait(lambda: abs(self.state()["volume"]["level"] - 0.2) < 0.001, "volume from the request ahead")
        stale = self.command(cc.command_set_volume(0.4))
        self.assertEqual((stale["status"], stale["revision"]), ("stale", 0))
        self.assertNotEqual(subscription.session, session, "the stale Ack started no new session")
        self.assertAlmostEqual(self.state()["volume"]["level"], 0.2, places=3)
        # Once the node has the new session, the command runs.
        self.wait(lambda: subscription.subscribed, "acceptance of the new session")
        self.assertEqual(self.command(cc.command_set_volume(0.4))["status"], "ok")
        self.wait(lambda: abs(self.state()["volume"]["level"] - 0.4) < 0.001, "volume from the new session")

    def test_application_command_carries_its_reply(self):
        # The fixture puts the command count before the echoed body.
        self.state()
        first = self.command(cc.command_application(b"ping"))
        self.assertEqual((first["status"], first["application"]), ("ok", b"\x01ping"))
        self.assertEqual(self.command(cc.command_application(b""))["status"], "bad_request")


if __name__ == "__main__":
    unittest.main()

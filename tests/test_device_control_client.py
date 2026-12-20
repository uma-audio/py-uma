"""Device client encoding, identity checks and failure handling without hardware."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from py_uma import conductor
from py_uma import device_control as dc
from py_uma._generated import bridge_device_pb2 as pb


def request(action, **kwargs):
    return pb.DeviceCommand.FromString(dc.command(action, **kwargs)[1])


class DeviceClient(unittest.TestCase):
    def test_imports_without_the_bench_package(self):
        """The client needs its bindings and Conductor's client only; a bench setting cannot stop it."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                'import sys; from py_uma import device_control; sys.exit("hil" in sys.modules)',
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "HIL_VOLUME_CAP": "1",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_actions_have_explicit_presence_including_false(self):
        for action in set(dc.ACTIONS).difference(dc.MEDIA_ACTIONS, dc.SPEAKER_ACTIONS):
            command = request(action, address="01:02:03:04:05:06", name="Kitchen")
            self.assertIsNotNone(command.WhichOneof("action"), action)
            self.assertLessEqual(len(command.SerializeToString()), 128)
        self.assertFalse(request("pairing-off").bluetooth_pairing)
        self.assertEqual(
            request("forget", address="01-02-03-04-05-06").bluetooth_forget.address,
            bytes(range(1, 7)),
        )
        for address in (None, "", "01:02", "not-an-address"):
            with self.assertRaises(ValueError):
                request("forget", address=address)

    def test_set_name_preserves_utf8_and_checks_the_byte_limit(self):
        name = "é" * 15 + "!"
        self.assertEqual(request("set-name", name=name).set_name, name)
        for invalid in (None, "", "   ", "é" * 16, "Kitchen\0Den", "Kitchen\n"):
            with self.assertRaises(ValueError):
                request("set-name", name=invalid)

    def client(self):
        client = Mock()
        client.watch.return_value = SimpleNamespace(
            subscribed=True, state={"id": "000030eda0f442b8"}, granted=conductor.TOPICS["node"]
        )
        return client

    def test_command_uses_udp_and_decodes_the_private_reply(self):
        client = self.client()
        reply = pb.DeviceReply(devices=[pb.PairedDevice(address=bytes(range(6)), connected=True)])
        client.command.return_value = {"status": "ok", "application": reply.SerializeToString()}
        with patch.object(conductor, "ControlClient", return_value=client):
            result = dc.run("127.0.0.1", "devices", expected_node="30eda0f442b8")
        self.assertEqual(result["devices"], [{"address": "00:01:02:03:04:05", "connected": True}])
        args, _ = client.command.call_args
        self.assertEqual(args[:3], ("127.0.0.1", 4011, conductor.COMMAND_KINDS["application"]))
        self.assertEqual(client.command.call_args.kwargs["expected_node_id"], 0x30EDA0F442B8)
        request = pb.DeviceCommand.FromString(args[3])
        self.assertEqual(request.WhichOneof("action"), "bluetooth_devices")
        client.close.assert_called_once()

    def test_wrong_node_is_refused_before_any_mutation(self):
        client = self.client()
        with patch.object(conductor, "ControlClient", return_value=client):
            with self.assertRaisesRegex(dc.DeviceControlError, "wrong_node"):
                dc.run("127.0.0.1", "wifi-clear", expected_node="1234")
        client.command.assert_not_called()
        client.close.assert_called_once()

    def test_subscription_timeout_sends_no_command(self):
        client = self.client()
        client.watch.return_value.subscribed = False
        with patch.object(conductor, "ControlClient", return_value=client):
            with self.assertRaisesRegex(dc.DeviceControlError, "subscription_timeout"):
                dc.run("127.0.0.1", "restart", timeout=0)
        client.command.assert_not_called()
        client.close.assert_called_once()

    def test_denied_node_grant_sends_no_command(self):
        client = self.client()
        client.watch.return_value.granted = 0
        with patch.object(conductor, "ControlClient", return_value=client):
            with self.assertRaisesRegex(dc.DeviceControlError, "node_topic_denied"):
                dc.run("127.0.0.1", "devices")
        client.command.assert_not_called()
        client.close.assert_called_once()

    def test_failed_operation_surfaces_the_device_error(self):
        client = self.client()
        reply = pb.DeviceReply(error=257, wifi_cleared=True)
        client.command.return_value = {"status": "failed", "application": reply.SerializeToString()}
        with patch.object(conductor, "ControlClient", return_value=client):
            with self.assertRaises(dc.DeviceControlError) as caught:
                dc.run("127.0.0.1", "restart")
        self.assertEqual(caught.exception.error, 257)
        self.assertTrue(caught.exception.reply["wifi_cleared"])
        client.close.assert_called_once()

    def test_factory_reset_reports_whether_it_was_recorded(self):
        self.assertEqual(request("factory-reset").WhichOneof("action"), "factory_reset")
        client = self.client()
        client.command.return_value = {
            "status": "ok",
            "application": pb.DeviceReply(factory_reset=True).SerializeToString(),
        }
        with patch.object(conductor, "ControlClient", return_value=client):
            self.assertTrue(dc.run("127.0.0.1", "factory-reset")["factory_reset"])
        # Refused during an update or a trial boot: nothing recorded, the reason in error.
        client = self.client()
        client.command.return_value = {
            "status": "not_supported",
            "application": pb.DeviceReply(error=0x103).SerializeToString(),
        }
        with patch.object(conductor, "ControlClient", return_value=client):
            with self.assertRaises(dc.DeviceControlError) as caught:
                dc.run("127.0.0.1", "factory-reset")
        self.assertEqual(
            (caught.exception.status, caught.exception.error), ("not_supported", 0x103)
        )
        self.assertFalse(caught.exception.reply["factory_reset"])

    def test_log_and_update_check_requests_validate_inputs(self):
        self.assertEqual(
            request("esp-log-level", tag="*", level="verbose").esp_log_level.level, "verbose"
        )
        self.assertEqual(request("stm32-log-level", module=0, level="off").stm32_log_level.level, 6)
        self.assertEqual(request("stm32-log-levels").WhichOneof("action"), "stm32_log_levels")
        self.assertEqual(request("check-for-updates").WhichOneof("action"), "check_for_updates")
        for action, kwargs in [
            ("esp-log-level", {"level": "trace"}),
            ("stm32-log-level", {"level": "verbose"}),
            ("stm32-log-level", {"module": 9}),
        ]:
            with self.assertRaises(ValueError):
                request(action, **kwargs)

    def test_media_actions_encode_signed_urls_and_preserve_optional_gain(self):
        operation = "x" * 64
        prefix = "https://player.local:8097/stream.flac?signature=a%2Fb%3D&token="
        url = prefix.ljust(1200, "a")
        kind, body = dc.media_command("play-music", operation=operation, url=url)
        self.assertEqual(kind, conductor.COMMAND_KINDS["application"])
        self.assertGreater(len(body), 128)
        self.assertLessEqual(len(conductor.encode_command(1, 1, kind, body)), 1384)
        music = pb.DeviceCommand.FromString(body)
        self.assertEqual(music.WhichOneof("action"), "play_music")
        self.assertEqual((music.play_music.id, music.play_music.url), (operation, url))

        for gain in (None, 0, 100):
            _, body = dc.media_command("play-announcement", operation=operation, url=url, gain=gain)
            clip = pb.DeviceCommand.FromString(body).play_announcement
            self.assertEqual(clip.HasField("gain"), gain is not None)
            if gain is not None:
                self.assertEqual(clip.gain, gain)
        for action in set(dc.MEDIA_ACTIONS).difference(dc.MEDIA_SUBMIT):
            _, body = dc.media_command(action, operation=operation)
            command = pb.DeviceCommand.FromString(body)
            self.assertEqual(command.WhichOneof("action"), action.replace("-", "_"))
            self.assertEqual(getattr(command, command.WhichOneof("action")), operation)
        for action in dc.MEDIA_ACTIONS:
            with self.assertRaisesRegex(ValueError, "operation ID"):
                request(action)
        with self.assertRaisesRegex(ValueError, "media URL"):
            request("play-announcement", operation=operation)
        with self.assertRaisesRegex(ValueError, "gain"):
            dc.media_command("play-announcement", operation=operation, url=url, gain=101)
        with self.assertRaises(ValueError):
            conductor.encode_command(1, 1, kind, b"x" * (conductor.MAX_APPLICATION_COMMAND + 1))

    def test_media_reply_keeps_frame_count_and_reasons_for_refusal(self):
        client = self.client()
        client.command.return_value = {
            "status": "ok",
            "application": pb.DeviceReply(
                media_status=pb.MediaStatus(state="rendering", position_frames=2**32)
            ).SerializeToString(),
        }
        with patch.object(conductor, "ControlClient", return_value=client):
            result = dc.run("127.0.0.1", "media-status", operation="track")
        self.assertEqual(
            (result["id"], result["state"], result["position_frames"]),
            ("track", "rendering", 2**32),
        )

        for ack, error, status in (
            ("failed", 261, "not_found"),
            ("failed", 259, "conflict"),
            ("failed", 262, "unavailable"),
            ("not_leader", 259, "not_leader"),
            ("ok", 0, "invalid_media_reply"),
        ):
            client = self.client()
            client.command.return_value = {
                "status": ack,
                "application": pb.DeviceReply(error=error).SerializeToString(),
            }
            with patch.object(conductor, "ControlClient", return_value=client):
                with self.assertRaises(dc.DeviceControlError) as failure:
                    dc.run("127.0.0.1", "media-status", operation="track")
            self.assertEqual((failure.exception.status, failure.exception.error), (status, error))
            self.assertEqual(failure.exception.ack_status, ack)
            self.assertEqual(failure.exception.reply["id"], "track")
            client.close.assert_called_once()

    def test_stm32_log_names_match_the_spkr_ids(self):
        self.assertEqual(
            dc.STM32_LOG_MODULES,
            (
                "all",
                "application",
                "audio",
                "comms",
                "boot",
                "diagnostics",
                "dsp",
                "amplifier",
                "uart",
            ),
        )
        self.assertEqual(
            dc.STM32_LOG_LEVELS,
            (
                "trace",
                "debug",
                "info",
                "warning",
                "error",
                "critical",
                "off",
            ),
        )
        for index in range(len(dc.STM32_LOG_MODULES)):
            for level, label in enumerate(dc.STM32_LOG_LEVELS):
                command = request("stm32-log-level", module=index, level=label)
                self.assertEqual(
                    (command.stm32_log_level.module, command.stm32_log_level.level), (index, level)
                )

    def test_check_returns_validated_status_and_surfaces_error(self):
        client = self.client()
        client.command.return_value = {
            "status": "ok",
            "application": pb.DeviceReply(
                update_check=pb.UpdateCheck(status=pb.UPDATE_CHECK_NO_NEW_UPDATE)
            ).SerializeToString(),
        }
        with patch.object(conductor, "ControlClient", return_value=client):
            result = dc.run("127.0.0.1", "check-for-updates", timeout=1)
        self.assertEqual(result["update_check"]["status"], "UPDATE_CHECK_NO_NEW_UPDATE")
        self.assertGreaterEqual(client.command.call_args.kwargs["timeout"], 65)
        client = self.client()
        client.command.return_value = {
            "status": "failed",
            "application": pb.DeviceReply(error=0x107).SerializeToString(),
        }
        with patch.object(conductor, "ControlClient", return_value=client):
            with self.assertRaises(dc.DeviceControlError) as caught:
                dc.run("127.0.0.1", "check-for-updates")
        self.assertEqual(caught.exception.error, 0x107)
        for invalid in (
            pb.DeviceReply(),
            pb.DeviceReply(update_check=pb.UpdateCheck(status=pb.UPDATE_CHECK_UNSPECIFIED)),
        ):
            client = self.client()
            client.command.return_value = {
                "status": "ok",
                "application": invalid.SerializeToString(),
            }
            with patch.object(conductor, "ControlClient", return_value=client):
                with self.assertRaisesRegex(dc.DeviceControlError, "invalid_update_check_reply"):
                    dc.run("127.0.0.1", "check-for-updates")


if __name__ == "__main__":
    unittest.main()


def test_pinned_device_wire_vectors():
    assert dc.command("pairing-off") == (10, bytes.fromhex("08 00"))
    assert dc.command("wifi-clear") == (10, bytes.fromhex("32 00"))
    assert dc.command("factory-reset") == (10, bytes.fromhex("92 01 00"))
    assert dc.media_command("media-status", operation="a_B-1") == (
        10,
        bytes.fromhex("b2 01 05") + b"a_B-1",
    )
    assert dc.media_command("play-announcement", operation="x", url="http://a", gain=0) == (
        10,
        bytes.fromhex("aa 01 0f 0a 01 78 12 08") + b"http://a" + bytes.fromhex("18 00"),
    )

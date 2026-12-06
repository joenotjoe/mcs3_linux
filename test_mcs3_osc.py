import contextlib
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mcs3_evdev import ControlEvent
from mcs3_motion import MotionEncoder
from mcs3_osc import MCS3Event, SysExParser, dispatch_event, main, make_parser, parse_button_map, run_usb


class SysExParserTests(unittest.TestCase):
    def test_parses_fragmented_messages_and_ignores_unrelated_sysex(self):
        parser = SysExParser()
        self.assertEqual(list(parser.feed(b"\xf0\x15")), [])
        self.assertEqual(
            list(parser.feed(b"\x10\x01\x7f\xf7\xf0\x01\x02\x03\xf7")),
            [MCS3Event(group=1, value=127)],
        )

    def test_recovers_after_invalid_frame(self):
        parser = SysExParser()
        events = list(parser.feed(b"\xf0\x15\x10\x01\xf8\xf0\x15\x10\x02\x40\xf7"))
        self.assertEqual(events, [MCS3Event(group=2, value=64)])


class DispatchTests(unittest.TestCase):
    def test_routes_known_groups_and_maps_switch_value_only_when_configured(self):
        messages = []
        send = lambda address, value: messages.append((address, value))
        button_map = parse_button_map("5:12")

        dispatch_event(MCS3Event(0, 5), send, button_map)
        dispatch_event(MCS3Event(1, 63), send, button_map)
        dispatch_event(MCS3Event(2, 100), send, button_map)
        dispatch_event(MCS3Event(0, 6), send, button_map)

        self.assertEqual(
            messages,
            [
                ("/mcs3/raw/0", 5),
                ("/mcs3/button/12", 5),
                ("/mcs3/raw/1", 63),
                ("/mcs3/jog", 63),
                ("/mcs3/raw/2", 100),
                ("/mcs3/shuttle", 100),
                ("/mcs3/raw/0", 6),
            ],
        )

    def test_rejects_duplicate_or_invalid_wire_values(self):
        for text in ("5:1,5:2", "128:1", "1:-1", "1"):
            with self.subTest(text=text), self.assertRaises(Exception):
                parse_button_map(text)


class NativeUSBBridgeTests(unittest.TestCase):
    def test_supercollider_defaults_and_validation(self):
        for arguments, expected_port in (([], 8000), (["--supercollider"], 57120),
                                         (["--supercollider", "--port", "9001"], 9001)):
            with self.subTest(arguments=arguments), patch("mcs3_osc.run_usb", return_value=0) as run:
                self.assertEqual(main(["--transport", "usb", "--monitor", *arguments]), 0)
                self.assertEqual(run.call_args.args[0].port, expected_port)
                self.assertEqual(run.call_args.args[0].shuttle_mode, "rate")
        for arguments in (["--shuttle-rate", "nan"], ["--shuttle-rate", "inf"],
                          ["--shuttle-rate", "0"], ["--shuttle-rate", "-1"],
                          ["--shuttle-rate", "10001"],
                          ["--supercollider", "--transport", "serial", "--device", "x"]):
            with self.subTest(arguments=arguments), contextlib.redirect_stderr(io.StringIO()), \
                    patch("mcs3_osc.USBReader") as reader:
                self.assertEqual(main(["--monitor", *arguments]), 2)
                reader.assert_not_called()

    def test_supercollider_usb_sends_relative_motion_timers_and_cleanup(self):
        now = [0.0]
        motion = MotionEncoder(clock=lambda: now[0], shuttle_ticks=True)
        reader = Mock(path="usb-test")
        reader.name = "Synthetic MCS3"
        reader.initial_state.return_value = [ControlEvent("shuttle", 0)]
        reader.poll.side_effect = [
            [ControlEvent("play", 1), ControlEvent("jog", 3), ControlEvent("shuttle", 2)],
            [], [ControlEvent("jog", -2)], OSError("USB disconnected"),
        ]
        messages = []

        def advance(_):
            now[0] += 0.1

        args = make_parser().parse_args(["--supercollider", "--monitor", "--shuttle-mode", "ticks"])
        with patch("mcs3_osc.USBReader", return_value=reader), \
                patch("mcs3_osc.MotionEncoder", return_value=motion), \
                patch("mcs3_osc.time.sleep", side_effect=advance), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(OSError, "USB disconnected"):
                run_usb(args, lambda address, value: messages.append((address, value)))
        reader.close.assert_called_once()
        jog = [value for address, value in messages if address == "/mcs3/jog"]
        shuttle = [value for address, value in messages if address == "/mcs3/shuttle"]
        self.assertEqual(sum(value[0] for value in jog), 1)
        self.assertTrue(any(value[0] > 0 for value in shuttle))
        self.assertEqual(jog[-1], [0, 0, 0.0])
        self.assertEqual(shuttle[-1], [0, 0, 0.0])
        self.assertIn(("/mcs3/button/play", 1), messages)
        self.assertIn(("/mcs3/button/play", 0), messages)
        for ticks, direction, speed in jog + shuttle:
            self.assertIn(direction, (-1, 0, 1))
            self.assertTrue(math.isfinite(speed) and speed >= 0)
            if ticks:
                self.assertEqual(direction, 1 if ticks > 0 else -1)

    def test_supercollider_default_usb_shuttle_changes_only_and_jog_still_moves(self):
        now = [0.0]
        reader = Mock(path="usb-test")
        reader.name = "Synthetic MCS3"
        reader.initial_state.return_value = [ControlEvent("shuttle", 0)]
        reader.poll.side_effect = [
            [ControlEvent("shuttle", 2), ControlEvent("jog", 3)],
            [], [ControlEvent("shuttle", 2)],
            [ControlEvent("shuttle", -1), ControlEvent("jog", -2)],
            [], [ControlEvent("shuttle", 0)], [],
            [ControlEvent("shuttle", 1)], OSError("USB disconnected"),
        ]
        messages = []

        def advance(_):
            now[0] += 0.1

        def make_motion(**kwargs):
            return MotionEncoder(clock=lambda: now[0], **kwargs)

        args = make_parser().parse_args(["--supercollider", "--monitor"])
        with patch("mcs3_osc.USBReader", return_value=reader), \
                patch("mcs3_osc.MotionEncoder", side_effect=make_motion), \
                patch("mcs3_osc.time.sleep", side_effect=advance), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(OSError, "USB disconnected"):
                run_usb(args, lambda address, value: messages.append((address, value)))
        reader.close.assert_called_once()
        self.assertEqual([value for address, value in messages if address == "/mcs3/shuttle"], [
            [0, 0, 0.0], [0, 1, 40.0], [0, -1, 20.0],
            [0, 0, 0.0], [0, 1, 20.0], [0, 0, 0.0],
        ])
        self.assertEqual([value for address, value in messages if address == "/mcs3/jog"], [
            [3, 1, 30.0], [0, 0, 0.0], [-2, -1, 20.0], [0, 0, 0.0],
        ])

    def test_auto_selects_evdev_when_available_and_usb_otherwise(self):
        cases = (
            ([], [], "usb"),
            ([], ["/dev/input/event9"], "evdev"),
            (["--device", "/dev/input/event9"], [], "evdev"),
            (["--transport", "usb"], ["/dev/input/event9"], "usb"),
            (["--transport", "evdev"], [], "evdev"),
        )
        for arguments, paths, expected in cases:
            with self.subTest(arguments=arguments, paths=paths), \
                    patch("mcs3_osc.discover_devices", return_value=paths), \
                    patch("mcs3_osc.run_evdev", return_value=0) as evdev, \
                    patch("mcs3_osc.run_usb", return_value=0) as usb:
                self.assertEqual(main(["--monitor", *arguments]), 0)
                self.assertEqual(evdev.call_count, int(expected == "evdev"))
                self.assertEqual(usb.call_count, int(expected == "usb"))

    def test_usb_rejects_device_and_legacy_options_before_opening(self):
        for arguments in (
            ["--device", "/dev/bus/usb/001/002"],
            ["--button-map", "5:1"],
            ["--init-hex", "01"],
        ):
            with self.subTest(arguments=arguments), patch("mcs3_osc.USBReader") as reader, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--transport", "usb", "--monitor", *arguments]), 2)
                reader.assert_not_called()

    def test_usb_capture_records_decoded_initial_and_polled_events_and_releases_on_error(self):
        reader = Mock(path="/dev/bus/usb/003/012", name="USBReaderMock")
        reader.name = "Synthetic MCS3"
        reader.initial_state.return_value = [ControlEvent("w1", 1), ControlEvent("shuttle", 0)]
        reader.poll.side_effect = [
            [ControlEvent("play", 1), ControlEvent("jog", -4), ControlEvent("shuttle", -3)],
            RuntimeError("USB disconnected"),
        ]
        reader.close.side_effect = OSError("close failed")
        messages = []
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "usb.jsonl"
            args = make_parser().parse_args(["--transport", "usb", "--monitor", "--capture", str(capture)])
            with patch("mcs3_osc.USBReader", return_value=reader), \
                    patch("mcs3_osc.time.sleep") as sleep, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "USB disconnected"):
                    run_usb(args, lambda address, value: messages.append((address, value)))
            sleep.assert_called_once_with(0.01)
            records = [json.loads(line) for line in capture.read_text().splitlines()]
        reader.close.assert_called_once()
        self.assertEqual(records[0]["transport"], "usb")
        self.assertEqual(records[0]["capture_mode"], "decoded_controls")
        self.assertEqual(records[0]["vendor"], "0760")
        self.assertEqual([record["source"] for record in records[1:]], ["initial", "initial", "poll", "poll", "poll"])
        self.assertEqual([record["value"] for record in records[1:]], [1, 0, 1, -4, -3])
        self.assertTrue(all(record["transport"] == "usb" for record in records))
        self.assertEqual(messages, [
            ("/mcs3/button/w1", 1), ("/mcs3/shuttle", 0),
            ("/mcs3/button/play", 1), ("/mcs3/jog", -4), ("/mcs3/shuttle", -3),
            ("/mcs3/button/play", 0), ("/mcs3/button/w1", 0), ("/mcs3/shuttle", 0),
        ])

    def test_usb_capture_never_overwrites_existing_file(self):
        reader = Mock(path="usb-test")
        reader.name = "Synthetic MCS3"
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "existing.jsonl"
            capture.write_text("previous capture\n")
            args = make_parser().parse_args(["--monitor", "--capture", str(capture)])
            with patch("mcs3_osc.USBReader", return_value=reader):
                with self.assertRaises(FileExistsError):
                    run_usb(args, lambda *_: None)
            self.assertEqual(capture.read_text(), "previous capture\n")
        reader.close.assert_called_once()
        reader.poll.assert_not_called()

    def test_list_reports_usb_device_without_opening_it(self):
        output = io.StringIO()
        with patch("mcs3_osc.discover_devices", return_value=[]), \
                patch("mcs3_probe.inventory", return_value=[
                    {"busnum": "3", "devnum": "12", "port": "3-2", "product": "MCS3 USB"}
                ]) as inventory, patch("mcs3_osc.USBReader") as reader, contextlib.redirect_stdout(output):
            self.assertEqual(main(["--list"]), 0)
        inventory.assert_called_once_with(vid="0760", pid="0001")
        reader.assert_not_called()
        self.assertIn("usb 0760:0001 bus 3 device 12 port 3-2", output.getvalue())


if __name__ == "__main__":
    unittest.main()

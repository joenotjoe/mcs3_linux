import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mcs3_evdev import (
    BUTTONS, ControlEvent, EvdevReader, decode_event, discover_devices, select_device,
)
from mcs3_motion import MotionEncoder
from mcs3_osc import main, make_parser, run_evdev


class DecoderTests(unittest.TestCase):
    def test_transport_buttons_preserve_press_release_and_repeat(self):
        for code, name in ((0x10A, "play"), (0x109, "stop"), (0x10B, "record"),
                           (0x10F, "rewind"), (0x108, "fast_forward")):
            for value in (0, 1, 2):
                with self.subTest(name=name, value=value):
                    event = decode_event(1, code, value)
                    self.assertEqual(event, ControlEvent(name, value))
                    self.assertEqual(event.address, f"/mcs3/button/{name}")

    def test_all_22_controls_have_distinct_names(self):
        self.assertEqual(set(BUTTONS.values()), {
            "f1", "f2", "f3", "f4", "f5", "f6", "w1", "w2", "w3", "w4", "w5", "w6", "w7",
            "left", "right", "up", "down", "rewind", "fast_forward", "stop", "play", "record",
        })
        self.assertEqual(len(BUTTONS), 22)

    def test_signed_jog_and_both_shuttle_axis_codes(self):
        self.assertEqual(decode_event(2, 7, -3), ControlEvent("jog", -3))
        for axis in (6, 0x1C):
            for value in (-12, 0, 12):
                self.assertEqual(decode_event(3, axis, value), ControlEvent("shuttle", value))

    def test_ignores_unknown_codes_and_stops_on_lost_events(self):
        for event in ((0, 0, 0), (1, 0x10C, 1), (1, 0x10A, 9), (2, 8, 1), (3, 0, 1)):
            self.assertIsNone(decode_event(*event))
        with self.assertRaisesRegex(RuntimeError, "overflow"):
            decode_event(0, 3, 0)


class DiscoveryTests(unittest.TestCase):
    def test_timed_event_stream_yields_idle_and_propagates_disconnect(self):
        from unittest.mock import Mock
        reader = object.__new__(EvdevReader)
        event = SimpleNamespace(type=2, code=7, value=1)
        reader.device = Mock(fd=42)
        reader.device.read.side_effect = [[event], OSError("unplugged")]
        ready = [([], [], []), ([42], [], []), ([42], [], [])]
        with patch("mcs3_evdev.select.select", side_effect=ready) as select:
            events = reader.events(timeout=0.01)
            self.assertIsNone(next(events))
            self.assertIs(next(events), event)
            with self.assertRaisesRegex(OSError, "unplugged"):
                next(events)
            select.assert_called_with([42], [], [], 0.01)

    def test_only_usb_mcs3_is_selected_even_with_unreadable_input_nodes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, bus, vendor, product in (("event1", "0003", "0760", "0001"),
                                               ("event2", "0003", "3434", "0810"),
                                               ("event3", "0006", "0760", "0001")):
                ids = root / name / "device" / "id"
                ids.mkdir(parents=True)
                for key, value in (("bustype", bus), ("vendor", vendor), ("product", product)):
                    (ids / key).write_text(value + "\n")
            (root / "event4").mkdir()  # incomplete/disconnecting device
            self.assertEqual(discover_devices(root), ["/dev/input/event1"])

    def test_missing_and_ambiguous_devices_are_actionable(self):
        with patch("mcs3_evdev.discover_devices", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "mcs3_probe.py"):
                select_device(None)
        with patch("mcs3_evdev.discover_devices", return_value=["a", "b"]):
            with self.assertRaisesRegex(RuntimeError, "Multiple"):
                select_device(None)

    def test_explicit_wrong_device_is_closed_before_reading(self):
        from unittest.mock import Mock
        device = Mock()
        device.info = SimpleNamespace(bustype=3, vendor=0x3434, product=0x0810)
        with patch.dict("sys.modules", {"evdev": SimpleNamespace(InputDevice=lambda path: device)}):
            with self.assertRaisesRegex(RuntimeError, "not an MCS3"):
                EvdevReader("/dev/input/event99")
        device.close.assert_called_once()
        device.read.assert_not_called()


class BridgeTests(unittest.TestCase):
    def test_supercollider_default_shuttle_is_quiet_during_idle_and_releases_on_disconnect(self):
        now = [0.0]
        motion = MotionEncoder(clock=lambda: now[0])
        reader = Mock(path="synthetic-evdev")
        reader.device.name = "Synthetic MCS3"
        reader.initial_state.return_value = [ControlEvent("shuttle", 0)]

        def events(timeout):
            for kind, code, value in ((1, 0x10A, 1), (2, 7, -2), (3, 6, 2)):
                yield SimpleNamespace(type=kind, code=code, value=value)
            now[0] = 0.1
            yield None
            now[0] = 0.2
            yield None
            now[0] = 0.3
            raise OSError("unplugged")

        reader.events.side_effect = events
        messages = []
        args = make_parser().parse_args(["--monitor", "--supercollider"])
        with patch("mcs3_osc.EvdevReader", return_value=reader), \
                patch("mcs3_osc.MotionEncoder", return_value=motion), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(OSError, "unplugged"):
                run_evdev(args, lambda address, value: messages.append((address, value)))

        reader.events.assert_called_once_with(timeout=0.01)
        reader.close.assert_called_once()
        self.assertEqual(messages, [
            ("/mcs3/shuttle", [0, 0, 0.0]),
            ("/mcs3/button/play", 1),
            ("/mcs3/jog", [-2, -1, 20.0]),
            ("/mcs3/shuttle", [0, 1, 40.0]),
            ("/mcs3/jog", [0, 0, 0.0]),
            ("/mcs3/button/play", 0),
            ("/mcs3/shuttle", [0, 0, 0.0]),
        ])

    def test_raw_capture_and_state_release_on_unplug(self):
        class FakeReader:
            path = "/dev/input/event99"
            device = SimpleNamespace(name="Synthetic MCS3")
            closed = False

            def initial_state(self):
                return iter([ControlEvent("shuttle", 0)])

            def events(self):
                for kind, code, value in ((1, 0x10A, 1), (2, 7, -2), (3, 6, 5)):
                    yield SimpleNamespace(type=kind, code=code, value=value, timestamp=lambda: 1.0)
                raise OSError("unplugged")

            def close(self):
                self.closed = True
                raise OSError("close failed")  # Releases must still be sent.

        reader = FakeReader()
        messages = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            args = make_parser().parse_args(["--monitor", "--capture", str(path)])
            with patch("mcs3_osc.EvdevReader", return_value=reader), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(OSError, "unplugged"):
                    run_evdev(args, lambda address, value: messages.append((address, value)))
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(records[0]["vendor"], "0760")
            self.assertEqual([record["value"] for record in records[1:]], [1, -2, 5])
        self.assertTrue(reader.closed)
        self.assertEqual(messages, [
            ("/mcs3/shuttle", 0), ("/mcs3/button/play", 1), ("/mcs3/jog", -2),
            ("/mcs3/shuttle", 5), ("/mcs3/button/play", 0), ("/mcs3/shuttle", 0),
        ])

    def test_native_is_default_and_incompatible_legacy_options_fail(self):
        self.assertEqual(make_parser().parse_args([]).transport, "auto")
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (["--init-hex", "01"], ["--button-map", "5:1"],
                         ["--transport", "serial"], ["--port", "0"],
                         ["--transport", "hidraw", "--device", "x", "--capture", "x"]):
                self.assertEqual(main(args), 2)


if __name__ == "__main__":
    unittest.main()

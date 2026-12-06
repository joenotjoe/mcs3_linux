import errno
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from mcs3_evdev import ControlEvent
from mcs3_usb import USBDecoder, USBReader, _acquire_lock, signed7


class FakeDevice:
    idVendor, idProduct = 0x0760, 0x0001
    bus, address = 3, 5

    def __init__(self):
        self.registers = {register: 0 for register in range(0x44, 0x4A)}
        self.calls = []
        self.failure_register = None
        self.failure = OSError("synthetic transfer failure")
        self.short_register = None

    def ctrl_transfer(self, request_type, request, value, index, length, *, timeout):
        self.calls.append((request_type, request, value, index, length, timeout))
        if value == self.failure_register:
            raise self.failure
        result = bytes([0, self.registers[value], 0, 0, 0, 0, 0, 0])
        return result[:2] if value == self.short_register else result


class DecoderTests(unittest.TestCase):
    def test_all_buttons_press_release_and_ignore_unused_bits(self):
        decoder = USBDecoder()
        presses = decoder.buttons((255, 255, 255))
        self.assertEqual(len(presses), 22)
        self.assertEqual({event.control for event in presses}, {
            "w1", "w2", "w3", "w4", "w5", "w6", "w7",
            "f1", "f2", "f3", "f4", "f5", "f6", "left", "right", "up", "down",
            "play", "stop", "record", "rewind", "fast_forward",
        })
        self.assertTrue(all(event.value == 1 for event in presses))
        self.assertEqual(decoder.buttons((255, 239, 127)), [])
        self.assertEqual(decoder.buttons((0, 16, 128)),
                         [ControlEvent(event.control, 0) for event in presses])

    def test_jog_baseline_rollover_and_zero_are_preserved(self):
        decoder = USBDecoder()
        self.assertEqual(decoder.jog(126), [])
        for position, delta in ((127, 1), (0, 1), (1, 1), (0, -1), (127, -1), (126, -1)):
            self.assertEqual(decoder.jog(position), [ControlEvent("jog", delta)])
        self.assertEqual(decoder.jog(126), [])
        self.assertEqual(decoder.jog(0xFE), [])  # High bit does not change seven-bit position.

    def test_signed_shuttle_and_duplicate_suppression(self):
        decoder = USBDecoder()
        for raw, expected in ((0, 0), (63, 63), (64, -64), (127, -1), (0, 0)):
            self.assertEqual(signed7(raw), expected)
            self.assertEqual(decoder.shuttle(raw), [ControlEvent("shuttle", expected)])
        self.assertEqual(decoder.shuttle(128), [])


class USBReaderTests(unittest.TestCase):
    def setUp(self):
        self.device = FakeDevice()
        self.reader = USBReader(self.device)

    def test_initial_snapshot_reports_held_controls_without_jog_jump(self):
        self.device.registers.update({0x48: 4, 0x46: 127, 0x45: 99})
        self.assertEqual(self.reader.initial_state(), [ControlEvent("play", 1), ControlEvent("shuttle", -1)])
        self.assertEqual([call[2] for call in self.device.calls], [0x44, 0x47, 0x48, 0x49, 0x46, 0x45])
        self.assertTrue(all(call[:2] == (0xC2, 0x02) and call[3:] == (0, 8, 250)
                            for call in self.device.calls))
        self.assertEqual(self.reader.path, "/dev/bus/usb/003/005")
        self.assertEqual(self.reader.last_registers, {0x44: 0, 0x47: 0, 0x48: 4, 0x49: 0,
                                                      0x46: 127, 0x45: 99})
        self.device.registers.update({0x44: 2, 0x45: 100})
        self.assertEqual(self.reader.poll(), [ControlEvent("jog", 1)])
        self.assertEqual(self.reader.last_registers, {0x44: 2, 0x45: 100})

    def test_status_reads_only_changed_groups_in_protocol_order(self):
        self.reader.initial_state()
        self.device.calls.clear()
        self.device.registers[0x44] = 0x80  # Unknown bits are ignored.
        self.assertEqual(self.reader.poll(), [])
        self.assertEqual([call[2] for call in self.device.calls], [0x44])
        self.device.calls.clear()
        self.device.registers.update({0x44: 7, 0x48: 4, 0x46: 126, 0x45: 127})
        self.assertEqual(self.reader.poll(), [ControlEvent("play", 1), ControlEvent("shuttle", -2),
                                              ControlEvent("jog", -1)])
        self.assertEqual([call[2] for call in self.device.calls], [0x44, 0x47, 0x48, 0x49, 0x46, 0x45])
        self.device.calls.clear()
        self.device.registers[0x44] = 4
        self.assertEqual(self.reader.poll(), [])
        self.assertEqual([call[2] for call in self.device.calls], [0x44, 0x46])

    def test_partial_response_does_not_commit_button_or_axis_changes(self):
        self.reader.initial_state()
        self.device.registers.update({0x44: 7, 0x48: 4, 0x46: 12, 0x45: 1})
        self.device.short_register = 0x45
        with self.assertRaisesRegex(RuntimeError, "returned 2 bytes; expected 8"):
            self.reader.poll()
        self.assertEqual(self.reader.decoder.button_bits, (0, 0, 0))
        self.assertEqual(self.reader.decoder.shuttle_position, 0)
        self.assertEqual(self.reader.decoder.jog_position, 0)
        self.device.short_register = None
        self.assertEqual(self.reader.poll(), [ControlEvent("play", 1), ControlEvent("shuttle", 12),
                                              ControlEvent("jog", 1)])

    def test_read_failure_preserves_state_and_errors_are_actionable(self):
        for error, expected in ((PermissionError(errno.EACCES, "denied"), "70-mcs3.rules"),
                                (OSError(errno.ENODEV, "gone"), "disconnected"),
                                (OSError(errno.ETIMEDOUT, "timeout"), "operation failed")):
            with self.subTest(error=error):
                self.device.failure_register = 0x45
                self.device.failure = error
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.reader.initial_state()
                self.assertIsNone(self.reader.decoder.jog_position)
                self.assertIsNone(self.reader.decoder.shuttle_position)

    def test_close_is_idempotent_and_no_reads_follow_close(self):
        dispose = Mock()
        reader = USBReader(self.device, dispose=dispose)
        reader.close()
        reader.close()
        dispose.assert_called_once_with(self.device)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            reader.poll()
        self.assertEqual(self.device.calls, [])

    def test_wrong_device_rejected_without_usb_transaction(self):
        self.device.idVendor = 0x1234
        with self.assertRaisesRegex(RuntimeError, "not an MCS3"):
            USBReader(self.device)
        self.assertEqual(self.device.calls, [])

    def test_discovery_filters_exact_id_and_rejects_missing_or_multiple_devices(self):
        package, core, util = ModuleType("usb"), ModuleType("usb.core"), ModuleType("usb.util")
        package.core, package.util = core, util
        core.find = Mock(return_value=[self.device])
        util.dispose_resources = Mock()
        with patch.dict(sys.modules, {"usb": package, "usb.core": core, "usb.util": util}), \
                patch("mcs3_usb._acquire_lock", return_value=None) as lock:
            reader = USBReader()
            core.find.assert_called_once_with(find_all=True, idVendor=0x0760, idProduct=0x0001)
            lock.assert_called_once_with(self.device)
            reader.close()
            util.dispose_resources.assert_called_once_with(self.device)
            core.find.return_value = []
            with self.assertRaisesRegex(RuntimeError, "No MCS3"):
                USBReader()
            core.find.return_value = [self.device, FakeDevice()]
            with self.assertRaisesRegex(RuntimeError, "Multiple MCS3"):
                USBReader()

    def test_process_lock_rejects_second_reader_and_releases_even_if_dispose_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / "mcs3.lock"
            with patch("mcs3_usb._lock_path", return_value=lock_path):
                fd = _acquire_lock(self.device)
                self.assertEqual(lock_path.stat().st_mode & 0o777, 0o600)
                with self.assertRaisesRegex(RuntimeError, "already in use"):
                    _acquire_lock(self.device)
                dispose = Mock(side_effect=OSError("synthetic dispose failure"))
                reader = USBReader(self.device, dispose=dispose)
                reader._lock_fd = fd
                with self.assertRaisesRegex(OSError, "dispose failure"):
                    reader.close()
                reopened = _acquire_lock(self.device)
                os.close(reopened)


if __name__ == "__main__":
    unittest.main()

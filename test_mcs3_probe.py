"""Read-only discovery tests using a miniature sysfs tree."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import mcs3_probe as probe


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.usb = self.root / "bus/usb/devices"
        self.usb.mkdir(parents=True)

    def write(self, directory, **values):
        directory.mkdir(parents=True, exist_ok=True)
        for key, value in values.items():
            (directory / key).write_text(value + "\n")

    def device(self, name="1-2", vid="0760", pid="0001", **values):
        directory = self.root / "devices" / "usb1" / name
        self.write(directory, idVendor=vid, idProduct=pid, **values)
        (self.usb / name).symlink_to(directory, target_is_directory=True)
        return directory

    def node(self, physical, kind, name, major_minor):
        directory = physical / kind / name
        self.write(directory, dev=major_minor)
        class_dir = self.root / "class" / kind
        class_dir.mkdir(parents=True, exist_ok=True)
        (class_dir / name).symlink_to(directory, target_is_directory=True)
        return directory

    def test_discovers_interfaces_endpoints_drivers_and_only_owned_nodes(self):
        device = self.device(manufacturer="JLCooper Electronics", product="MCS3 USB")
        interface = device / "1-2:1.0"
        self.write(interface, bInterfaceNumber="00", bInterfaceClass="03")
        (self.usb / interface.name).symlink_to(interface, target_is_directory=True)
        (interface / "driver").symlink_to(self.root / "bus/usb/drivers/usbhid")
        self.write(interface / "ep_81", bEndpointAddress="81", direction="in", type="Interrupt")
        for kind, name, dev in (("hidraw", "hidraw2", "240:2"),
                                ("input", "event8", "13:72"),
                                ("tty", "ttyACM0", "166:0"),
                                ("sound", "controlC1", "116:8")):
            self.node(interface, kind, name, dev)
        unrelated = self.device("1-20", "1234", "5678", product="Other device")
        self.node(unrelated, "input", "event9", "13:73")
        # Non-node input directories and broken symlinks must be ignored.
        (self.root / "class/input/input8").symlink_to(interface, target_is_directory=True)
        (self.usb / "1-3").symlink_to(self.root / "missing")
        devices = probe.inventory(self.root)
        self.assertEqual(len(devices), 2)
        found = devices[0]
        self.assertTrue(found["likely_mcs3"])
        self.assertEqual({node["path"] for node in found["nodes"]}, {
            "/dev/hidraw2", "/dev/input/event8", "/dev/ttyACM0", "/dev/snd/controlC1"})
        detail, = found["interfaces"]
        self.assertEqual(detail["driver"], "usbhid")
        self.assertEqual(detail["bInterfaceClass"], "03")
        self.assertEqual(detail["endpoints"][0]["bEndpointAddress"], "81")
        self.assertEqual(set(detail["nodes"]), {node["path"] for node in found["nodes"]})
        self.assertFalse(devices[1]["likely_mcs3"])

    def test_known_id_string_matching_and_explicit_filters(self):
        self.device()  # Documented ID works without readable product strings.
        self.device("1-3", "1234", "0002", manufacturer="JL Cooper", product="Controller")
        self.device("1-4", "5678", "0003", product="MCS-3 USB")
        self.assertTrue(all(item["likely_mcs3"] for item in probe.inventory(self.root)))
        found = probe.inventory(self.root, vid="1234", pid="0002")
        self.assertEqual([item["port"] for item in found], ["1-3"])
        self.assertEqual(probe.inventory(self.root, vid="1234", pid="0003"), [])

    def test_nodes_belong_to_nearest_device_not_parent_hub_and_use_devname(self):
        hub = self.root / "devices/usb1"
        self.write(hub, idVendor="1d6b", idProduct="0002")
        (self.usb / "usb1").symlink_to(hub, target_is_directory=True)
        root_interface = hub / "1-0:1.0"
        self.write(root_interface, bInterfaceClass="09")
        (self.usb / root_interface.name).symlink_to(root_interface, target_is_directory=True)
        device = self.device()
        node = self.node(device, "sound", "midi1", "14:18")
        self.write(node, uevent="MAJOR=14\nMINOR=18\nDEVNAME=midi1")
        devices = {item["port"]: item for item in probe.inventory(self.root)}
        self.assertEqual(devices["usb1"]["nodes"], [])
        self.assertEqual(devices["usb1"]["interfaces"][0]["name"], "1-0:1.0")
        self.assertEqual(devices["1-2"]["nodes"][0]["path"], "/dev/midi1")

    def test_watch_diff_reports_removal_addition_and_driver_changes(self):
        self.device()
        before = probe.inventory(self.root)
        self.assertEqual(probe.changes(before, before), [])
        self.device("1-3", "1234", "0002")
        after = probe.inventory(self.root)
        self.assertEqual([event["event"] for event in probe.changes(before, after)], ["added"])
        modified = [dict(after[0], driver="new-driver"), after[1]]
        self.assertEqual([event["event"] for event in probe.changes(after, modified)], ["changed"])
        self.assertEqual([event["event"] for event in probe.changes(after, [])], ["removed", "removed"])

    def test_json_cli_and_missing_sysfs(self):
        self.device()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = probe.main(["--sysfs", str(self.root), "--json", "--vid", "0x760"])
        self.assertEqual(result, 0)
        record = json.loads(output.getvalue())
        self.assertEqual(record["event"], "snapshot")
        self.assertEqual(record["devices"][0]["vid"], "0760")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            probe.inventory(self.root / "missing")

    def test_invalid_watch_duration_and_ids_are_rejected(self):
        for value in ("nan", "inf", "-1", "0", "not-a-number"):
            with self.subTest(duration=value), self.assertRaises(probe.argparse.ArgumentTypeError):
                probe.duration(value)
        for value in ("10000", "not-an-id", "", "-1"):
            with self.subTest(vid=value), self.assertRaises(probe.argparse.ArgumentTypeError):
                probe.hex_id(value)


if __name__ == "__main__":
    unittest.main()

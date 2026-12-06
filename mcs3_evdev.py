"""Linux input support for the JLCooper MCS3 USB (0760:0001).

Device ID, button assignments and axis codes are documented by Kdenlive's
src/lib/external/media_ctrl/mediactrl.c (Kino mediactrl lineage).
These mappings still require a live check against the attached controller.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import select

VENDOR_ID = 0x0760
PRODUCT_ID = 0x0001
EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3
SYN_DROPPED = 3
REL_DIAL = 0x07
SHUTTLE_AXES = (0x06, 0x1C)  # ABS_THROTTLE and the legacy MCS3 axis

BUTTONS = {
    0x107: "f1", 0x101: "f2", 0x105: "f3", 0x102: "f4",
    0x103: "f5", 0x104: "f6", 0x10D: "w1", 0x10E: "w2",
    0x100: "w3", 0x106: "w4", 0x110: "w5", 0x111: "w6",
    0x115: "w7", 0x116: "left", 0x113: "right", 0x114: "up",
    0x112: "down", 0x10F: "rewind", 0x108: "fast_forward",
    0x109: "stop", 0x10A: "play", 0x10B: "record",
}


@dataclass(frozen=True)
class ControlEvent:
    control: str
    value: int

    @property
    def address(self) -> str:
        if self.control in ("jog", "shuttle"):
            return f"/mcs3/{self.control}"
        return f"/mcs3/button/{self.control}"


def decode_event(event_type: int, code: int, value: int) -> ControlEvent | None:
    """Translate evdev values, preserving signed axes and 0/1/2 key states."""
    if event_type == EV_SYN and code == SYN_DROPPED:
        # Stop instead of forwarding stale button/shuttle state after overflow.
        raise RuntimeError("Linux input buffer overflowed; restart the bridge to resynchronize")
    if event_type == EV_KEY and code in BUTTONS and value in (0, 1, 2):
        return ControlEvent(BUTTONS[code], value)
    if event_type == EV_REL and code == REL_DIAL:
        return ControlEvent("jog", value)
    if event_type == EV_ABS and code in SHUTTLE_AXES:
        return ControlEvent("shuttle", value)
    return None


def discover_devices(sysfs: Path = Path("/sys/class/input")) -> list[str]:
    """Find matching evdev nodes through sysfs without opening other inputs."""
    paths = []
    for entry in sorted(sysfs.glob("event*")):
        try:
            ids = entry / "device" / "id"
            vendor = int((ids / "vendor").read_text().strip(), 16)
            product = int((ids / "product").read_text().strip(), 16)
            bus = int((ids / "bustype").read_text().strip(), 16)
        except (OSError, ValueError):
            continue
        if (bus, vendor, product) == (3, VENDOR_ID, PRODUCT_ID):
            paths.append(f"/dev/input/{entry.name}")
    return paths


def select_device(path: str | None) -> str:
    if path:
        return path
    paths = discover_devices()
    if not paths:
        raise RuntimeError(
            "No MCS3 USB input device (0760:0001) found. "
            "Run python3 mcs3_probe.py; if USB detects it without an input node, "
            "save that output so we can inspect its interface."
        )
    if len(paths) != 1:
        raise RuntimeError("Multiple MCS3 input nodes found; select --device from: " + ", ".join(paths))
    return paths[0]


class EvdevReader:
    def __init__(self, path: str | None = None) -> None:
        path = select_device(path)
        try:
            from evdev import InputDevice
        except ImportError as exc:
            raise RuntimeError("evdev transport requires evdev; install requirements.txt in a venv") from exc
        try:
            device = InputDevice(path)
        except PermissionError as exc:
            raise RuntimeError(
                f"Cannot read {path}; install 70-mcs3.rules as described in README.md and reconnect"
            ) from exc
        try:
            if (device.info.bustype, device.info.vendor, device.info.product) != (3, VENDOR_ID, PRODUCT_ID):
                raise RuntimeError(f"{path} is not an MCS3 USB (0760:0001)")
        except BaseException:
            device.close()
            raise
        self.device = device
        self.path = path

    def events(self, timeout: float | None = None):
        """Yield events; with a timeout, yield None on idle for motion timers."""
        if timeout is None:
            yield from self.device.read_loop()
            return
        if timeout <= 0:
            raise ValueError("event timeout must be positive")
        while True:
            ready, _, _ = select.select([self.device.fd], [], [], timeout)
            if not ready:
                yield None
                continue
            try:
                yield from self.device.read()
            except BlockingIOError:
                yield None

    def initial_state(self):
        """Include held buttons and shuttle position when the reader starts."""
        for code in self.device.active_keys():
            event = decode_event(EV_KEY, code, 1)
            if event is not None:
                yield event
        axes = self.device.capabilities(absinfo=False).get(EV_ABS, [])
        for axis in SHUTTLE_AXES:
            if axis in axes:
                yield ControlEvent("shuttle", self.device.absinfo(axis).value)
                break

    def close(self) -> None:
        self.device.close()

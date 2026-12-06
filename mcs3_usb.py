"""Read MCS3 USB registers using the vendor IN protocol from its Mac driver.

Only 0760:0001 is selected. No configuration changes, driver detachments,
output reports, or vendor writes are performed. See README protocol evidence.
"""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path
import stat
from collections.abc import Callable, Sequence

from mcs3_evdev import BUTTONS, PRODUCT_ID, VENDOR_ID, ControlEvent

STATUS = 0x44
JOG = 0x45
SHUTTLE = 0x46
BUTTON_REGISTERS = (0x47, 0x48, 0x49)
BUTTON_MASKS = (0xFF, 0xEF, 0x7F)


def signed7(value: int) -> int:
    """Interpret the low seven bits as a signed value (-64 through 63)."""
    value &= 0x7F
    return value - 0x80 if value & 0x40 else value


class USBDecoder:
    """Pure register-to-control state machine; it never accesses hardware."""

    def __init__(self) -> None:
        self.button_bits = (0, 0, 0)
        self.jog_position: int | None = None
        self.shuttle_position: int | None = None

    def buttons(self, values: Sequence[int]) -> list[ControlEvent]:
        if len(values) != 3:
            raise ValueError("expected three MCS3 button register values")
        current = tuple(value & mask for value, mask in zip(values, BUTTON_MASKS))
        events = []
        for group, (before, after) in enumerate(zip(self.button_bits, current)):
            changed = before ^ after
            for bit in range(8):
                if changed & (1 << bit):
                    name = BUTTONS[0x100 + group * 8 + bit]
                    events.append(ControlEvent(name, int(bool(after & (1 << bit)))))
        self.button_bits = current
        return events

    def shuttle(self, raw: int) -> list[ControlEvent]:
        value = signed7(raw)
        if value == self.shuttle_position:
            return []
        self.shuttle_position = value
        return [ControlEvent("shuttle", value)]

    def jog(self, raw: int) -> list[ControlEvent]:
        position = raw & 0x7F
        previous = self.jog_position
        self.jog_position = position  # Zero is a valid counter position too.
        if previous is None:
            return []
        delta = signed7(position - previous)
        return [ControlEvent("jog", delta)] if delta else []

    def initialize(self, buttons: Sequence[int], shuttle: int, jog: int) -> list[ControlEvent]:
        # Startup reports current held controls, without inventing a jog movement.
        self.button_bits = (0, 0, 0)
        self.shuttle_position = None
        self.jog_position = jog & 0x7F
        return self.buttons(buttons) + self.shuttle(shuttle)


def device_path(device) -> str:
    bus, address = getattr(device, "bus", None), getattr(device, "address", None)
    if bus is None or address is None:
        return "USB 0760:0001"
    return f"/dev/bus/usb/{bus:03d}/{address:03d}"


def usb_error(exc: Exception, path: str) -> RuntimeError:
    code = getattr(exc, "errno", None)
    backend_code = getattr(exc, "backend_error_code", None)
    if isinstance(exc, PermissionError) or code in (errno.EACCES, errno.EPERM) or backend_code == -3:
        return RuntimeError(
            f"Cannot read {path}: USB access denied. Install 70-mcs3.rules as "
            "described in README.md and reconnect the controller."
        )
    if code == errno.ENODEV or backend_code == -4:
        return RuntimeError(f"MCS3 disconnected from {path}; reconnect the controller")
    return RuntimeError(f"MCS3 USB operation failed on {path}: {exc}")


def _lock_path(device) -> Path:
    runtime = Path("/run/user") / str(os.getuid())
    try:
        info = runtime.stat()
        usable = stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
    except OSError:
        usable = False
    if not usable:
        runtime = Path.home() / ".cache" / "mcs3"
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    return runtime / f"mcs3-{device.bus}-{device.address}.lock"


def _acquire_lock(device) -> int:
    """Status reads consume flags, so cooperating processes must not race."""
    path = _lock_path(device)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, 0o600)
    except BlockingIOError as exc:
        os.close(fd)
        raise RuntimeError("MCS3 USB is already in use; close the other MCS3 tester or OSC bridge first") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


class USBReader:
    """Poll one MCS3; device/dispose injection keeps decoder tests hardware-free."""

    def __init__(self, device=None, *, timeout_ms: int = 250,
                 dispose: Callable | None = None) -> None:
        if timeout_ms <= 0:
            raise ValueError("USB timeout must be positive")
        real_device = device is None
        if device is None:
            try:
                import usb.core
                import usb.util
            except ImportError as exc:
                raise RuntimeError(
                    "Direct USB reading requires PyUSB; install requirements.txt in a venv"
                ) from exc
            try:
                devices = list(usb.core.find(find_all=True, idVendor=VENDOR_ID, idProduct=PRODUCT_ID))
            except Exception as exc:
                raise usb_error(exc, "0760:0001") from exc
            if not devices:
                raise RuntimeError("No MCS3 USB device (0760:0001) found; run python3 mcs3_probe.py")
            if len(devices) != 1:
                paths = ", ".join(device_path(item) for item in devices)
                raise RuntimeError(f"Multiple MCS3 USB devices found ({paths}); connect one at a time")
            device = devices[0]
            dispose = usb.util.dispose_resources
        if (device.idVendor, device.idProduct) != (VENDOR_ID, PRODUCT_ID):
            raise RuntimeError("Selected USB device is not an MCS3 (0760:0001)")
        self.device = device
        self.path = device_path(device)
        self.name = "JLCooper MCS3 USB"
        self.decoder = USBDecoder()
        self.last_registers: dict[int, int] = {}
        self.timeout_ms = timeout_ms
        self._dispose = dispose
        self._closed = False
        self._lock_fd = _acquire_lock(device) if real_device else None

    def _read_register(self, register: int) -> int:
        if self._closed:
            raise RuntimeError("MCS3 USB reader is closed")
        try:
            data = self.device.ctrl_transfer(0xC2, 0x02, register, 0, 8, timeout=self.timeout_ms)
        except OSError as exc:
            raise usb_error(exc, self.path) from exc
        if len(data) != 8:
            raise RuntimeError(
                f"MCS3 register 0x{register:02x} returned {len(data)} bytes; expected 8"
            )
        value = int(data[1])
        self.last_registers[register] = value
        return value

    def initial_state(self) -> list[ControlEvent]:
        self.last_registers = {}
        self._read_register(STATUS)
        buttons = [self._read_register(register) for register in BUTTON_REGISTERS]
        shuttle = self._read_register(SHUTTLE)
        jog = self._read_register(JOG)
        # Commit only after every read succeeds, so a partial snapshot is discarded.
        return self.decoder.initialize(buttons, shuttle, jog)

    def poll(self) -> list[ControlEvent]:
        self.last_registers = {}
        status = self._read_register(STATUS)
        buttons = ([self._read_register(register) for register in BUTTON_REGISTERS]
                   if status & 1 else None)
        shuttle = self._read_register(SHUTTLE) if status & 4 else None
        jog = self._read_register(JOG) if status & 2 else None
        events = []
        # Keep decoder state unchanged when any transaction in this poll fails.
        if buttons is not None:
            events.extend(self.decoder.buttons(buttons))
        if shuttle is not None:
            events.extend(self.decoder.shuttle(shuttle))
        if jog is not None:
            events.extend(self.decoder.jog(jog))
        return events

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._dispose is not None:
                self._dispose(self.device)
        finally:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

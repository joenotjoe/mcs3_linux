#!/usr/bin/env python3
"""Monitor JLCooper MCS3 controls through native USB or evdev, or forward them to OSC."""

from __future__ import annotations

import argparse
import json
import math
import os
import select
import sys
import time
from functools import partial
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from mcs3_evdev import ControlEvent, EvdevReader, decode_event, discover_devices
from mcs3_usb import USBReader
from mcs3_motion import MotionEncoder, OSCValue


@dataclass(frozen=True)
class MCS3Event:
    group: int
    value: int


class SysExParser:
    """Incrementally parse F0 15 10 <group> <value> F7 messages."""

    _PREFIX = (0x15, 0x10)

    def __init__(self) -> None:
        self._message: list[int] | None = None

    def feed(self, data: bytes) -> Iterator[MCS3Event]:
        for byte in data:
            if byte == 0xF0:
                self._message = [byte]
                continue
            if self._message is None:
                continue

            self._message.append(byte)
            if byte == 0xF7:
                message = self._message
                self._message = None
                if (
                    len(message) == 6
                    and tuple(message[1:3]) == self._PREFIX
                    and message[3] <= 0x7F
                    and message[4] <= 0x7F
                ):
                    yield MCS3Event(group=message[3], value=message[4])
            elif byte & 0x80:
                # MIDI status bytes inside a SysEx frame invalidate that frame.
                self._message = [byte] if byte == 0xF0 else None


def parse_button_map(text: str) -> dict[int, int]:
    """Parse comma-separated wire-value:button-number pairs."""
    result: dict[int, int] = {}
    if not text:
        return result
    try:
        for pair in text.split(","):
            wire_value, button_number = (int(part, 0) for part in pair.split(":"))
            if not 0 <= wire_value <= 127 or button_number < 0:
                raise ValueError
            if wire_value in result:
                raise ValueError
            result[wire_value] = button_number
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "expected unique wire-value:button-number pairs, e.g. 3:1,4:2"
        ) from exc
    return result


class SerialReader:
    def __init__(self, path: str, baudrate: int, init_bytes: bytes) -> None:
        try:
            import serial
        except ImportError as exc:
            raise RuntimeError("serial transport requires pyserial (see requirements.txt)") from exc

        self._port = serial.Serial(path, baudrate=baudrate, timeout=0.1)
        if init_bytes:
            self._port.write(init_bytes)

    def read(self) -> bytes:
        return self._port.read(256)

    def close(self) -> None:
        self._port.close()


class HidrawReader:
    def __init__(self, path: str) -> None:
        self._fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def read(self) -> bytes:
        readable, _, _ = select.select([self._fd], [], [], 0.1)
        if not readable:
            return b""
        try:
            return os.read(self._fd, 4096)
        except BlockingIOError:
            return b""

    def close(self) -> None:
        os.close(self._fd)


def dispatch_event(
    event: MCS3Event,
    send: Callable[[str, int], None],
    button_map: dict[int, int],
) -> None:
    """Send raw values and the known jog/shuttle groups; map switches when configured."""
    send(f"/mcs3/raw/{event.group}", event.value)
    if event.group == 0:
        button_number = button_map.get(event.value)
        if button_number is not None:
            send(f"/mcs3/button/{button_number}", event.value)
    elif event.group == 1:
        send("/mcs3/jog", event.value)
    elif event.group == 2:
        send("/mcs3/shuttle", event.value)


def parse_hex_bytes(text: str) -> bytes:
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected hexadecimal bytes, e.g. '01 02 FF'") from exc


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("auto", "evdev", "usb", "serial", "hidraw"), default="auto",
                        help="auto prefers evdev, otherwise native USB; serial/hidraw use unverified SysEx")
    parser.add_argument("--device", help="MCS3 /dev/input/eventN, or legacy device path; USB auto-detects 0760:0001")
    parser.add_argument("--list", action="store_true", help="list MCS3 USB devices and Linux input nodes, then exit")
    parser.add_argument("--monitor", action="store_true", help="print events without sending OSC")
    parser.add_argument("--capture", metavar="FILE",
                        help="save JSON Lines: raw evdev events or decoded USB controls (new file)")
    parser.add_argument("--baudrate", type=int, default=9600)
    parser.add_argument(
        "--init-hex",
        type=parse_hex_bytes,
        default=b"",
        help="optional bytes to write once after opening a serial port; default sends nothing",
    )
    parser.add_argument("--host", default="127.0.0.1", help="OSC destination host")
    parser.add_argument("--port", type=int, help="OSC destination UDP port (default: 8000, or 57120 with --supercollider)")
    parser.add_argument("--supercollider", action="store_true",
                        help="send relative ticks, direction, and ticks/sec to the MCS3 SuperCollider class")
    parser.add_argument("--shuttle-mode", choices=("ticks", "rate"), default="rate",
                        help="SuperCollider: direction/rate on ring changes (default: rate), or continuous ticks")
    parser.add_argument("--shuttle-rate", type=float, default=20.0, metavar="TICKS_PER_SECOND",
                        help="SuperCollider: ticks/sec per shuttle level (default: 20)")
    parser.add_argument(
        "--button-map",
        type=parse_button_map,
        default={},
        metavar="VALUE:NUMBER,...",
        help="map observed switch values to /mcs3/button/<number> addresses",
    )
    return parser


def run_evdev(args, send: Callable[[str, OSCValue], None]) -> int:
    return run_native(args, send, "evdev")


def run_usb(args, send: Callable[[str, OSCValue], None]) -> int:
    return run_native(args, send, "usb")


def run_native(args, send: Callable[[str, OSCValue], None], transport: str) -> int:
    motion = (MotionEncoder(shuttle_rate=args.shuttle_rate,
                            shuttle_ticks=args.shuttle_mode == "ticks")
              if args.supercollider else None)
    reader = EvdevReader(args.device) if transport == "evdev" else USBReader()
    capture = None
    held: set[str] = set()
    shuttle = 0

    def emit_motion(messages) -> None:
        for address, value in messages:
            send(address, value)

    def emit(event: ControlEvent, source: str) -> None:
        nonlocal shuttle
        if capture and transport == "usb":
            capture.write(json.dumps({"time": time.time(), "transport": "usb", "source": source,
                                      "control": event.control, "value": event.value}) + "\n")
        if event.control == "shuttle":
            shuttle = event.value
        elif event.control != "jog":
            if event.value:
                held.add(event.control)
            else:
                held.discard(event.control)
        if motion is None:
            send(event.address, event.value)
        else:
            emit_motion(motion.feed(event))

    try:
        name = reader.device.name if transport == "evdev" else reader.name
        if args.capture:
            capture = open(args.capture, "x", encoding="utf-8", buffering=1)
            capture.write(json.dumps({"device": reader.path, "name": name, "transport": transport,
                                      "capture_mode": "raw_evdev" if transport == "evdev" else "decoded_controls",
                                      "vendor": "0760", "product": "0001"}) + "\n")
        destination = "monitor only" if args.monitor else f"OSC {args.host}:{args.port}"
        if motion:
            destination += f"; SuperCollider motion, shuttle {args.shuttle_mode}"
        print(f"Reading {reader.path} ({name}) via {transport}; {destination}. Ctrl-C stops.", file=sys.stderr)
        for event in reader.initial_state():
            emit(event, "initial")
        if transport == "usb":
            while True:
                for event in reader.poll():
                    emit(event, "poll")
                if motion:
                    emit_motion(motion.poll())
                time.sleep(0.01)
        events = reader.events(timeout=0.01) if motion else reader.events()
        for raw in events:
            if raw is None:
                emit_motion(motion.poll())
                continue
            if capture:
                capture.write(json.dumps({"time": raw.timestamp(), "type": raw.type,
                                          "code": raw.code, "value": raw.value}) + "\n")
            event = decode_event(raw.type, raw.code, raw.value)
            if event is not None:
                emit(event, "input")
            if motion:
                emit_motion(motion.poll())
        return 0
    finally:
        active_error = sys.exc_info()[0] is not None
        cleanup_error = None
        cleanup = [reader.close]
        if capture:
            cleanup.append(capture.close)
        # Release states if interrupted, unplugged, or input events are lost.
        if motion:
            cleanup.extend(partial(send, address, value) for address, value in motion.stop())
        else:
            for control in sorted(held):
                cleanup.append(partial(send, ControlEvent(control, 0).address, 0))
            if shuttle:
                cleanup.append(partial(send, "/mcs3/shuttle", 0))
        for action in cleanup:
            try:
                action()
            except Exception as exc:
                cleanup_error = cleanup_error or exc
                print(f"cleanup failed: {exc}", file=sys.stderr)
        if cleanup_error is not None and not active_error:
            raise cleanup_error


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    if args.port is None:
        args.port = 57120 if args.supercollider else 8000
    if args.list:
        paths = discover_devices()
        try:
            from mcs3_probe import inventory
            devices = inventory(vid="0760", pid="0001")
        except (OSError, RuntimeError) as exc:
            print(f"error listing USB devices: {exc}", file=sys.stderr)
            return 1
        for path in paths:
            print(f"evdev {path}")
        for device in devices:
            print(f"usb 0760:0001 bus {device.get('busnum', '?')} device {device.get('devnum', '?')} "
                  f"port {device['port']} ({device.get('product', 'MCS3 USB')})")
        if not paths and not devices:
            print("No MCS3 USB device (0760:0001) found.")
        return 0 if paths or devices else 1
    if not 1 <= args.port <= 65535:
        print("error: OSC port must be between 1 and 65535", file=sys.stderr)
        return 2
    if not math.isfinite(args.shuttle_rate) or not 0 < args.shuttle_rate <= 10000:
        print("error: --shuttle-rate must be finite and between 0 (exclusive) and 10000", file=sys.stderr)
        return 2
    if args.supercollider and args.transport in ("serial", "hidraw"):
        print("error: --supercollider requires native USB or evdev input", file=sys.stderr)
        return 2
    if args.transport != "serial" and args.init_hex:
        print("error: --init-hex is supported only with --transport serial", file=sys.stderr)
        return 2
    if args.transport in ("serial", "hidraw") and not args.device:
        print("error: legacy serial/hidraw modes require --device", file=sys.stderr)
        return 2
    if args.transport == "usb" and args.device:
        print("error: --transport usb auto-detects MCS3 0760:0001; omit --device", file=sys.stderr)
        return 2
    if args.capture and args.transport in ("serial", "hidraw"):
        print("error: --capture requires --transport auto, evdev, or usb", file=sys.stderr)
        return 2
    if args.button_map and args.transport in ("auto", "evdev", "usb"):
        print("error: --button-map is for legacy SysEx modes; native input uses named buttons", file=sys.stderr)
        return 2

    try:
        if args.monitor:
            def send(address: str, value: OSCValue) -> None:
                values = value if isinstance(value, (list, tuple)) else [value]
                print(address, *values, flush=True)
        else:
            from pythonosc.udp_client import SimpleUDPClient
            client = SimpleUDPClient(args.host, args.port)
            send = client.send_message
        transport = args.transport
        if transport == "auto":
            transport = "evdev" if args.device or discover_devices() else "usb"
        if transport == "evdev":
            return run_evdev(args, send)
        if transport == "usb":
            return run_usb(args, send)
        print("Warning: legacy SysEx framing is unverified for MCS3 USB.", file=sys.stderr)
        if args.transport == "serial":
            reader = SerialReader(args.device, args.baudrate, args.init_hex)
        else:
            reader = HidrawReader(args.device)
    except KeyboardInterrupt:
        return 0
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    parser = SysExParser()

    try:
        destination = "monitor only" if args.monitor else f"OSC {args.host}:{args.port}"
        print(f"Reading {args.device}; {destination}", file=sys.stderr)
        while True:
            for event in parser.feed(reader.read()):
                dispatch_event(event, send, args.button_map)
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"device read failed: {exc}", file=sys.stderr)
        return 1
    finally:
        reader.close()


if __name__ == "__main__":
    raise SystemExit(main())

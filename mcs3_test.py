#!/usr/bin/env python3
"""Small MCS3 USB input tester for Linux.

Run with .venv/bin/python mcs3_test.py. Use --demo for simulated controls.
"""

from __future__ import annotations

import argparse
import json
import select
import sys
import time
import tkinter as tk
from tkinter import scrolledtext, ttk

from mcs3_usb import USBReader

from mcs3_evdev import (
    BUTTONS,
    EV_ABS,
    EV_KEY,
    EV_REL,
    EV_SYN,
    SYN_DROPPED,
    ControlEvent,
    EvdevReader,
    decode_event,
    discover_devices,
)


class ControllerTester:
    POLL_MS = 20
    RETRY_SECONDS = 1.5
    LOG_LIMIT = 250

    def __init__(self, root: tk.Tk, device: str | None = None, demo: bool = False,
                 transport: str = "auto", capture=None):
        self.root = root
        self.device_path = device
        self.demo = demo
        self.transport = transport
        self.active_transport = "demo" if demo else ""
        self.capture = capture
        self.reader = None
        self.next_connect = 0.0
        self.last_error = ""
        self.ticks = 0
        self.log_lines = 0
        self.closed = False
        self.after_id: str | None = None
        self.demo_step = 0
        self.button_labels: dict[str, tk.Label] = {}
        self.status = tk.StringVar(value="Starting…")
        self.jog_delta = tk.StringVar(value="—")
        self.jog_total = tk.StringVar(value="0")
        self.shuttle = tk.StringVar(value="—")
        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.after_id = root.after(0, self._poll)

    def _build_ui(self):
        self.root.title("MCS3 USB tester" + (" — SIMULATED DEMO" if self.demo else ""))
        self.root.geometry("810x720")
        self.root.minsize(660, 600)
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="JLCooper MCS3 USB", font=("TkDefaultFont", 20, "bold")).pack(anchor="w")
        ttk.Label(
            frame,
            text="SIMULATED DEMO — generated input; no hardware is being read."
            if self.demo else "Input monitor · buttons light while held",
            foreground="#a44d00" if self.demo else "#555555",
        ).pack(anchor="w", pady=(4, 8))
        ttk.Label(frame, textvariable=self.status, wraplength=740).pack(anchor="w", pady=(0, 12))

        groups = (
            ("Function buttons", ("f1", "f2", "f3", "f4", "f5", "f6")),
            ("W buttons", ("w1", "w2", "w3", "w4", "w5", "w6", "w7")),
            ("Direction buttons", ("left", "up", "down", "right")),
            ("Transport", ("rewind", "fast_forward", "stop", "play", "record")),
        )
        for title, names in groups:
            group = ttk.LabelFrame(frame, text=title, padding=6)
            group.pack(fill="x", pady=(0, 6))
            for column, name in enumerate(names):
                group.columnconfigure(column, weight=1, uniform="buttons")
                label = tk.Label(
                    group, text=name.replace("_", " ").upper(),
                    bg="#e6e8eb", fg="#263238", relief="ridge", borderwidth=1,
                    padx=5, pady=8, font=("TkDefaultFont", 10, "bold"),
                )
                label.grid(row=0, column=column, sticky="ew", padx=3)
                self.button_labels[name] = label

        axes = ttk.Frame(frame)
        axes.pack(fill="x", pady=(8, 8))
        for column, (title, variable) in enumerate((
            ("Jog · last signed delta", self.jog_delta),
            ("Jog · total ticks this connection", self.jog_total),
            ("Shuttle · raw signed value", self.shuttle),
        )):
            axes.columnconfigure(column, weight=1, uniform="axes")
            box = ttk.LabelFrame(axes, text=title, padding=8)
            box.grid(row=0, column=column, sticky="nsew", padx=3)
            ttk.Label(box, textvariable=variable, font=("TkFixedFont", 24)).pack()

        ttk.Label(frame, text="Events (latest 250)").pack(anchor="w")
        self.log = scrolledtext.ScrolledText(frame, height=9, state="disabled", font=("TkFixedFont", 10))
        self.log.pack(fill="both", expand=True, pady=(4, 0))

    def _write_capture(self, record: dict):
        if self.capture is not None:
            try:
                self.capture.write(json.dumps({"time": time.time(), "transport": self.active_transport,
                                               **record}) + "\n")
                self.capture.flush()
            except (OSError, ValueError) as exc:
                self.capture = None
                warning = f"Recording disabled: {exc}. Input monitoring continues."
                print(warning, file=sys.stderr)
                self._log(warning)

    def _capture_usb_registers(self, source: str):
        if self.capture is None or self.active_transport != "usb":
            return
        registers = getattr(self.reader, "last_registers", {})
        if registers and (source == "initial" or registers.get(0x44, 0) & 0x07):
            self._write_capture({"type": "raw_usb", "source": source,
                                 "registers": {f"0x{key:02x}": value for key, value in registers.items()}})

    def _log(self, message: str):
        self._write_capture({"message": message})
        self.log.configure(state="normal")
        self.log.insert("end", f"{time.strftime('%H:%M:%S')}  {message}\n")
        self.log_lines += 1
        if self.log_lines > self.LOG_LIMIT:
            self.log.delete("1.0", f"{self.log_lines - self.LOG_LIMIT + 1}.0")
            self.log_lines = self.LOG_LIMIT
        self.log.see("end")
        self.log.configure(state="disabled")

    def _show_event(self, event: ControlEvent):
        name, value = event.control, event.value
        if name in self.button_labels:
            pressed = value != 0
            self.button_labels[name].configure(
                bg="#48c98b" if pressed else "#e6e8eb",
                fg="#102c20" if pressed else "#263238",
                relief="sunken" if pressed else "ridge",
            )
            state = {0: "released", 1: "pressed", 2: "repeat"}.get(value, str(value))
            self._log(f"{name.upper():<14} {state}")
        elif name == "jog":
            self.ticks += value
            self.jog_delta.set(f"{value:+d}")
            self.jog_total.set(f"{self.ticks:+d}")
            self._log(f"JOG            {value:+d}   total {self.ticks:+d}")
        elif name == "shuttle":
            self.shuttle.set(f"{value:+d}")
            self._log(f"SHUTTLE        {value:+d}")

    def _clear_controls(self):
        for label in self.button_labels.values():
            label.configure(bg="#e6e8eb", fg="#263238", relief="ridge")
        self.ticks = 0
        self.jog_delta.set("—")
        self.jog_total.set("0")
        self.shuttle.set("—")

    def _close_reader(self):
        reader, self.reader = self.reader, None
        if reader is not None:
            try:
                reader.close()
            except (OSError, RuntimeError) as exc:
                message = f"Error closing input device: {exc}"
                self._log(message)
                if self.closed:
                    print(message, file=sys.stderr)

    def _disconnect(self, message: str):
        self._close_reader()
        self._clear_controls()
        self.status.set(message + " · retrying automatically")
        if message != self.last_error:
            self._log(message)
            self.last_error = message
        self.next_connect = time.monotonic() + self.RETRY_SECONDS

    def _connect(self):
        path = self.device_path
        use_evdev = self.transport == "evdev" or (
            self.transport == "auto" and (path is not None or discover_devices())
        )
        if use_evdev:
            self.active_transport = "evdev"
            self.reader = EvdevReader(path)
            name = self.reader.device.name or "MCS3 USB"
        else:
            self.active_transport = "usb"
            self.reader = USBReader()
            name = self.reader.name
        initial = list(self.reader.initial_state())
        self._capture_usb_registers("initial")
        self._clear_controls()
        self.status.set(f"Connected: {name} · {self.active_transport} · {self.reader.path}")
        self._log(f"Connected: {name} · {self.active_transport} · {self.reader.path}")
        self.last_error = ""
        for event in initial:
            self._show_event(event)

    def _read_ready(self):
        if self.active_transport == "usb":
            events = self.reader.poll()
            self._capture_usb_registers("poll")
            for event in events:
                self._show_event(event)
            return
        # Bound each poll so a busy device cannot block Tk's event loop.
        for _ in range(16):
            if not select.select([self.reader.device.fd], [], [], 0)[0]:
                return
            try:
                for raw in self.reader.device.read():
                    if raw.type == EV_SYN and raw.code == SYN_DROPPED:
                        raise RuntimeError("Input buffer overflow; clearing controls and reconnecting")
                    event = decode_event(raw.type, raw.code, raw.value)
                    if event is not None:
                        self._show_event(event)
                    elif raw.type in (EV_KEY, EV_REL, EV_ABS):
                        self._log(f"Unmapped input: type={raw.type} code=0x{raw.code:03x} value={raw.value:+d}")
            except BlockingIOError:
                return

    def _demo_event(self):
        self.status.set("SIMULATED DEMO · run without --demo to test connected hardware")
        names = tuple(BUTTONS.values())
        index, release = divmod(self.demo_step, 2)
        self._show_event(ControlEvent(names[index % len(names)], 0 if release else 1))
        if release:
            self._show_event(ControlEvent("jog", 1 if index % 8 < 4 else -1))
            # Arbitrary simulated values; no claim about the hardware's range.
            self._show_event(ControlEvent("shuttle", (0, 1, 3, 0, -1, -3, 0)[index % 7]))
        self.demo_step += 1

    def _poll(self):
        if self.closed:
            return
        if self.demo:
            self._demo_event()
        else:
            try:
                if self.reader is None and time.monotonic() >= self.next_connect:
                    self._connect()
                if self.reader is not None:
                    self._read_ready()
            except (OSError, RuntimeError, ValueError) as exc:
                self._disconnect(str(exc))
        self.after_id = self.root.after(300 if self.demo else self.POLL_MS, self._poll)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.after_id is not None:
            self.root.after_cancel(self.after_id)
            self.after_id = None
        self._close_reader()
        self.root.destroy()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="MCS3 /dev/input/eventN path (otherwise discovered automatically)")
    parser.add_argument("--transport", choices=("auto", "usb", "evdev"), default="auto",
                        help="auto selects Linux input when available, otherwise the original USB protocol")
    parser.add_argument("--capture", metavar="FILE",
                        help="save displayed events and native USB register snapshots to a new JSON Lines file")
    parser.add_argument("--demo", action="store_true", help="show explicitly simulated input without accessing hardware")
    parser.add_argument("--smoke-test", action="store_true", help="close automatically after two seconds")
    args = parser.parse_args()
    if args.demo and args.device:
        parser.error("--device and --demo cannot be combined")
    if args.transport == "usb" and args.device:
        parser.error("--device selects evdev paths; USB mode auto-detects the MCS3")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Cannot open the tester window: {exc}. Run from a Linux graphical desktop.", file=sys.stderr)
        return 1
    capture = None
    try:
        if args.capture:
            capture = open(args.capture, "x", encoding="utf-8", buffering=1)
    except OSError as exc:
        root.destroy()
        print(f"Cannot create event log: {exc}", file=sys.stderr)
        return 1
    app = ControllerTester(root, device=args.device, demo=args.demo,
                           transport=args.transport, capture=capture)
    if args.smoke_test:
        root.after(2000, app.close)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        return 130
    finally:
        app.close()
        if capture is not None:
            try:
                capture.close()
            except (OSError, ValueError) as exc:
                print(f"Cannot finish event log: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

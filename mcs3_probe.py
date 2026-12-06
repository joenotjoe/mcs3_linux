#!/usr/bin/env python3
"""Read-only Linux USB inventory and plug/unplug watcher for an MCS3."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys
import time


# Kdenlive's mediactrl.c identifies this pair as "JLCooper MCS3":
# https://github.com/KDE/kdenlive/blob/master/src/lib/external/media_ctrl/mediactrl.c
KNOWN_MCS3_IDS = {("0760", "0001")}
USB_ATTRIBUTES = (
    "manufacturer", "product", "serial", "busnum", "devnum", "speed",
    "bDeviceClass", "bDeviceSubClass", "bDeviceProtocol", "bcdDevice",
    "version", "authorized", "configuration",
)
INTERFACE_ATTRIBUTES = (
    "bInterfaceNumber", "bAlternateSetting", "bInterfaceClass",
    "bInterfaceSubClass", "bInterfaceProtocol", "interface",
)
ENDPOINT_ATTRIBUTES = (
    "bEndpointAddress", "bmAttributes", "direction", "type",
    "wMaxPacketSize", "bInterval", "interval",
)


def read_attribute(path: Path) -> str | None:
    """A disappearing or unreadable sysfs attribute is normal during unplug."""
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return None


def attributes(path: Path, names: tuple[str, ...]) -> dict:
    result = {}
    for name in names:
        value = read_attribute(path / name)
        if value is not None:
            result[name] = value
    return result


def children(path: Path) -> list[Path]:
    try:
        return sorted(path.iterdir())
    except OSError:
        return []


def driver(path: Path) -> str | None:
    link = path / "driver"
    try:
        return link.resolve().name if link.is_symlink() else None
    except (OSError, RuntimeError):
        return None


def device_nodes(sysfs: Path) -> list[dict]:
    """Discover node names from sysfs; never open anything under /dev."""
    result = []
    for kind in ("hidraw", "tty", "input", "sound"):
        for entry in children(sysfs / "class" / kind):
            major_minor = read_attribute(entry / "dev")
            if not major_minor:
                continue  # e.g. input4/card1 is a directory, not a device node.
            try:
                physical = entry.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            prefix = {"input": "/dev/input", "sound": "/dev/snd"}.get(kind, "/dev")
            node_path = f"{prefix}/{entry.name}"
            for line in (read_attribute(entry / "uevent") or "").splitlines():
                if line.startswith("DEVNAME="):
                    devname = Path(line.partition("=")[2])
                    if not devname.is_absolute() and ".." not in devname.parts:
                        node_path = str(Path("/dev") / devname)
            result.append({
                "kind": kind,
                "path": node_path,
                "major_minor": major_minor,
                "sysfs_path": str(physical),
            })
    return result


def underneath(path: str, parent: Path) -> bool:
    return parent == Path(path) or parent in Path(path).parents


def inventory(sysfs: Path = Path("/sys"), vid: str | None = None,
              pid: str | None = None) -> list[dict]:
    """Return USB devices, interfaces, endpoints, drivers, and associated nodes."""
    usb_root = sysfs / "bus" / "usb" / "devices"
    if not usb_root.is_dir():
        raise RuntimeError(f"USB sysfs directory is unavailable: {usb_root}")
    entries = children(usb_root)
    nodes = device_nodes(sysfs)
    physical_paths = {}
    for entry in entries:
        try:
            physical_paths[entry] = entry.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
    usb_devices = {physical for entry, physical in physical_paths.items()
                   if (entry / "idVendor").is_file() and (entry / "idProduct").is_file()}
    node_owners = {
        node["sysfs_path"]: next((parent for parent in Path(node["sysfs_path"]).parents
                                if parent in usb_devices), None)
        for node in nodes
    }
    devices = []
    for entry in entries:
        vendor = read_attribute(entry / "idVendor")
        product_id = read_attribute(entry / "idProduct")
        if not vendor or not product_id:
            continue
        vendor, product_id = vendor.lower(), product_id.lower()
        if (vid and vendor != vid) or (pid and product_id != pid):
            continue
        physical = physical_paths.get(entry)
        if physical is None:
            continue
        item = attributes(entry, USB_ATTRIBUTES)
        label = re.sub(r"[^a-z0-9]", "", (
            item.get("manufacturer", "") + item.get("product", "")
        ).lower())
        item.update({
            "port": entry.name,
            "vid": vendor,
            "pid": product_id,
            "likely_mcs3": (vendor, product_id) in KNOWN_MCS3_IDS
                or "jlcooper" in label or "mcs3" in label,
            "sysfs_path": str(physical),
            "driver": driver(entry),
            "nodes": [node for node in nodes if node_owners[node["sysfs_path"]] == physical],
            "interfaces": [],
        })
        for interface in entries:
            interface_path = physical_paths.get(interface)
            if ":" not in interface.name or interface_path is None or interface_path.parent != physical:
                continue
            detail = attributes(interface, INTERFACE_ATTRIBUTES)
            detail.update({
                "name": interface.name,
                "driver": driver(interface),
                "endpoints": [
                    {"name": endpoint.name, **attributes(endpoint, ENDPOINT_ATTRIBUTES)}
                    for endpoint in children(interface)
                    if endpoint.name.startswith("ep_")
                ],
                "nodes": [node["path"] for node in item["nodes"]
                          if underneath(node["sysfs_path"], interface_path)],
            })
            item["interfaces"].append(detail)
        devices.append(item)
    return devices


def changes(before: list[dict], after: list[dict]) -> list[dict]:
    previous = {device["port"]: device for device in before}
    current = {device["port"]: device for device in after}
    result = []
    for port in sorted(previous.keys() - current.keys()):
        result.append({"event": "removed", "device": previous[port]})
    for port in sorted(current.keys() - previous.keys()):
        result.append({"event": "added", "device": current[port]})
    for port in sorted(previous.keys() & current.keys()):
        if previous[port] != current[port]:
            result.append({"event": "changed", "device": current[port]})
    return result


def print_device(device: dict, prefix: str = "") -> None:
    label = " ".join(device.get(key, "") for key in ("manufacturer", "product")).strip()
    marker = " [MCS3 candidate]" if device["likely_mcs3"] else ""
    print(f"{prefix}{device['port']} {device['vid']}:{device['pid']} "
          f"{label or '(no manufacturer/product strings)'}{marker}")
    for interface in device["interfaces"]:
        print(f"  {interface['name']} class={interface.get('bInterfaceClass', '?')} "
              f"driver={interface['driver'] or '(none)'}")
        for endpoint in interface["endpoints"]:
            print(f"    {endpoint['name']} address={endpoint.get('bEndpointAddress', '?')} "
                  f"{endpoint.get('type', '')} {endpoint.get('direction', '')}".rstrip())
    for node in device["nodes"]:
        print(f"  {node['kind']}: {node['path']}")


def hex_id(value: str) -> str:
    value = value.lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{1,4}", value):
        raise argparse.ArgumentTypeError("expected a hexadecimal USB ID, e.g. 0760")
    return value.zfill(4)


def duration(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive number of seconds") from None
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number of seconds")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vid", type=hex_id, help="filter vendor ID (hexadecimal)")
    parser.add_argument("--pid", type=hex_id, help="filter product ID (hexadecimal)")
    parser.add_argument("--watch", type=duration, metavar="SECONDS",
                        help="watch for USB additions, removals, and driver/node changes")
    parser.add_argument("--json", action="store_true",
                        help="emit JSON Lines: a snapshot followed by any watch events")
    parser.add_argument("--sysfs", type=Path, default=Path("/sys"),
                        help="sysfs mount point (default: /sys)")
    args = parser.parse_args(argv)
    try:
        current = inventory(args.sysfs, args.vid, args.pid)
        if args.json:
            print(json.dumps({"event": "snapshot", "devices": current}), flush=True)
        else:
            for device in current:
                print_device(device)
            if not current:
                print("No matching USB devices found.")
            elif not any(device["likely_mcs3"] for device in current):
                print("No JLCooper/MCS3 candidate found in this USB inventory.")
        if args.watch:
            if not args.json:
                print(f"Watching for {args.watch:g} seconds; reconnect the controller now.", flush=True)
            deadline = time.monotonic() + args.watch
            while time.monotonic() < deadline:
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                updated = inventory(args.sysfs, args.vid, args.pid)
                for event in changes(current, updated):
                    if args.json:
                        print(json.dumps(event), flush=True)
                    else:
                        print_device(event["device"], prefix=event["event"].upper() + " ")
                        sys.stdout.flush()
                current = updated
        return 0
    except KeyboardInterrupt:
        return 130
    except RuntimeError as exc:
        print(f"mcs3_probe: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

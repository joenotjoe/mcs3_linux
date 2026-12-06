#!/usr/bin/env python3
"""Compile MCS3 in isolation and test real python-osc -> sclang UDP messages.

Run from the repository: .venv/bin/python supercollider/test_receiver.py
Requires sclang and the project's python-osc dependency; no audio server or USB.
Set SCLANG or SC_CLASS_LIBRARY if they are outside standard installation paths.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from pythonosc.udp_client import SimpleUDPClient


HERE = Path(__file__).resolve().parent
BUTTONS = (
    "f1", "f2", "f3", "f4", "f5", "f6", "w1", "w2", "w3", "w4", "w5", "w6", "w7",
    "left", "right", "up", "down", "rewind", "fast_forward", "stop", "play", "record",
)


def class_library(sclang: str) -> Path:
    candidates = [Path(os.environ["SC_CLASS_LIBRARY"])] if "SC_CLASS_LIBRARY" in os.environ else []
    for binary in (Path(sclang), Path(sclang).resolve()):
        candidates.append(binary.parent.parent / "share/SuperCollider/SCClassLibrary")
    candidates += [Path("/usr/share/SuperCollider/SCClassLibrary"),
                   Path("/usr/local/share/SuperCollider/SCClassLibrary")]
    for path in candidates:
        if (path / "Common/Core/Object.sc").is_file():
            return path
    raise RuntimeError("Cannot find SCClassLibrary; set SC_CLASS_LIBRARY to its directory")


def main() -> None:
    sclang = shutil.which(os.environ.get("SCLANG", "sclang"))
    if sclang is None:
        raise RuntimeError("sclang is not installed or is not on PATH; set SCLANG")
    library = class_library(sclang)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve_main, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve_other:
        reserve_main.bind(("127.0.0.1", 0))
        reserve_other.bind(("127.0.0.1", 0))
        port = reserve_main.getsockname()[1]
        other_port = reserve_other.getsockname()[1]

    client = SimpleUDPClient("127.0.0.1", port)
    # Pin the sender's ephemeral port so the test also exercises source matching.
    client._sock.bind(("127.0.0.1", 0))
    source_port = client._sock.getsockname()[1]
    output: queue.Queue[str] = queue.Queue()
    transcript: list[str] = []

    with tempfile.TemporaryDirectory(prefix="mcs3-sc-test-") as temp:
        config = Path(temp) / "sclang_conf.yaml"
        config.write_text("includePaths:\n" + "".join(
            f"  - {json.dumps(str(path))}\n" for path in (library, HERE)
        ) + "excludePaths: []\npostInlineWarnings: false\n")
        environment = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        process = subprocess.Popen(
            [sclang, "-a", "-D", "-l", str(config), "-u", str(port),
             str(HERE / "test_receiver.scd"), str(source_port), str(other_port)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=environment,
        )

        def read_output() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                transcript.append(line)
                output.put(line.rstrip())

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()

        def wait_for(marker: str, timeout: float = 20.0) -> None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    line = output.get(timeout=0.1)
                except queue.Empty:
                    if process.poll() is not None:
                        break
                    continue
                if line == marker:
                    return
                if "MCS3_TEST_FAIL:" in line or "ERROR:" in line:
                    raise AssertionError("".join(transcript))
            raise AssertionError(f"Did not receive {marker}\n" + "".join(transcript))

        try:
            wait_for("MCS3_READY")
            for values in ((3, 1, 120.0), (-2, -1, 80.0), (0, 0, 0.0)):
                client.send_message("/mcs3/jog", values)
            for values in ((0, 1, 60.0), (2, 1, 60.0), (-1, -1, 15.0), (0, 0, 0.0)):
                client.send_message("/mcs3/shuttle", values)
            for name in BUTTONS:
                for state in (1, 2, 0):
                    client.send_message(f"/mcs3/button/{name}", state)
            for values in ((1,), (1.5, 1, 10.0), (1, 2, 10.0), (1, 1, -1.0),
                           (1, 1, float("nan")), (1, 1, float("inf")),
                           (1, 1, "bad"), (1, 1, 10.0, 0)):
                client.send_message("/mcs3/jog", values)
            client.send_message("/mcs3/button/play", 3)
            client.send_message("/mcs3/button/play", 1.0)
            client.send_message("/mcs3/button/play", (1, 0))
            client.send_message("/mcs3/button/unknown", 1)
            client.send_message("/mcs3/test/check", 1)
            wait_for("MCS3_STAGE1_OK")
            client.send_message("/mcs3/jog", (1, 1, 40.0))
            client.send_message("/mcs3/shuttle", (1, 1, 40.0))
            client.send_message("/mcs3/button/play", 1)
            client.send_message("/mcs3/test/check", 2)
            wait_for("MCS3_TEST_OK")
            if process.wait(timeout=5) != 0:
                raise AssertionError("".join(transcript))
            print("MCS3 SuperCollider integration passed: UDP motion, all 22 buttons, "
                  "validation, source/port filtering, independent instances, CmdPeriod, and free.")
        finally:
            client._sock.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            reader.join(timeout=1)
            if process.stdout is not None:
                process.stdout.close()


if __name__ == "__main__":
    main()

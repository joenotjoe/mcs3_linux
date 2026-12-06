# JLCooper MCS3 USB on Linux

A small Python control tester, USB diagnostic tool, and optional OSC bridge.
It automatically selects native USB register reads for original **0760:0001**
MCS3 firmware, or Linux input events (`evdev`) when the unit provides them.
It does not assume USB reports contain MIDI SysEx.

**Hardware status (2026-12-05):** the controller now enumerates as JCooper
MCS-3 `0760:0001`, firmware revision `0.09`, USB 1.0 low-speed. Its interface
class is `00` with interrupt endpoint `81`, and it exposes no Linux input
node. This unit therefore needs the native USB backend. The tester was confirmed
working with the supplied access rule. The live capture contains
press/release events for all 22 controls, jog movement in both directions,
counter wraparound, and shuttle movement returning to zero. Observed shuttle
positions span -13 through +11; this is a captured range, not a calibrated
hardware limit. Local evidence: `captures/usb-live-20261205-141059.jsonl`
(excluded from Git).

## Run the Python tester

Run these commands from the project directory to create a local environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Install the [device permissions rule](#device-permissions) once on each machine,
then launch the tester:

```sh
.venv/bin/python mcs3_test.py
```

The window waits for the controller, displays all 22 buttons, signed jog
movement and accumulated ticks, shuttle position, and an event log. It reads
the controller without sending commands to another application. `--demo`
shows simulated input; it does not test USB hardware.

For a terminal-only test:

```sh
.venv/bin/python mcs3_osc.py --monitor
```

Example decoded output (illustrative, not a hardware capture):

```text
/mcs3/button/play 1
/mcs3/button/play 0
/mcs3/jog -1
/mcs3/shuttle 5
/mcs3/shuttle 0
```

The GUI requires Tkinter (`python3-tk` on Ubuntu).
Discovery and decoder tests need only the Python standard library; live
original USB control reading needs `pyusb` and the system `libusb-1.0` library;
the alternative input-event path needs `evdev`.

## Diagnose the USB connection

```sh
python3 mcs3_probe.py
python3 mcs3_probe.py --watch 30
python3 mcs3_probe.py --vid 0760 --pid 0001 --json
```

The probe reads sysfs metadata only. It lists USB IDs, port topology,
interfaces, kernel drivers, endpoints and associated input/hidraw/serial
nodes. JSON output is JSON Lines: an initial snapshot and any watch events.
It never captures data from keyboards, mice or other input devices.

Look for `0760:0001`. Original firmware does not create `/dev/input/eventN`;
the native USB backend handles this. If only a hub
appears, trace the MCS3's own cable to its port and check the downstream
connection. Try a known-working direct port and, if removable, a known-working
data cable. If it never appears on a second computer either, cable, power
or hardware failure becomes more likely. Dark LEDs alone do not prove failure.

Force native USB explicitly with `--transport usb`, or Linux input events
with `--transport evdev`. Both programs default to automatic selection.
Run only one real reader at a time: the device's change flags are shared.

To list or explicitly select an input node:

```sh
.venv/bin/python mcs3_osc.py --list
.venv/bin/python mcs3_test.py --device /dev/input/eventN
.venv/bin/python mcs3_osc.py --monitor --device /dev/input/eventN
```

Selection validates USB vendor/product IDs before reading input. Automatic
selection stops if multiple matching input nodes exist.

## Device permissions

If the device is detected but access is denied, install the supplied rule:

```sh
sudo install -m 0644 70-mcs3.rules /etc/udev/rules.d/70-mcs3.rules
sudo udevadm control --reload-rules
```

Then unplug and reconnect the MCS3. The rule grants the active local desktop
session access only to this model's USB and input nodes. Installing it requires
administrative authentication. Run the tester as your normal user.

## Capture and optional OSC output

Record controls alongside the terminal monitor (close the GUI first):

```sh
mkdir -p captures
.venv/bin/python mcs3_osc.py --monitor --capture captures/controls.jsonl
```

The capture is a new file and will not overwrite an existing recording.
In native USB mode it contains decoded controls and labels startup state
separately. In evdev mode it contains original event type, code, value and
timestamp. The metadata identifies the transport and capture format.
Cleanup releases are sent but are not fabricated as raw hardware records.

The GUI also supports `--capture FILE`. It records its displayed event log
and native USB register snapshots on startup and whenever the device reports
changes. This is useful for checking the jog counter and button bit mappings.
Press/release each control individually, turn the jog both ways, then turn
the shuttle both ways and let it return to center.

To send decoded controls to an OSC receiver:

```sh
.venv/bin/python mcs3_osc.py --host 127.0.0.1 --port 8000
```

| OSC address | Value |
| --- | --- |
| `/mcs3/button/<name>` | 1 press, 0 release, 2 repeat |
| `/mcs3/jog` | Signed relative ticks |
| `/mcs3/shuttle` | Signed absolute position; zero is centered |

Button names: `play`, `stop`, `record`, `rewind`, `fast_forward`, `f1`–`f6`,
`w1`–`w7`, `up`, `down`, `left`, `right`.

In evdev mode, jog uses `REL_DIAL`; shuttle accepts `ABS_THROTTLE` or legacy
axis `0x1c`, matching Kdenlive's MCS3 decoder. Native USB mode reads the
registers below. No unverified shuttle range is imposed.
On orderly shutdown, unplug, or an input queue overflow, the OSC bridge
attempts releases for tracked held buttons and a neutral shuttle value. UDP
delivery is not guaranteed. Input queue overflow stops the reader with an
error; the GUI clears its controls and reconnects to resynchronize.

## SuperCollider

The `--supercollider` mode sends relative jog ticks and outer-ring state to the
`MCS3` class. The jog reports movement, direction, and estimated speed. The
outer shuttle ring reports direction and requested speed when its position
changes; holding it still sends no repeats. Neither an absolute wheel position
nor an accumulated tick total is sent over OSC.

For a new Linux installation, link the class into your user extensions from
the project directory. This is a local extension; no Quark installation is needed.

```sh
mkdir -p "$HOME/.local/share/SuperCollider/Extensions"
ln -s "$PWD/supercollider/MCS3.sc" "$HOME/.local/share/SuperCollider/Extensions/MCS3.sc"
```

The link makes subsequent class edits available after recompiling. If your
installation uses a different extension directory, evaluate
`Platform.userExtensionDir` in SuperCollider and use that path instead.
Choose **Language > Recompile Class Library** after installing or editing
`MCS3.sc`. Then open [`supercollider/example.scd`](supercollider/example.scd)
and evaluate the entire file. It creates the receiver with jog, shuttle, and
button callbacks, plus examples of one action per jog tick and a Play action.
No audio server is needed.

Create the SuperCollider receiver before starting the Python bridge so it
receives the initial controller state. Close the Python GUI tester, since only
one program can read the USB controller at a time, then run:

```sh
.venv/bin/python mcs3_osc.py --supercollider
```

This mode defaults to `127.0.0.1:57120`; `--host` and `--port` override it.
For terminal inspection without OSC, add `--monitor`.

If a bridge from an earlier version is running, stop it with **Ctrl-C** and
restart the command above. The new default is `--shuttle-mode rate`; remove
any explicit `--shuttle-mode ticks` to use it. This Python setting takes effect
on restart and does not require recompiling the SuperCollider class.

The example defines these helpers:

```supercollider
~mcs3Status.value; // Print the latest jog, shuttle, and Play state.
~mcs3Stop.value;   // Free this receiver.
```

Rerunning the example safely replaces the previous receiver. Restart the
bridge afterward to send its initial state again, or move the controls to
produce fresh updates. The example's helper names are not class methods;
they are available after evaluating that file.

| OSC address | Arguments in SuperCollider mode |
| --- | --- |
| `/mcs3/jog` | Signed ticks, direction, speed in ticks/second |
| `/mcs3/shuttle` | Zero ticks, direction, requested speed in ticks/second (on state changes) |
| `/mcs3/button/<name>` | State: 1 press, 0 release, 2 repeat |

Ticks are signed batches: `-3` means three ticks down, `+2` means two ticks up.
Direction is `-1`, `0`, or `+1`. Speed is a nonnegative floating-point value.
For example, `/mcs3/jog -3 -1 30.0` carries three downward ticks, negative
direction, and an estimated speed of 30 ticks/second. A zero-tick message can
update speed/direction without moving anything. `[0, 0, 0.0]` means stopped.
The sign follows the device's reported direction; physical clockwise versus
positive has not yet been labelled in a hardware test.

Jog ticks reflect measured wheel movement. Speed is estimated over a 100 ms
window and resets after 150 ms without movement. The outer shuttle ring sends
direction and requested speed only when its position changes. Holding it still
sends no repeated messages; returning it to center sends `[0, 0, 0.0]` once.
The bridge also reports its initial state and clears an active state on exit.
The ticks field is zero in this default `--shuttle-mode rate` mode.

For example, with the default shuttle rate:

| Outer-ring action | OSC message |
| --- | --- |
| Turn to positive level 2 | `/mcs3/shuttle 0 1 40.0` |
| Hold at that position | No message |
| Turn to negative level 1 | `/mcs3/shuttle 0 -1 20.0` |
| Return to center | `/mcs3/shuttle 0 0 0.0` |

The class retains the latest `shuttleDirection` and `shuttleSpeed` while the
ring is held. Silence means the state is unchanged; use the zero state to
detect center. `shuttleAction` still receives three arguments
`|ticks, direction, speed|`; ignore `ticks` in this default state mode.

The shuttle's default rate is 20 ticks/second per hardware level, configurable
with `--shuttle-rate`. This is an application mapping, not a measured wheel
speed. Continuous shuttle ticks are available explicitly with
`--shuttle-mode ticks`; scheduler stalls are bounded to avoid replaying a long
burst of delayed ticks in that mode.

Free the receiver when finished:

```supercollider
~mcs3.free;
```

The callbacks survive CmdPeriod (**Ctrl+.** on Linux). Each instance owns its
responders, and `.free` removes only that instance's callbacks. Evaluating the
whole example leaves the receiver running; its optional replacement and stop
commands are commented out. The class uses SuperCollider's
[OSCFunc](https://doc.sccode.org/Classes/OSCFunc.html) receivers.

Without `--supercollider`, the original single-value OSC format and port 8000
remain available. Recordings made with `--capture` still contain the native
decoded controls, including shuttle position; the OSC motion format is a
separate output conversion.

## Protocol evidence and remaining questions

- [JLCooper legacy downloads](https://www.jlcooper.com/_php/downloads.php?op=legacydl).
- [Original Windows package](https://www.jlcooper.com/_legacydl/MCS3_Series/mcs3_install_package.zip):
  driver INF explicitly matches `USB\VID_0760&PID_0001`.
- [Kdenlive's Linux media controller code](https://github.com/KDE/kdenlive/blob/30107946f0581bed8488223494edb7554bc1f073/src/lib/external/media_ctrl/mediactrl.c):
  explicit MCS3 ID, 22 button assignments, and signed jog/shuttle handling.
- [Kino's jog/shuttle documentation](https://github.com/simone-85/kino-dv/blob/58e3d2e9ec8fbe60d71c1c0386c6635bf687522d/README_jogshuttle)
  describes Linux HID/input support and explicitly lists the MCS3.
- [Original Mac package](https://www.jlcooper.com/_legacydl/MCS3_Series/Install_MCS3_USB_3.8.dmg)
  contains a 3.8.6 driver whose USB read routines are the basis of the native backend.

Installers were inspected without running them. Mac driver disassembly shows
8-byte vendor control reads with request type `0xc2`, request `0x02`, index
zero and the register in `wValue`; useful data is response byte 1. Status
register `0x44` has changed flags: bit 0 buttons (`0x47`/`0x48`/`0x49`), bit 1
jog (`0x45`), bit 2 shuttle (`0x46`). No model-specific initialization write
was found. `mcs3_usb.py` implements these reads with exact device selection,
eight-byte response validation, and no configuration/reset/output commands.
The reader holds a per-device process lock to prevent two copies consuming
the shared status flags at once. All reads in a polling cycle must succeed
before decoder state is updated.

Button register bits, least to most significant:

| Register | Bit 0 through bit 7 |
| --- | --- |
| `0x47` | W3, F2, F4, F5, F6, F3, W4, F1 |
| `0x48` | Fast Forward, Stop, Play, Record, unused, W1, W2, Rewind |
| `0x49` | W5, W6, Down, Right, Up, W7, Left, unused |

The Mac driver treats buttons as active high and shuttle as signed seven-bit.
It differences the jog counter modulo 128, but its special handling of raw
zero remains a question for real captures. This implementation treats zero
as a valid counter position, uses the first sample as a baseline, and does
not generate a spurious movement on connection. This differs deliberately
from the old driver's zero-skipping behavior. Live testing confirmed motion
in both directions and wraparound (for example raw 254 to 1 decoded as +3).
The seven-bit delta convention assumes fewer than 64 counts of motion between
samples; the capture does not establish behavior at every possible wheel speed.

The original serial/hidraw SysEx modes remain only for explicit experimentation
(`--transport serial` or `--transport hidraw`, plus `--device`). Their
`F0 15 10 <group> <value> F7` framing and 9600-baud serial default are unverified
for this hardware. They are not the default USB path. No LED output is implemented.

## Development

| File | Purpose |
| --- | --- |
| `mcs3_usb.py` | Native USB register reader and state decoder |
| `mcs3_evdev.py` | Linux input-event backend and shared control names |
| `mcs3_test.py` | Tkinter controller tester and register capture |
| `mcs3_osc.py` | Terminal monitor and OSC bridge |
| `mcs3_motion.py` | Relative jog motion/speed, shuttle state, and optional shuttle ticks |
| `mcs3_probe.py` | Read-only USB discovery and diagnostics |
| `supercollider/` | MCS3 receiver class, examples, and integration checks |
| `test_mcs3_*.py` | Automated decoding, transport, and discovery checks |
| `70-mcs3.rules` | Device-specific desktop USB/input access |

Keep virtual environments, Python caches, and local recordings out of commits;
the supplied `.gitignore` excludes them. Store recordings under `captures/`.
Future protocol work includes identifying LED commands, checking jog behavior
through raw zero and at higher speeds, and measuring the full shuttle range.

Run the automated checks without a connected controller:

```sh
.venv/bin/python -m unittest -v
.venv/bin/python mcs3_test.py --demo --smoke-test
# Requires sclang on PATH; sends real Python OSC messages to an isolated receiver:
.venv/bin/python supercollider/test_receiver.py
```

Tests cover input decoding, native USB register order, short responses,
counter wrap, process locking, discovery/selection, disconnect cleanup,
capture formats, USB topology and the retained legacy parser. Motion checks
verify jog speed/idle behavior and shuttle state updates, silence while held,
reversal, return to center, and optional continuous ticks. The SuperCollider
integration check sends real Python OSC packets to the compiled class and
checks callbacks, all buttons, filtering, and cleanup. Both real waiting mode
and simulated GUI mode were smoke-tested. Software checks do not replace a
live controller test.

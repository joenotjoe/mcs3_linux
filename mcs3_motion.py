"""Convert MCS3 inputs to relative motion messages for SuperCollider.

Both axes send ``[signed_ticks, direction, speed]``. Direction is -1, 0 or
1, and speed is a nonnegative number of ticks per second. No absolute
position or accumulated tick total appears on the wire.

Jog speed estimates the tick count in a fixed trailing window, divided by
that window's duration. The first event therefore has a finite, useful
estimate without dividing by an almost-zero time since startup. The window
resets on reversal or idle. Shuttle speed maps the internally held ring
position to a configurable tick rate, reported only when the ring changes.
Call ``poll`` regularly, even while no hardware events arrive, for jog idle
notifications and optional continuous shuttle ticks.
"""

from __future__ import annotations

from collections import deque
import math
import time
from typing import Callable

from mcs3_evdev import ControlEvent


OSCValue = int | list[int | float]
OSCMessage = tuple[str, OSCValue]


def _direction(value: int) -> int:
    return (value > 0) - (value < 0)


class MotionEncoder:
    """Stateful, transport-independent motion conversion.

    ``jog_window``, ``jog_idle`` and ``max_interval`` are seconds.
    ``shuttle_rate`` is ticks/second per unit of ring displacement. At most
    ``max_interval`` seconds of shuttle motion are generated per call;
    elapsed time beyond that is discarded after a scheduler stall.
    The default ``shuttle_ticks=False`` sends only direction/rate changes,
    with zero ticks. Set it to True to generate ticks while the ring is held.

    An injected monotonic ``clock`` or explicit ``now`` values make timing
    deterministic. All calls must use the same nondecreasing time domain.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        jog_window: float = 0.1,
        jog_idle: float = 0.15,
        shuttle_rate: float = 20.0,
        shuttle_ticks: bool = False,
        max_interval: float = 0.1,
    ) -> None:
        for name, value in (
            ("jog_window", jog_window), ("jog_idle", jog_idle),
            ("shuttle_rate", shuttle_rate), ("max_interval", max_interval),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite")
        self.clock = clock
        self.jog_window = float(jog_window)
        self.jog_idle = float(jog_idle)
        self.shuttle_rate = float(shuttle_rate)
        self.shuttle_ticks = shuttle_ticks
        self.max_interval = float(max_interval)
        self._last_time: float | None = None
        self._jog_samples: deque[tuple[float, int]] = deque()
        self._jog_count = 0
        self._jog_direction = 0
        self._jog_last: float | None = None
        self._shuttle_position = 0
        self._shuttle_fraction = 0.0
        self._shuttle_last: float | None = None
        self._shuttle_initialized = False
        self._held_buttons: set[str] = set()

    def _timestamp(self, now: float | None) -> float:
        value = float(self.clock() if now is None else now)
        if not math.isfinite(value):
            raise ValueError("time must be finite")
        if self._last_time is not None and value < self._last_time:
            raise ValueError("time must be nondecreasing")
        self._last_time = value
        return value

    @staticmethod
    def _motion(control: str, ticks: int, direction: int, speed: float) -> OSCMessage:
        return f"/mcs3/{control}", [ticks, direction, float(speed)]

    def _clear_jog(self) -> None:
        self._jog_samples.clear()
        self._jog_count = 0
        self._jog_direction = 0
        self._jog_last = None

    def _advance(self, now: float) -> list[OSCMessage]:
        messages: list[OSCMessage] = []
        if self._jog_last is not None and now - self._jog_last >= self.jog_idle:
            self._clear_jog()
            messages.append(self._motion("jog", 0, 0, 0.0))

        if self._shuttle_last is not None:
            elapsed = min(now - self._shuttle_last, self.max_interval)
            self._shuttle_last = now
            if self.shuttle_ticks and self._shuttle_position:
                speed = abs(self._shuttle_position) * self.shuttle_rate
                amount = self._shuttle_fraction + speed * elapsed
                # Floating point arithmetic must not lose whole ticks at
                # boundaries such as ten 0.01-second updates at 100 Hz.
                ticks = math.floor(amount + 1e-9)
                self._shuttle_fraction = max(0.0, amount - ticks)
                if ticks:
                    direction = _direction(self._shuttle_position)
                    messages.append(self._motion("shuttle", ticks * direction, direction, speed))
        return messages

    def feed(self, event: ControlEvent, now: float | None = None) -> list[OSCMessage]:
        """Consume an input; first advance timers up to its arrival time.

        In optional continuous-tick mode, a shuttle release/reversal can
        include ticks for the preceding held interval before its new state.
        No old fractional motion survives a reversal or return to center.
        """
        stamp = self._timestamp(now)
        messages = self._advance(stamp)
        if event.control == "jog":
            if not event.value:
                return messages  # Zero movement does not keep the jog alive.
            direction = _direction(event.value)
            if direction != self._jog_direction:
                self._clear_jog()
            cutoff = stamp - self.jog_window
            while self._jog_samples and self._jog_samples[0][0] <= cutoff:
                self._jog_count -= self._jog_samples.popleft()[1]
            self._jog_samples.append((stamp, abs(event.value)))
            self._jog_count += abs(event.value)
            self._jog_direction = direction
            self._jog_last = stamp
            messages.append(self._motion("jog", event.value, direction, self._jog_count / self.jog_window))
        elif event.control == "shuttle":
            previous = self._shuttle_position
            if not self._shuttle_initialized or event.value != previous:
                if _direction(event.value) != _direction(previous):
                    self._shuttle_fraction = 0.0
                self._shuttle_position = event.value
                self._shuttle_last = stamp
                self._shuttle_initialized = True
                messages.append(self._motion(
                    "shuttle", 0, _direction(event.value), abs(event.value) * self.shuttle_rate,
                ))
        else:
            if event.value:
                self._held_buttons.add(event.control)
            else:
                self._held_buttons.discard(event.control)
            messages.append((event.address, event.value))
        return messages

    def poll(self, now: float | None = None) -> list[OSCMessage]:
        """Generate pending shuttle ticks and one jog stop after inactivity."""
        return self._advance(self._timestamp(now))

    def stop(self) -> list[OSCMessage]:
        """Release held controls without generating any further motion.

        Safe to call repeatedly on disconnect/exit. This also resets the
        converter for a subsequent connection; it owns no external resources.
        """
        messages: list[OSCMessage] = [
            (ControlEvent(control, 0).address, 0) for control in sorted(self._held_buttons)
        ]
        self._held_buttons.clear()
        if self._jog_direction:
            messages.append(self._motion("jog", 0, 0, 0.0))
        self._clear_jog()
        if self._shuttle_position:
            messages.append(self._motion("shuttle", 0, 0, 0.0))
        self._shuttle_position = 0
        self._shuttle_fraction = 0.0
        self._shuttle_last = None
        self._shuttle_initialized = False
        return messages

    close = stop

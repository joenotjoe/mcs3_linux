import math
import unittest

from mcs3_evdev import BUTTONS, ControlEvent
from mcs3_motion import MotionEncoder


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class MotionTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.encoder = MotionEncoder(clock=self.clock)

    def feed(self, control, value, now):
        self.clock.now = now
        return self.encoder.feed(ControlEvent(control, value))

    def poll(self, now):
        self.clock.now = now
        return self.encoder.poll()

    def test_buttons_preserve_addresses_values_and_release_on_stop(self):
        for name in BUTTONS.values():
            for value in (1, 2, 0):
                self.assertEqual(self.feed(name, value, 0), [(f"/mcs3/button/{name}", value)])
        self.feed("play", 1, 0)
        self.feed("f1", 1, 0)
        self.assertEqual(self.encoder.stop(), [("/mcs3/button/f1", 0), ("/mcs3/button/play", 0)])
        self.assertEqual(self.encoder.stop(), [])

    def test_jog_sends_relative_ticks_direction_and_windowed_speed(self):
        self.assertEqual(self.feed("jog", 2, 0), [("/mcs3/jog", [2, 1, 20.0])])
        self.assertEqual(self.feed("jog", 3, 0.05), [("/mcs3/jog", [3, 1, 50.0])])
        self.assertEqual(self.feed("jog", 1, 0.11), [("/mcs3/jog", [1, 1, 40.0])])

    def test_jog_reversal_clears_rate_history_even_at_same_timestamp(self):
        self.feed("jog", 12, 0)
        self.assertEqual(self.feed("jog", -1, 0), [("/mcs3/jog", [-1, -1, 10.0])])
        self.assertEqual(self.feed("jog", 2, 0), [("/mcs3/jog", [2, 1, 20.0])])

    def test_jog_idle_stops_once_zero_does_not_refresh_and_restart_is_finite(self):
        self.assertEqual(self.feed("jog", 0, 0), [])
        self.feed("jog", 5, 0)
        self.assertEqual(self.feed("jog", 0, 0.14), [])
        self.assertEqual(self.poll(0.15), [("/mcs3/jog", [0, 0, 0.0])])
        self.assertEqual(self.poll(1), [])
        self.assertEqual(self.feed("jog", -2, 100), [("/mcs3/jog", [-2, -1, 20.0])])

    def test_feed_also_runs_idle_timer_without_intermediate_poll(self):
        self.feed("jog", 5, 0)
        self.assertEqual(self.feed("jog", 1, 1), [
            ("/mcs3/jog", [0, 0, 0.0]), ("/mcs3/jog", [1, 1, 10.0]),
        ])

    def test_shuttle_hold_generates_ticks_and_center_cancels_remainder(self):
        self.encoder = MotionEncoder(clock=self.clock, shuttle_ticks=True)
        self.assertEqual(self.feed("shuttle", 1, 0), [("/mcs3/shuttle", [0, 1, 20.0])])
        self.assertEqual(self.poll(0.02), [])
        self.assertEqual(self.poll(0.05), [("/mcs3/shuttle", [1, 1, 20.0])])
        self.assertEqual(self.poll(0.09), [])  # 0.8 tick carried.
        self.assertEqual(self.feed("shuttle", 0, 0.09), [("/mcs3/shuttle", [0, 0, 0.0])])
        self.assertEqual(self.poll(1), [])
        self.feed("shuttle", 1, 1)
        self.assertEqual(self.poll(1.02), [])  # Previous fraction is gone.
        self.assertEqual(self.poll(1.05), [("/mcs3/shuttle", [1, 1, 20.0])])

    def test_shuttle_reversal_clears_fraction_and_direction_is_current(self):
        self.encoder = MotionEncoder(clock=self.clock, shuttle_ticks=True)
        self.feed("shuttle", 1, 0)
        self.assertEqual(self.poll(0.04), [])
        self.assertEqual(self.feed("shuttle", -1, 0.04), [("/mcs3/shuttle", [0, -1, 20.0])])
        self.assertEqual(self.poll(0.05), [])
        self.assertEqual(self.poll(0.09), [("/mcs3/shuttle", [-1, -1, 20.0])])

    def test_shuttle_speed_change_integrates_old_rate_then_new_rate(self):
        self.encoder = MotionEncoder(clock=self.clock, shuttle_ticks=True)
        self.feed("shuttle", 1, 0)
        self.assertEqual(self.feed("shuttle", 3, 0.05), [
            ("/mcs3/shuttle", [1, 1, 20.0]), ("/mcs3/shuttle", [0, 1, 60.0]),
        ])
        self.assertEqual(self.poll(0.1), [("/mcs3/shuttle", [3, 1, 60.0])])

    def test_scheduler_jitter_preserves_total_and_stall_does_not_replay(self):
        encoder = MotionEncoder(shuttle_rate=100, shuttle_ticks=True, max_interval=0.1)
        encoder.feed(ControlEvent("shuttle", -1), now=0)
        ticks = []
        for now in (0.007, 0.026, 0.051, 0.059, 0.083, 0.1):
            ticks.extend(value[0] for _, value in encoder.poll(now=now))
        self.assertEqual(sum(ticks), -10)
        self.assertEqual(encoder.poll(now=5), [("/mcs3/shuttle", [-10, -1, 100.0])])
        self.assertEqual(encoder.poll(now=5), [])
        self.assertEqual(encoder.poll(now=5.01), [("/mcs3/shuttle", [-1, -1, 100.0])])

    def test_shuttle_default_sends_only_changes_including_reversal_and_center(self):
        encoder = MotionEncoder(shuttle_rate=12.5)
        self.assertEqual(encoder.feed(ControlEvent("shuttle", -4), now=0), [
            ("/mcs3/shuttle", [0, -1, 50.0]),
        ])
        self.assertEqual(encoder.poll(now=10), [])
        self.assertEqual(encoder.feed(ControlEvent("shuttle", -4), now=20), [])
        self.assertEqual(encoder.feed(ControlEvent("shuttle", -2), now=30), [
            ("/mcs3/shuttle", [0, -1, 25.0]),
        ])
        self.assertEqual(encoder.feed(ControlEvent("shuttle", 2), now=40), [
            ("/mcs3/shuttle", [0, 1, 25.0]),
        ])
        self.assertEqual(encoder.poll(now=50), [])
        self.assertEqual(encoder.feed(ControlEvent("shuttle", 0), now=60), [
            ("/mcs3/shuttle", [0, 0, 0.0]),
        ])
        self.assertEqual(encoder.feed(ControlEvent("shuttle", 0), now=70), [])
        self.assertEqual(encoder.poll(now=80), [])

    def test_initial_center_is_sent_once(self):
        self.assertEqual(self.feed("shuttle", 0, 0), [("/mcs3/shuttle", [0, 0, 0.0])])
        self.assertEqual(self.feed("shuttle", 0, 1), [])

    def test_cleanup_stops_active_axes_once_without_emitting_extra_ticks(self):
        self.feed("jog", -3, 0)
        self.feed("shuttle", 2, 0)
        self.clock.now = 100
        self.assertEqual(self.encoder.close(), [
            ("/mcs3/jog", [0, 0, 0.0]), ("/mcs3/shuttle", [0, 0, 0.0]),
        ])
        self.assertEqual(self.encoder.close(), [])
        self.assertEqual(self.poll(100), [])

    def test_axis_payloads_are_three_values_with_finite_nonnegative_speed(self):
        messages = []
        for control, value, now in (("jog", 29, 0), ("jog", 22, 0.01),
                                    ("jog", -3, 0.02), ("shuttle", -13, 0.02)):
            messages.extend(self.feed(control, value, now))
        messages.extend(self.poll(0.1))
        messages.extend(self.encoder.stop())
        for address, payload in messages:
            self.assertIn(address, ("/mcs3/jog", "/mcs3/shuttle"))
            self.assertEqual(len(payload), 3)
            ticks, direction, speed = payload
            self.assertIs(type(ticks), int)
            self.assertIs(type(direction), int)
            self.assertIs(type(speed), float)
            self.assertIn(direction, (-1, 0, 1))
            self.assertTrue(math.isfinite(speed))
            self.assertGreaterEqual(speed, 0)
            if ticks:
                self.assertEqual(direction, 1 if ticks > 0 else -1)

    def test_invalid_parameters_and_nonmonotonic_time_rejected(self):
        for name in ("jog_window", "jog_idle", "shuttle_rate", "max_interval"):
            for value in (0, -1, math.inf, math.nan):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    MotionEncoder(**{name: value})
        self.poll(1)
        with self.assertRaisesRegex(ValueError, "nondecreasing"):
            self.poll(0)
        with self.assertRaisesRegex(ValueError, "finite"):
            self.poll(math.nan)


if __name__ == "__main__":
    unittest.main()

import importlib
import os
import sys
import unittest
from concurrent.futures import Future
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import core
from core.scroll_edge_macos import ScrollEdgeMonitor, _edge
from core import scroll_edge_macos
from core.smooth_scroll import ScrollMotion, enabled_for_app, scroll_settings


class SmoothScrollTests(unittest.TestCase):
    def test_worker_never_hit_tests_own_qt_window_or_an_unknown_owner(self):
        with patch.object(scroll_edge_macos, "_bindings") as bindings:
            for pid in (None, 0, os.getpid()):
                with patch.object(scroll_edge_macos, "_window_owner", return_value=pid):
                    self.assertIsNone(scroll_edge_macos.vertical_edge((20, 50)))
            bindings.assert_not_called()

    def test_hit_test_is_scoped_to_the_external_window_owner(self):
        ax, cf = MagicMock(), MagicMock()
        pid = os.getpid() + 1
        ax.AXUIElementCopyElementAtPosition.return_value = -25212
        with (patch.object(scroll_edge_macos, "_window_owner", return_value=pid),
              patch.object(scroll_edge_macos, "_bindings", return_value=(ax, cf))):
            self.assertIsNone(scroll_edge_macos.vertical_edge((23, 50)))
        ax.AXUIElementCreateApplication.assert_called_once_with(pid)
        ax.AXUIElementCreateSystemWide.assert_not_called()
        application = ax.AXUIElementCreateApplication.return_value
        self.assertEqual(ax.AXUIElementCopyElementAtPosition.call_args.args[:3], (application, 23, 50))
        cf.CFRelease.assert_called_once_with(application)

    def test_boundary_discards_coast_before_starting_small_pulse(self):
        for direction in (-1, 1):
            motion = ScrollMotion(scroll_settings({"speed_gain": 10}))
            motion.add(direction * 150, 0, 0)
            motion.advance(.02)
            motion.rebound(.03)
            self.assertEqual(motion.advance(.06), (0, 0))
            frames = [motion.advance(.07 + i / 120)[0] for i in range(8)]
            self.assertEqual(sum(frames), direction * 12)
            self.assertFalse(motion.active)

    def test_reversing_while_rebound_is_queued_resumes_normal_glide(self):
        motion = ScrollMotion(scroll_settings())
        motion.add(80, 0, 0)
        motion.rebound(.01)
        motion.add(-1, 0, .02)
        frames = [motion.advance(.02 + i / 60)[0] for i in range(1, 61)]
        self.assertLess(frames[0], 0)
        self.assertEqual(sum(frames), -89)

    def test_normalized_and_explicit_scrollbar_ranges(self):
        self.assertEqual(_edge(0, None, None), 1)
        self.assertEqual(_edge(.5, None, None), 0)
        self.assertEqual(_edge(1, None, None), -1)
        self.assertEqual(_edge(1, 0, 100), 0)
        self.assertEqual(_edge(100, 0, 100), -1)
        for args in [(None, None, None), (0, 0, 0), (0, 0, None), (15, None, None)]:
            self.assertIsNone(_edge(*args))

    def test_defaults_and_invalid_config(self):
        self.assertEqual(scroll_settings(), {
            "enabled": False, "elastic": True, "overrides": {}, "min_step": 33.6,
            "speed_gain": 2.7, "duration": 4.3,
        })
        cfg = scroll_settings({"enabled": "yes", "min_step": -1,
                               "speed_gain": 22, "duration": float("nan"),
                               "overrides": {"invalid": "yes"}})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["overrides"], {})
        self.assertEqual((cfg["min_step"], cfg["speed_gain"], cfg["duration"]), (1, 10, 4.3))

    def test_override_order_and_global_fallback(self):
        cfg = scroll_settings({"overrides": {"com.Editor": True, "com.child": False}})
        self.assertTrue(enabled_for_app(cfg, ("com.editor",)))
        self.assertFalse(enabled_for_app(cfg, ("com.child", "com.Editor")))
        self.assertFalse(enabled_for_app(cfg, ("com.other",)))
        cfg["enabled"] = True
        self.assertTrue(enabled_for_app(cfg, ()))
        self.assertFalse(enabled_for_app(cfg, ("com.child",)))

    def test_interpolates_and_conserves_rounded_distance_across_frame_rates(self):
        for hz in (60, 120):
            motion = ScrollMotion(scroll_settings())
            motion.add(1, -50, 0)
            motion.add(80, 0, 0.001)
            frames = []
            for tick in range(1, 2 * hz + 1):
                frames.append(motion.advance(tick / hz))
                if not motion.active:
                    break
            self.assertFalse(motion.active)
            self.assertGreater(len(frames), 5)
            self.assertGreater(max(v for v, _ in frames), frames[-1][0])
            self.assertEqual(sum(v for v, _ in frames), 301)
            self.assertEqual(sum(h for _, h in frames), -135)

    def test_glide_ramps_up_then_retains_travel_after_first_100_ms(self):
        for hz in (60, 120):
            motion = ScrollMotion(scroll_settings({
                "min_step": 38.5, "speed_gain": 2.8, "duration": 4.3,
            }))
            motion.add(10, 0, 0)
            frames = [motion.advance(i / hz)[0] for i in range(1, hz + 1)]
            self.assertGreater(max(frames), frames[0])
            self.assertTrue(all(step >= 0 for step in frames))
            self.assertEqual(sum(frames), 106)
            self.assertGreater(sum(frames[hz // 10:]), 78)
            self.assertFalse(motion.active)

    def test_single_tick_matches_measured_glide_at_60_hz(self):
        motion = ScrollMotion(scroll_settings())
        motion.add(1, 0, 0)
        frames = [motion.advance(i / 60)[0] for i in range(1, 61)]
        # Cumulative displacement at 100 ms intervals, measured from wheel input.
        for i, target in enumerate((22, 47, 64, 75, 81, 85, 87, 88), start=1):
            self.assertAlmostEqual(sum(frames[:6 * i]), target, delta=1)
        self.assertEqual(frames[48], 1)
        self.assertEqual(max(frames), 5)
        self.assertEqual(sum(frames), 89)
        self.assertFalse(motion.active)

    def test_fast_ticks_accelerate_only_small_deltas(self):
        def travel(delta, gap):
            motion = ScrollMotion(scroll_settings({"min_step": 30, "speed_gain": 1}))
            motion.add(delta, 0, 0)
            motion.add(delta, 0, gap)
            return motion.pending[0]

        self.assertEqual(travel(1, .12), 60)
        self.assertEqual(travel(1, .06), 75)
        self.assertEqual(travel(90, .06), 180)
        self.assertEqual(travel(90, .12), 180)

    def test_frame_stall_cannot_discharge_the_whole_glide(self):
        motion = ScrollMotion(scroll_settings())
        motion.add(10, 0, 0)
        self.assertLess(motion.advance(0.4)[0], 35)
        self.assertTrue(motion.active)

    def test_duration_and_reversal(self):
        short = ScrollMotion(scroll_settings({"duration": 1}))
        long = ScrollMotion(scroll_settings({"duration": 5}))
        for motion in (short, long):
            motion.add(100, 0, 0)
        self.assertGreater(short.advance(0.02)[0], long.advance(0.02)[0])
        long.add(-1, 0, 0.02)
        self.assertLessEqual(long.advance(0.03)[0], 0)
        self.assertLess(long.advance(0.04)[0], 0)

    def test_isolated_reverse_tick_after_fast_spin_only_brakes(self):
        for sign in (-1, 1):
            motion = ScrollMotion(scroll_settings())
            # Measured sequence from an MX Anywhere 3S, relative to the
            # first of the last four same-direction wheel events.
            for ms in (0, 31, 82, 126):
                motion.add(sign * 8, 0, ms / 1000)
                self.assertGreater(motion.advance(ms / 1000 + .016)[0] * sign, 0)
            motion.add(-sign, 0, .184)
            self.assertFalse(motion.active)
            self.assertEqual(motion.advance(.20), (0, 0))
            motion.add(-sign, 0, .21)
            self.assertLess(motion.advance(.23)[0] * sign, 0)

    def test_deliberate_reversals_still_move_on_the_first_tick(self):
        for count, spacing, pause, delta in [
            (3, .03, .04, -1), (5, .14, .05, -1),
            (6, .04, .12, -1), (5, .04, .05, -60),
        ]:
            motion = ScrollMotion(scroll_settings())
            for i in range(count):
                motion.add(1, 0, i * spacing)
            now = (count - 1) * spacing + pause
            motion.add(delta, 0, now)
            self.assertLess(motion.advance(now + .02)[0], 0)


class MacScrollTapTests(unittest.TestCase):
    """Run the actual tap callback with a simulated clock and no system input."""

    def setUp(self):
        q = self.q = MagicMock()
        for index, name in enumerate(("Command", "Alternate", "Control", "Shift", "SecondaryFn")):
            setattr(q, "kCGEventFlagMask" + name, 1 << index)
        q.CGEventGetFlags.return_value = 0
        q.CGEventGetLocation.return_value = (27, 60)
        q.CGEventSourceFlagsState.return_value = 0
        q.CGEventGetIntegerValueField.side_effect = lambda e, field: e.get(field, 0)
        q.CGEventSetIntegerValueField.side_effect = lambda e, field, value: e.update({field: value})
        q.CGEventCreateScrollWheelEvent.side_effect = lambda *args: {"pixels": args[-2:]}
        modules = patch.dict(sys.modules, {
            "Quartz": q, "objc": SimpleNamespace(autorelease_pool=nullcontext),
            "Foundation": MagicMock(),
        })
        modules.start()
        self.addCleanup(modules.stop)
        with patch.object(core, "mouse_hook_macos", None, create=True):
            sys.modules.pop("core.mouse_hook_macos", None)
            self.module = importlib.import_module("core.mouse_hook_macos")
        self.hook = self.module.MouseHook()
        lookup = patch.object(self.module, "chrome_at_point", return_value=None)
        self.chrome_at_point = lookup.start()
        self.addCleanup(lookup.stop)
        self.hook._connected_device = object()
        self.hook._running = True
        self.hook.configure_smooth_scroll({"enabled": True}, ())
        self.event = {q.kCGScrollWheelEventPointDeltaAxis1: 8}
        self.clock = MagicMock(return_value=0)
        clock_patch = patch.object(self.module, "time", SimpleNamespace(monotonic=self.clock))
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def tap(self, event):
        return self.hook._event_tap_callback(None, self.q.kCGEventScrollWheel, event, None)

    def frame(self):
        self.clock.return_value += 0.02
        self.hook._scroll_frame(self.hook._scroll_timer)

    def drain(self):
        for _ in range(100):
            if self.hook._scroll_timer is None:
                return
            self.frame()
        self.fail("Scroll timer did not stop")

    def posted(self):
        return [call.args[1] for call in self.q.CGEventPost.call_args_list]

    def monitor_edge(self, value):
        self.q.CGEventGetLocation.return_value = (27, 60)
        monitor = self.hook._scroll_edges = ScrollEdgeMonitor()
        self.addCleanup(monitor.close)
        worker = patch.object(monitor._worker, "submit")
        submit = worker.start()
        self.addCleanup(worker.stop)
        future = Future()
        future.set_result(value)
        submit.return_value = future
        return submit

    def test_free_spin_stops_at_bottom_and_reverses_immediately(self):
        self.monitor_edge(-1)
        down = {self.q.kCGScrollWheelEventPointDeltaAxis1: -180}
        for _ in range(80):
            self.assertIsNone(self.tap(down))
            if self.hook._scroll_timer is not None:
                self.frame()
            else:
                self.clock.return_value += .02
        self.assertIsNone(self.hook._scroll_timer)
        events = self.posted()
        phase = self.q.kCGScrollWheelEventScrollPhase
        pulse = [e for e in events if phase in e]
        self.assertEqual(len(events), len(pulse) + 1)
        self.assertEqual([e["pixels"][0] for e in pulse], [-2] * 6 + [0])
        self.assertEqual(pulse[-1][phase], self.q.kCGScrollPhaseEnded)
        self.tap(self.event)
        self.frame()
        self.assertGreater(self.posted()[-1]["pixels"][0], 0)

    def test_top_rearms_after_pause_or_pointer_move(self):
        self.monitor_edge(1)
        self.tap(self.event)
        self.drain()
        self.tap(self.event)
        self.assertIsNone(self.hook._scroll_timer)
        self.clock.return_value += .4
        self.tap(self.event)
        self.assertIsNotNone(self.hook._scroll_timer)
        self.drain()
        self.q.CGEventGetLocation.return_value = (105, 60)
        self.tap(self.event)
        self.assertIsNotNone(self.hook._scroll_timer)

    def test_loading_more_content_releases_the_wheel(self):
        submit = self.monitor_edge(1)
        self.tap(self.event)
        self.drain()
        future = Future()
        future.set_result(0)
        submit.return_value = future
        for _ in range(4):
            self.clock.return_value += .04
            self.tap(self.event)
            if self.hook._scroll_timer is not None:
                break
        self.assertIsNotNone(self.hook._scroll_timer)

    def test_stale_reply_cannot_stop_another_application(self):
        submit = self.monitor_edge(1)
        self.tap(self.event)
        self.frame()
        submit.return_value = Future()  # unresponsive app
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.other",))
        self.tap(self.event)
        self.drain()
        self.assertEqual(sum(e["pixels"][0] for e in self.posted()[1:]), 89)

    def test_no_edge_query_for_horizontal_or_disabled_elasticity(self):
        submit = self.monitor_edge(1)
        self.tap({self.q.kCGScrollWheelEventPointDeltaAxis2: 10})
        self.drain()
        self.hook.configure_smooth_scroll({"enabled": True, "elastic": False}, ())
        self.tap(self.event)
        self.drain()
        submit.assert_not_called()
        self.chrome_at_point.assert_not_called()

    def test_unfocused_chrome_uses_momentum_without_repeated_window_lookups(self):
        query = self.monitor_edge(None)
        self.chrome_at_point.return_value = True
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.apple.finder",))
        for _ in range(12):
            self.tap(self.event)
            self.frame()
        self.drain()
        self.chrome_at_point.assert_called_once_with((27, 60))
        query.assert_not_called()
        self.assertEqual(self.posted()[-1][self.q.kCGScrollWheelEventMomentumPhase],
                         self.q.kCGMomentumScrollPhaseEnd)

    def test_chrome_focus_does_not_override_native_window_under_pointer(self):
        self.chrome_at_point.return_value = False
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.google.Chrome",))
        self.tap(self.event)
        self.drain()
        self.assertTrue(all(self.q.kCGScrollWheelEventMomentumPhase not in e for e in self.posted()))
        self.assertEqual(sum(e["pixels"][0] for e in self.posted()), 89)

    def test_moving_out_of_chrome_finishes_momentum_without_changing_focus(self):
        self.chrome_at_point.side_effect = [True, False]
        self.tap(self.event)
        for _ in range(8):
            self.frame()
        self.q.CGEventGetLocation.return_value = (500, 100)
        self.tap(self.event)
        self.frame()
        end, native = self.posted()[-2:]
        self.assertEqual(end[self.q.kCGScrollWheelEventMomentumPhase],
                         self.q.kCGMomentumScrollPhaseEnd)
        self.assertNotIn(self.q.kCGScrollWheelEventMomentumPhase, native)

    def test_chrome_uses_one_bounded_touch_then_momentum_during_free_spin(self):
        q = self.q
        query = self.monitor_edge(None)
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.google.Chrome",))
        for _ in range(30):
            self.tap(self.event)
            self.frame()
        self.drain()
        events = self.posted()
        gesture = q.kCGScrollWheelEventScrollPhase
        inertia = q.kCGScrollWheelEventMomentumPhase
        drag = [e for e in events if gesture in e]
        coast = [e for e in events if inertia in e]
        self.assertEqual(len(drag) + len(coast), len(events))
        self.assertEqual(sum(e["pixels"][0] for e in drag), 12)
        self.assertEqual([e[gesture] for e in drag], [
            q.kCGScrollPhaseBegan, *([q.kCGScrollPhaseChanged] * (len(drag) - 2)),
            q.kCGScrollPhaseEnded,
        ])
        self.assertEqual([e[inertia] for e in coast], [
            q.kCGMomentumScrollPhaseBegin,
            *([q.kCGMomentumScrollPhaseContinue] * (len(coast) - 2)),
            q.kCGMomentumScrollPhaseEnd,
        ])
        self.assertEqual(coast[-1]["pixels"], (0, 0))
        query.assert_not_called()

    def test_chrome_single_click_and_reversal(self):
        q = self.q
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.google.Chrome",))
        self.tap(self.event)
        self.drain()
        self.assertEqual(sum(e["pixels"][0] for e in self.posted()), 89)
        self.tap(self.event)
        for _ in range(8):
            self.frame()
        self.tap({q.kCGScrollWheelEventPointDeltaAxis1: -10})
        self.frame()
        end, start = self.posted()[-2:]
        self.assertEqual(end[q.kCGScrollWheelEventMomentumPhase], q.kCGMomentumScrollPhaseEnd)
        self.assertEqual(start[q.kCGScrollWheelEventScrollPhase], q.kCGScrollPhaseBegan)
        self.assertLess(start["pixels"][0], 0)

    def test_chrome_wheel_brake_ends_momentum_without_a_reverse_gesture(self):
        q = self.q
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.google.Chrome",))
        reverse = {q.kCGScrollWheelEventPointDeltaAxis1: -1}
        for _ in range(6):
            self.tap(self.event)
            self.frame()
            self.frame()
        self.tap(reverse)
        self.drain()
        self.assertEqual(self.posted()[-1][q.kCGScrollWheelEventMomentumPhase],
                         q.kCGMomentumScrollPhaseEnd)
        self.assertTrue(all(e["pixels"][0] >= 0 for e in self.posted()))
        self.tap(reverse)
        self.frame()
        self.assertLess(self.posted()[-1]["pixels"][0], 0)

    def test_chrome_interruptions_and_elasticity_off(self):
        q = self.q
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.google.Chrome",))
        self.tap(self.event)
        for _ in range(8):
            self.frame()
        self.tap({q.kCGScrollWheelEventIsContinuous: 1})
        self.assertEqual(self.posted()[-1][q.kCGScrollWheelEventMomentumPhase],
                         q.kCGMomentumScrollPhaseEnd)
        self.assertIsNone(self.hook._scroll_timer)
        q.CGEventPost.reset_mock()
        self.tap({q.kCGScrollWheelEventPointDeltaAxis2: 10})
        self.drain()
        self.hook.configure_smooth_scroll({"enabled": True, "elastic": False}, ("com.google.Chrome",))
        self.tap(self.event)
        self.drain()
        for event in self.posted():
            self.assertNotIn(q.kCGScrollWheelEventMomentumPhase, event)
            self.assertNotIn(q.kCGScrollWheelEventScrollPhase, event)

    def test_only_last_few_pixels_are_elastic_even_with_maximum_gain(self):
        q = self.q
        self.hook.configure_smooth_scroll({
            "enabled": True, "min_step": 100, "speed_gain": 10, "duration": 5,
        }, ())
        for _ in range(5):
            self.assertIsNone(self.tap(self.event))
            self.frame()
        self.drain()
        events = self.posted()
        self.assertNotIn(q.kCGScrollWheelEventScrollPhase, events[0])
        elastic = [e for e in events if q.kCGScrollWheelEventScrollPhase in e]
        self.assertLessEqual(sum(abs(e["pixels"][0]) for e in elastic), 12)
        phases = [e[q.kCGScrollWheelEventScrollPhase] for e in elastic]
        self.assertEqual(phases[0], q.kCGScrollPhaseBegan)
        self.assertEqual(phases[1:-1], [q.kCGScrollPhaseChanged] * (len(phases) - 2))
        self.assertEqual(phases[-1], q.kCGScrollPhaseEnded)
        self.assertEqual(events[-1]["pixels"], (0, 0))
        self.assertEqual(sum(e["pixels"][0] for e in events), round(973 * (1 + 4 * (1 + 5/6))))
        self.assertIs(self.tap(events[-1]), events[-1])

    def start_elastic_tail(self):
        self.tap(self.event)
        for _ in range(100):
            self.frame()
            if self.hook._scroll_gesture is not None:
                return
        self.fail("No elastic tail")

    def test_new_notch_closes_elastic_tail_before_main_scroll(self):
        q = self.q
        self.start_elastic_tail()
        self.tap(self.event)
        self.frame()
        end, resumed = self.posted()[-2:]
        self.assertEqual(end[q.kCGScrollWheelEventScrollPhase], q.kCGScrollPhaseCancelled)
        self.assertEqual(end["pixels"], (0, 0))
        self.assertNotIn(q.kCGScrollWheelEventScrollPhase, resumed)

    def test_app_change_cancels_open_gesture_without_moving_new_app(self):
        q = self.q
        self.start_elastic_tail()
        self.hook.configure_smooth_scroll({"enabled": True}, ("com.other",))
        self.drain()
        first, last = self.posted()[-2:]
        self.assertEqual(first[q.kCGScrollWheelEventScrollPhase], q.kCGScrollPhaseBegan)
        self.assertEqual(last[q.kCGScrollWheelEventScrollPhase], q.kCGScrollPhaseCancelled)
        self.assertEqual(last["pixels"], (0, 0))

    def test_horizontal_or_elastic_disabled_keeps_phaseless_smoothing(self):
        q = self.q
        self.tap({q.kCGScrollWheelEventPointDeltaAxis2: 8})
        self.drain()
        self.hook.configure_smooth_scroll({"enabled": True, "elastic": False}, ())
        self.tap(self.event)
        self.drain()
        events = self.posted()
        self.assertGreater(len(events), 4)
        self.assertTrue(all(q.kCGScrollWheelEventScrollPhase not in e for e in events))

    def test_pixel_frames_invert_once_and_do_not_reenter(self):
        q = self.q
        self.hook.invert_vscroll = True
        self.event[q.kCGScrollWheelEventPointDeltaAxis2] = 1
        self.assertIsNone(self.tap(self.event))
        self.frame()
        posted = q.CGEventPost.call_args.args[1]
        v, h = posted["pixels"]
        self.assertLess(v, 0)
        self.assertGreater(h, 0)
        self.assertIs(self.tap(posted), posted)
        self.hook.wheel_native_invert_active = True
        self.assertIsNone(self.tap({q.kCGScrollWheelEventPointDeltaAxis1: 8}))
        self.frame()
        self.assertGreater(q.CGEventPost.call_args.args[1]["pixels"][0], 0)

    def test_bypassed_inversion_preserves_line_and_pixel_magnitudes(self):
        q = self.q
        self.hook.invert_vscroll = True
        q.CGEventGetFlags.return_value = q.kCGEventFlagMaskCommand
        line = q.kCGScrollWheelEventDeltaAxis1
        fixed = q.kCGScrollWheelEventFixedPtDeltaAxis1
        point = q.kCGScrollWheelEventPointDeltaAxis1
        event = {line: 1, fixed: 65536, point: 10}

        def write_field(event, field, value):
            event[field] = value
            if field == line:  # Quartz recomputes these when line delta changes.
                event[fixed], event[point] = value * 65536, value * 8

        q.CGEventSetIntegerValueField.side_effect = write_field
        self.assertIs(self.tap(event), event)
        self.assertEqual(event, {line: -1, fixed: -65536, point: -10})
        self.assertIsNone(self.hook._scroll_timer)
        q.CGEventPost.assert_not_called()

    def test_trackpad_and_modifiers_do_not_smooth_and_interrupt_pending_frames(self):
        q = self.q
        for field in (q.kCGScrollWheelEventScrollPhase, q.kCGScrollWheelEventMomentumPhase,
                      q.kCGScrollWheelEventIsContinuous):
            self.assertIsNone(self.tap(self.event))
            gesture = {**self.event, field: 1}
            self.assertIs(self.tap(gesture), gesture)
            self.assertIsNone(self.hook._scroll_timer)
        for bit in range(5):
            q.CGEventGetFlags.return_value = 1 << bit
            self.assertIs(self.tap(self.event), self.event)
            self.assertIsNone(self.hook._scroll_timer)
        q.CGEventGetFlags.return_value = 0
        self.assertIsNone(self.tap(self.event))
        q.CGEventSourceFlagsState.return_value = q.kCGEventFlagMaskControl
        self.frame()
        self.assertIsNone(self.hook._scroll_timer)
        q.CGEventPost.assert_not_called()

    def test_disabled_app_disconnect_and_horizontal_actions(self):
        q = self.q
        self.hook.block(self.module.MouseEvent.HSCROLL_RIGHT)
        self.assertIsNone(self.tap({q.kCGScrollWheelEventFixedPtDeltaAxis2: 65536}))
        self.assertFalse(self.hook._dispatch_queue.empty())
        self.assertIsNone(self.hook._scroll_timer)
        self.assertIsNone(self.tap(self.event))
        self.hook._connected_device = None
        self.frame()
        self.assertIsNone(self.hook._scroll_timer)
        self.hook._connected_device = object()
        self.assertIsNone(self.tap(self.event))
        self.hook.configure_smooth_scroll({"enabled": True, "overrides": {"app": False}}, ("app",))
        self.frame()
        self.assertIs(self.tap(self.event), self.event)
        q.CGEventPost.assert_not_called()

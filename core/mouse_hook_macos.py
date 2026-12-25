"""
macOS mouse hook implementation.
"""

import functools
import math
import queue
import sys
import threading
import time

from core.mouse_hook_base import BaseMouseHook, HidGestureListener
from core.mouse_hook_types import MouseEvent, hscroll_event_type
from core.scroll_edge_macos import ScrollEdgeMonitor, chrome_at_point
from core.smooth_scroll import ScrollMotion, enabled_for_app, scroll_settings

try:
    import objc
except ImportError as exc:
    raise ImportError(
        "PyObjC is required on macOS. Run "
        "`python -m pip install -r requirements.txt`."
    ) from exc

try:
    import Quartz

    _QUARTZ_OK = True
except ImportError:
    _QUARTZ_OK = False
    print(
        "[MouseHook] pyobjc-framework-Quartz not installed — "
        "pip install pyobjc-framework-Quartz"
    )


def _autoreleased(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with objc.autorelease_pool():
            return fn(*args, **kwargs)
    return wrapper


_BTN_MIDDLE = 2
_BTN_BACK = 3
_BTN_FORWARD = 4
# Quartz other-button number -> per-button slide-gesture owner name (the config
# button keys back/forward/middle map to).
_BTN_TO_GESTURE_OWNER = {
    _BTN_MIDDLE: "middle",
    _BTN_BACK: "xbutton1",
    _BTN_FORWARD: "xbutton2",
}
_SMOOTH_SCROLL_MARKER = 0x4D4F5553
_INJECTED_EVENT_MARKER = 0x4D4F5554
_SHIFT_WHEEL_HSCROLL_MARKER = 0x4D4F5556
_kCGEventTapDisabledByTimeout = 0xFFFFFFFE
_kCGEventTapDisabledByUserInput = 0xFFFFFFFF


def _scroll_modifier_held(flags):
    return flags & (
        Quartz.kCGEventFlagMaskCommand | Quartz.kCGEventFlagMaskAlternate
        | Quartz.kCGEventFlagMaskControl | Quartz.kCGEventFlagMaskShift
        | Quartz.kCGEventFlagMaskSecondaryFn
    )


class _TapReturnBox:
    # PyObjC (pyobjc-framework-Quartz <= 13.0) never Py_DECREFs the value an
    # event-tap callback returns -- `m_CGEventTapCallBack` in its
    # Modules/_callbacks.m converts the result and forgets it -- so each
    # passed-through event's CGEventRef proxy, and its CGEvent, would live
    # forever (issues #233, #265, #314). 13.1 added the missing Py_CLEAR.
    # Returning this one long-lived box instead (PyObjC unwraps
    # `__pyobjc_object__`) puts the stray reference on the box, and the event
    # is freed once the next one replaces it. On a fixed PyObjC the box is
    # simply a harmless one-event holder, so this can stay until the minimum
    # supported PyObjC is 13.1.
    __slots__ = ("__pyobjc_object__",)


class MouseHook(BaseMouseHook):
    """
    Uses CGEventTap on macOS to intercept mouse button presses and scroll
    events. Requires Accessibility permission.
    """

    def __init__(self):
        super().__init__()
        self._running = False
        self._tap = None
        self._tap_source = None
        self.ignore_trackpad = True
        self._scroll_motion = None
        self._scroll_gesture = None
        self._scroll_momentum = False
        self._drag_pixels = 0
        self._scroll_timer = None
        self._scroll_edges = None
        self._scroll_target_point = None
        self._scroll_target_pending = False
        self._edge_logged = False
        self._wake_observer = None
        self._screens_wake_observer = None
        self._session_resign_observer = None
        self._session_activate_observer = None
        self._last_resume_at = 0.0
        self._init_dispatch_queue(maxsize=512)
        self._dispatch_thread = None
        self._first_event_logged = False
        self._tap_return_box = _TapReturnBox()
        self._tap_return_box.__pyobjc_object__ = None

    def configure_smooth_scroll(self, raw, app_identity):
        settings = scroll_settings(raw)
        # A new app must never inherit the previous window's momentum.
        # Configuration may run on the HID thread. Only the tap's run loop
        # touches the timer and mutates the current motion.
        chrome = any(name.casefold() == "com.google.chrome" for name in app_identity)
        self._scroll_motion = (ScrollMotion(settings, browser_momentum=chrome)
                               if enabled_for_app(settings, app_identity) else None)

    def _post_scroll_pixels(self, vertical, horizontal, phase=0, momentum=0):
        event = Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitPixel, 2, vertical, horizontal
        )
        Quartz.CGEventSetFlags(event, 0)
        Quartz.CGEventSetIntegerValueField(
            event, Quartz.kCGEventSourceUserData, _SMOOTH_SCROLL_MARKER
        )
        if phase:
            Quartz.CGEventSetIntegerValueField(
                event, Quartz.kCGScrollWheelEventScrollPhase, phase
            )
        if momentum:
            Quartz.CGEventSetIntegerValueField(
                event, Quartz.kCGScrollWheelEventMomentumPhase, momentum
            )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _post_browser_scroll(self, motion, vertical):
        # Chrome's web content may have no AXVerticalScrollBar. Start a
        # short touch, then let the compositor handle collisions throughout
        # a single inertia sequence, including subsequent free-spin notches.
        if self._drag_pixels < motion.ELASTIC_PIXELS:
            limit = motion.ELASTIC_PIXELS - self._drag_pixels
            drag = max(-limit, min(limit, vertical))
            phase = Quartz.kCGScrollPhaseChanged if self._drag_pixels else Quartz.kCGScrollPhaseBegan
            self._post_scroll_pixels(drag, 0, phase)
            self._scroll_gesture = motion
            self._drag_pixels += abs(drag)
            vertical -= drag
        if vertical:
            if self._scroll_momentum:
                phase = Quartz.kCGMomentumScrollPhaseContinue
            else:
                self._post_scroll_pixels(0, 0, Quartz.kCGScrollPhaseEnded)
                self._scroll_momentum = True
                phase = Quartz.kCGMomentumScrollPhaseBegin
            self._post_scroll_pixels(vertical, 0, momentum=phase)

    def _finish_scroll_gesture(self, cancelled=True):
        if self._scroll_gesture is None:
            return
        self._scroll_gesture = None
        self._drag_pixels = 0
        if self._scroll_momentum:
            self._scroll_momentum = False
            self._post_scroll_pixels(0, 0, momentum=Quartz.kCGMomentumScrollPhaseEnd)
            return
        phase = Quartz.kCGScrollPhaseCancelled if cancelled else Quartz.kCGScrollPhaseEnded
        self._post_scroll_pixels(0, 0, phase)

    def _cancel_scroll(self, *, completed=False):
        self._scroll_target_point = None
        self._scroll_target_pending = False
        if self._scroll_edges and not completed:
            self._scroll_edges.reset()
        if self._scroll_timer is not None:
            self._scroll_timer.invalidate()
            self._scroll_timer = None
        if self._scroll_motion is not None:
            self._scroll_motion.reset()
        self._finish_scroll_gesture()

    def _queue_scroll(self, motion, event):
        def points(axis):
            # Some wheels send only fractional lines (16.16) or whole lines.
            for field, scale in (("PointDelta", 1), ("FixedPtDelta", 10 / 65536), ("Delta", 10)):
                key = getattr(Quartz, f"kCGScrollWheelEvent{field}Axis{axis}")
                delta = Quartz.CGEventGetIntegerValueField(event, key)
                if delta:
                    return delta * scale
            return 0

        vertical, horizontal = points(1), points(2)
        if not (vertical or horizontal):
            return False
        now = time.monotonic()
        if motion.elastic and vertical and not horizontal:
            point = tuple(Quartz.CGEventGetLocation(event))
            if (self._scroll_edges and not motion.browser_momentum
                    and self._scroll_edges.suppress(motion, vertical, point, now)):
                return True
            if (not motion.active or self._scroll_target_point is None
                    or math.dist(point, self._scroll_target_point) > 10):
                # Resolve the pointer target on the timer, outside the tap.
                self._scroll_target_point = point
                self._scroll_target_pending = True
        elif self._scroll_edges:
            self._scroll_edges.reset()
        # A same-direction Chrome burst shares one gesture. Reversals and
        # separate strokes must release the old target before adding input.
        if (not motion.browser_momentum or self._scroll_gesture is not motion
                or horizontal or vertical * motion.pending[0] <= 0
                or motion.last_vertical is None or now - motion.last_vertical > .35):
            self._finish_scroll_gesture()
        if self._scroll_timer is None:
            from Foundation import NSRunLoop, NSRunLoopCommonModes, NSTimer

            timer = NSTimer.timerWithTimeInterval_repeats_block_(
                1 / 120, True, self._scroll_frame
            )
            NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
            self._scroll_timer = timer
        motion.add(vertical, horizontal, now)
        return True

    @_autoreleased
    def _scroll_frame(self, timer):
        try:
            motion = self._scroll_motion
            if (not self._running or not self._should_intercept_events()
                    or motion is None or not motion.active
                    or _scroll_modifier_held(Quartz.CGEventSourceFlagsState(
                        Quartz.kCGEventSourceStateCombinedSessionState))):
                self._cancel_scroll()
                return
            if self._scroll_target_pending:
                self._scroll_target_pending = False
                chrome = chrome_at_point(self._scroll_target_point)
                if chrome is None:
                    chrome = motion.default_browser_momentum
                if chrome != motion.browser_momentum:
                    self._finish_scroll_gesture()
                    if self._scroll_edges:
                        self._scroll_edges.reset()
                    motion.browser_momentum = chrome
            now = time.monotonic()
            browser = motion.browser_momentum and not motion.pending[1]
            if (self._scroll_edges and motion.elastic and not browser and not motion.rebounding
                    and motion.pending[0] and not motion.pending[1]):
                point = tuple(Quartz.CGEventGetLocation(Quartz.CGEventCreate(None)))
                if self._scroll_edges.reached(motion, point, now):
                    if not self._edge_logged:
                        print("[MouseHook] Scroll boundary detected, coast stopped", flush=True)
                        self._edge_logged = True
                    if self._scroll_gesture is motion:
                        # The existing tail already stretched the view.
                        self._finish_scroll_gesture(cancelled=False)
                        self._cancel_scroll(completed=True)
                        return
                    motion.rebound(now)
            elastic_tail = motion.elastic_tail
            vertical, horizontal = motion.advance(now)
            if self._scroll_gesture is not motion or not (elastic_tail or browser):
                self._finish_scroll_gesture()
            if browser and vertical:
                self._post_browser_scroll(motion, vertical)
            elif vertical or horizontal:
                # Ordinary pixel scrolling stops at the document boundary.
                # Only the small, low-speed tail can stretch the target view.
                phase = 0
                if elastic_tail and vertical and not horizontal:
                    phase = (Quartz.kCGScrollPhaseChanged if self._scroll_gesture
                             else Quartz.kCGScrollPhaseBegan)
                self._post_scroll_pixels(vertical, horizontal, phase)
                if phase:
                    self._scroll_gesture = motion
            if not motion.active:
                self._finish_scroll_gesture(cancelled=False)
                self._cancel_scroll(completed=True)
        except Exception as exc:
            self._cancel_scroll()
            self._scroll_motion = None
            print(f"[MouseHook] Smooth scrolling disabled: {exc}")

    def _negate_scroll_axis(self, cg_event, axis):
        # Writing DeltaAxis also recalculates both higher-precision fields
        # on macOS. Read all three before changing anything, then restore
        # the exact magnitudes (including zeros) with the opposite sign.
        fields = [
            getattr(Quartz, f"kCGScrollWheelEvent{kind}Axis{axis}")
            for kind in ("Delta", "FixedPtDelta", "PointDelta")
        ]
        values = [Quartz.CGEventGetIntegerValueField(cg_event, field) for field in fields]
        for field, value in zip(fields, values):
            Quartz.CGEventSetIntegerValueField(cg_event, field, -value)

    def _post_shift_hscroll_event(self, cg_event):
        """Translate Shift+vertical-wheel into a horizontal scroll event.

        The translated event has axis-1 zeroed and axis-1 deltas copied onto
        axis-2.  The Shift modifier is stripped so that apps which already
        translate Shift+scroll themselves do not double-translate.  The
        `invert_hscroll` setting flips the direction.
        """
        v_line = Quartz.CGEventGetIntegerValueField(
            cg_event, Quartz.kCGScrollWheelEventDeltaAxis1
        )
        v_fixed = Quartz.CGEventGetIntegerValueField(
            cg_event, Quartz.kCGScrollWheelEventFixedPtDeltaAxis1
        )
        v_point = Quartz.CGEventGetIntegerValueField(
            cg_event, Quartz.kCGScrollWheelEventPointDeltaAxis1
        )

        if self.invert_hscroll:
            v_line = -v_line
            v_fixed = -v_fixed
            v_point = -v_point

        is_continuous = Quartz.CGEventGetIntegerValueField(cg_event, 88)
        if is_continuous:
            unit = Quartz.kCGScrollEventUnitPixel
            primary_delta = v_point
        else:
            unit = Quartz.kCGScrollEventUnitLine
            primary_delta = v_line

        new_event = Quartz.CGEventCreateScrollWheelEvent(
            None, unit, 2, 0, primary_delta
        )
        if not new_event:
            return False

        flags = Quartz.CGEventGetFlags(cg_event)
        Quartz.CGEventSetFlags(new_event, flags & ~Quartz.kCGEventFlagMaskShift)
        Quartz.CGEventSetIntegerValueField(
            new_event,
            Quartz.kCGEventSourceUserData,
            _SHIFT_WHEEL_HSCROLL_MARKER,
        )

        for field_name, value in (
            ("kCGScrollWheelEventDeltaAxis2", v_line),
            ("kCGScrollWheelEventFixedPtDeltaAxis2", v_fixed),
            ("kCGScrollWheelEventPointDeltaAxis2", v_point),
            ("kCGScrollWheelEventDeltaAxis1", 0),
            ("kCGScrollWheelEventFixedPtDeltaAxis1", 0),
            ("kCGScrollWheelEventPointDeltaAxis1", 0),
        ):
            field = getattr(Quartz, field_name, None)
            if field is None:
                continue
            Quartz.CGEventSetIntegerValueField(new_event, field, value)

        for field_name in (
            "kCGScrollWheelEventScrollPhase",
            "kCGScrollWheelEventMomentumPhase",
        ):
            field = getattr(Quartz, field_name, None)
            if field is None:
                continue
            value = Quartz.CGEventGetIntegerValueField(cg_event, field)
            Quartz.CGEventSetIntegerValueField(new_event, field, value)

        Quartz.CGEventPost(Quartz.kCGHIDEventTap, new_event)
        return True

    def _emit_gesture_swipe(self, mouse_event):
        self._enqueue_dispatch_event(mouse_event)

    def _dispatch_worker(self):
        while self._running:
            try:
                event = self._dispatch_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            # Action execution downstream of _dispatch creates Quartz
            # CGEvent / NSEvent objects (key_simulator). This worker runs on
            # its own thread, which has no NSAutoreleasePool, so without an
            # explicit pool every autoreleased Foundation temporary produced
            # while injecting a keystroke or mouse click leaks for the process
            # lifetime -- the memory-growth-per-click reported in #233. The
            # CGEventTap callback is already wrapped (@_autoreleased); this
            # covers the second thread that touches Foundation objects.
            with objc.autorelease_pool():
                self._dispatch(event)

    def _tap_callback_entry(self, proxy, event_type, cg_event, refcon):
        result = self._event_tap_callback(proxy, event_type, cg_event, refcon)
        box = self._tap_return_box
        box.__pyobjc_object__ = result
        return None if result is None else box

    @_autoreleased
    def _event_tap_callback(self, proxy, event_type, cg_event, refcon):
        try:
            if event_type in (
                _kCGEventTapDisabledByTimeout,
                _kCGEventTapDisabledByUserInput,
            ):
                print(
                    f"[MouseHook] CGEventTap disabled by system "
                    f"(type=0x{event_type:X}), re-enabling",
                    flush=True,
                )
                # A pending owner-gesture release may have been dropped while
                # the tap was disabled -- abort it so the cursor can't freeze.
                self.abort_button_gesture("tap_disabled")
                self._cancel_scroll()
                Quartz.CGEventTapEnable(self._tap, True)
                return cg_event

            if not self._first_event_logged:
                self._first_event_logged = True
                print("[MouseHook] CGEventTap: first event received", flush=True)

            try:
                if (
                    Quartz.CGEventGetIntegerValueField(
                        cg_event, Quartz.kCGEventSourceUserData
                    )
                    == _INJECTED_EVENT_MARKER
                ):
                    return cg_event
            except Exception:
                pass

            # KVM / cold-start guard: when no Logitech is currently bound to
            # this host, the CGEventTap must be a complete pass-through. The
            # tap sees events from every mouse the OS knows about, so without
            # this guard a trackpad swipe or a generic USB mouse's xbutton
            # click would get routed through Mouser's remap pipeline -- the
            # exact failure mode users hit when their KVM switches the
            # Logitech to another machine while Mouser keeps running on
            # this one.
            if not self._should_intercept_events():
                return cg_event

            mouse_event = None
            should_block = False

            # ── Per-button slide gestures (back/forward/middle) ──────────
            # Motion while an owner button is held feeds the shared recognizer
            # and is swallowed (return None) so the cursor freezes during the
            # gesture. Fast None-check when no owner is armed.
            if (
                self._button_gesture_active_owner is not None
                and event_type in (
                    Quartz.kCGEventMouseMoved,
                    Quartz.kCGEventOtherMouseDragged,
                )
            ):
                dx = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGMouseEventDeltaX
                )
                dy = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGMouseEventDeltaY
                )
                self.sample_button_gesture(dx, dy, "os_motion")
                return None

            if (
                event_type
                in (
                    Quartz.kCGEventMouseMoved,
                    Quartz.kCGEventOtherMouseDragged,
                )
                and self._gesture_active
            ):
                if not self._gesture_direction_enabled:
                    return cg_event
                dx = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGMouseEventDeltaX
                )
                dy = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGMouseEventDeltaY
                )
                self._emit_debug(
                    f"Gesture move event type={int(event_type)} dx={dx} dy={dy}"
                )
                self._gesture_recognizer.sample(dx, dy, "event_tap")
                return None

            if event_type == Quartz.kCGEventOtherMouseDown:
                btn = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGMouseEventButtonNumber
                )
                if self.debug_mode and self._debug_callback:
                    try:
                        self._debug_callback(f"OtherMouseDown btn={btn}")
                    except Exception:
                        pass
                owner = _BTN_TO_GESTURE_OWNER.get(btn)
                if (owner is not None and self.is_button_gesture_owner(owner)
                        and self.arm_button_gesture(owner)):
                    # Armed as a gesture pad -- swallow the press; motion feeds
                    # the recognizer and the release resolves it.
                    return None
                if btn == _BTN_MIDDLE:
                    mouse_event = MouseEvent(MouseEvent.MIDDLE_DOWN)
                    should_block = MouseEvent.MIDDLE_DOWN in self._blocked_events
                elif btn == _BTN_BACK:
                    mouse_event = MouseEvent(MouseEvent.XBUTTON1_DOWN)
                    should_block = MouseEvent.XBUTTON1_DOWN in self._blocked_events
                elif btn == _BTN_FORWARD:
                    mouse_event = MouseEvent(MouseEvent.XBUTTON2_DOWN)
                    should_block = MouseEvent.XBUTTON2_DOWN in self._blocked_events

            elif event_type == Quartz.kCGEventOtherMouseUp:
                btn = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGMouseEventButtonNumber
                )
                if self.debug_mode and self._debug_callback:
                    try:
                        self._debug_callback(f"OtherMouseUp btn={btn}")
                    except Exception:
                        pass
                owner = _BTN_TO_GESTURE_OWNER.get(btn)
                if (owner is not None
                        and self._button_gesture_active_owner == owner):
                    # owner-button up while armed -> resolve and swallow.
                    self.release_button_gesture(owner)
                    return None
                if btn == _BTN_MIDDLE:
                    mouse_event = MouseEvent(MouseEvent.MIDDLE_UP)
                    should_block = MouseEvent.MIDDLE_UP in self._blocked_events
                elif btn == _BTN_BACK:
                    mouse_event = MouseEvent(MouseEvent.XBUTTON1_UP)
                    should_block = MouseEvent.XBUTTON1_UP in self._blocked_events
                elif btn == _BTN_FORWARD:
                    mouse_event = MouseEvent(MouseEvent.XBUTTON2_UP)
                    should_block = MouseEvent.XBUTTON2_UP in self._blocked_events

            elif event_type == Quartz.kCGEventScrollWheel:
                source_marker = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGEventSourceUserData
                )
                if source_marker in (
                    _SMOOTH_SCROLL_MARKER,
                    _SHIFT_WHEEL_HSCROLL_MARKER,
                ):
                    return cg_event
                motion = self._scroll_motion
                if (self.ignore_trackpad or motion) and any(
                    Quartz.CGEventGetIntegerValueField(cg_event, field)
                    for field in (
                        Quartz.kCGScrollWheelEventScrollPhase,
                        Quartz.kCGScrollWheelEventMomentumPhase,
                        Quartz.kCGScrollWheelEventIsContinuous,
                    )
                ):
                    self._cancel_scroll()
                    motion = None
                    if self.ignore_trackpad:
                        return cg_event
                flags = Quartz.CGEventGetFlags(cg_event)
                if motion and _scroll_modifier_held(flags):
                    self._cancel_scroll()
                    motion = None
                h_delta = Quartz.CGEventGetIntegerValueField(
                    cg_event, Quartz.kCGScrollWheelEventFixedPtDeltaAxis2
                )
                h_delta = h_delta / 65536.0
                if self.debug_mode and self._debug_callback:
                    try:
                        v_delta = (
                            Quartz.CGEventGetIntegerValueField(
                                cg_event,
                                Quartz.kCGScrollWheelEventFixedPtDeltaAxis1,
                            )
                            / 65536.0
                        )
                        self._debug_callback(f"ScrollWheel v={v_delta} h={h_delta}")
                    except Exception:
                        pass
                if h_delta == 0:
                    if flags & Quartz.kCGEventFlagMaskShift:
                        v_fixed = Quartz.CGEventGetIntegerValueField(
                            cg_event,
                            Quartz.kCGScrollWheelEventFixedPtDeltaAxis1,
                        )
                        if v_fixed != 0 and self._post_shift_hscroll_event(cg_event):
                            return None
                event_type = hscroll_event_type(h_delta)
                if event_type:
                    mouse_event = MouseEvent(event_type, abs(h_delta))
                    should_block = event_type in self._blocked_events
                if mouse_event:
                    self._enqueue_dispatch_event(mouse_event)
                    mouse_event = None
                if should_block:
                    return None
                # Apply software inversion once, after action dispatch and
                # before damping. Bypassed events keep their original units.
                if not self.wheel_native_invert_active:
                    if self.invert_vscroll:
                        self._negate_scroll_axis(cg_event, 1)
                    if self.invert_hscroll:
                        self._negate_scroll_axis(cg_event, 2)
                if motion and self._queue_scroll(motion, cg_event):
                    return None

            if mouse_event:
                self._enqueue_dispatch_event(mouse_event)

            if should_block:
                return None
            return cg_event

        except Exception as exc:
            print(f"[MouseHook] event tap callback error: {exc}")
            return cg_event

    def _on_hid_mode_shift_down(self):
        self._emit_debug("HID mode shift button down")
        self._dispatch(MouseEvent(MouseEvent.MODE_SHIFT_DOWN))

    def _on_hid_mode_shift_up(self):
        self._emit_debug("HID mode shift button up")
        self._dispatch(MouseEvent(MouseEvent.MODE_SHIFT_UP))

    def _on_hid_dpi_switch_down(self):
        self._emit_debug("HID DPI switch button down")
        self._dispatch(MouseEvent(MouseEvent.DPI_SWITCH_DOWN))

    def _on_hid_dpi_switch_up(self):
        self._emit_debug("HID DPI switch button up")
        self._dispatch(MouseEvent(MouseEvent.DPI_SWITCH_UP))

    # Give the macOS HID stack a moment to return, then replace the stale
    # pre-sleep handle once. HidGestureListener owns all subsequent retries;
    # queueing more force requests while it reconnects would tear down each
    # fresh connection as soon as it opens.
    _RESUME_RECONNECT_DELAY_S = 0.5
    _RESUME_DEDUPE_S = 5.0

    def _start_resume_recovery(self, reason):
        # A full wake commonly raises both system-wake and screens-wake.
        # Collapse that burst into one recovery pass.
        now = time.monotonic()
        if now - self._last_resume_at < self._RESUME_DEDUPE_S:
            return False
        self._last_resume_at = now
        print(f"[MouseHook] Resume detected ({reason}) — recovering")
        threading.Thread(
            target=self._resume_recovery_worker,
            daemon=True,
            name="MouseHook-resume",
        ).start()
        return True

    def _resume_recovery_worker(self):
        time.sleep(self._RESUME_RECONNECT_DELAY_S)
        if not self._running or not self._device_connected:
            return
        hg = self._hid_gesture
        if hg is None:
            return
        try:
            hg.force_reconnect()
        except Exception as exc:
            print(f"[MouseHook] resume reconnect request failed: {exc}")

    def _register_wake_observer(self):
        try:
            from AppKit import NSWorkspace
        except ImportError:
            return
        notification_center = NSWorkspace.sharedWorkspace().notificationCenter()
        hg = self._hid_gesture

        def _re_enable_tap_and_reconnect(reason, reconnect=True):
            if self._tap and self._running:
                Quartz.CGEventTapEnable(self._tap, True)
                ok = Quartz.CGEventTapIsEnabled(self._tap)
                print(
                    f"[MouseHook] Event tap re-enabled ({reason}): "
                    f"{'OK' if ok else 'FAILED — may need restart'}",
                    flush=True,
                )
            if hg and reconnect:
                hg.force_reconnect()

        def _on_wake(notification):
            _re_enable_tap_and_reconnect("wake", reconnect=False)
            self._start_resume_recovery("system wake")

        def _on_screens_wake(notification):
            _re_enable_tap_and_reconnect("screens wake", reconnect=False)
            self._start_resume_recovery("screens wake")

        def _on_session_resign(notification):
            self._cancel_scroll()
            print("[MouseHook] Session deactivated", flush=True)

        def _on_session_activate(notification):
            _re_enable_tap_and_reconnect("user-switch")

        self._wake_observer = notification_center.addObserverForName_object_queue_usingBlock_(
            "NSWorkspaceDidWakeNotification",
            None,
            None,
            _on_wake,
        )
        self._screens_wake_observer = notification_center.addObserverForName_object_queue_usingBlock_(
            "NSWorkspaceScreensDidWakeNotification",
            None,
            None,
            _on_screens_wake,
        )
        self._session_resign_observer = (
            notification_center.addObserverForName_object_queue_usingBlock_(
                "NSWorkspaceSessionDidResignActiveNotification",
                None,
                None,
                _on_session_resign,
            )
        )
        self._session_activate_observer = (
            notification_center.addObserverForName_object_queue_usingBlock_(
                "NSWorkspaceSessionDidBecomeActiveNotification",
                None,
                None,
                _on_session_activate,
            )
        )

    def _unregister_wake_observer(self):
        try:
            from AppKit import NSWorkspace

            notification_center = NSWorkspace.sharedWorkspace().notificationCenter()
            for attr in (
                "_wake_observer",
                "_screens_wake_observer",
                "_session_resign_observer",
                "_session_activate_observer",
            ):
                observer = getattr(self, attr, None)
                if observer is not None:
                    notification_center.removeObserver_(observer)
                    setattr(self, attr, None)
        except Exception:
            pass

    def start(self):
        if not _QUARTZ_OK:
            print("[MouseHook] Quartz not available — hook not installed")
            return False
        if self._running:
            return True

        event_mask = (
            Quartz.CGEventMaskBit(Quartz.kCGEventMouseMoved)
            | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseUp)
            | Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseDragged)
            | Quartz.CGEventMaskBit(Quartz.kCGEventScrollWheel)
        )

        self._tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionDefault,
            event_mask,
            self._tap_callback_entry,
            None,
        )

        if self._tap is None:
            print("[MouseHook] ERROR: Failed to create CGEventTap!")
            print("[MouseHook] Grant Accessibility permission in:")
            print(
                "[MouseHook]   System Settings -> Privacy & Security -> Accessibility"
            )
            return False

        print("[MouseHook] CGEventTap created successfully", flush=True)
        # PyObjC <= 13.0 leaks every event the tap passes through (see
        # _TapReturnBox); the version in the log tells a bug report whether
        # the workaround or the upstream fix is doing the work.
        print(
            f"[MouseHook] PyObjC {getattr(objc, '__version__', 'unknown')}",
            flush=True,
        )

        self._tap_source = Quartz.CFMachPortCreateRunLoopSource(None, self._tap, 0)
        Quartz.CFRunLoopAddSource(
            Quartz.CFRunLoopGetCurrent(),
            self._tap_source,
            Quartz.kCFRunLoopCommonModes,
        )
        Quartz.CGEventTapEnable(self._tap, True)
        print("[MouseHook] CGEventTap enabled and integrated with run loop", flush=True)
        self._scroll_edges = ScrollEdgeMonitor()
        self._running = True

        self._dispatch_thread = threading.Thread(
            target=self._dispatch_worker,
            daemon=True,
            name="MouseHook-dispatch",
        )
        self._dispatch_thread.start()

        self._start_hid_listener()
        self._register_wake_observer()
        return True

    def stop(self):
        self._unregister_wake_observer()
        self._running = False
        self._cancel_scroll()
        if self._scroll_edges:
            self._scroll_edges.close()
            self._scroll_edges = None
        self.abort_button_gesture("stop")
        self._stop_hid_listener()
        self._connected_device = None

        if self._tap:
            Quartz.CGEventTapEnable(self._tap, False)
            if self._tap_source:
                Quartz.CFRunLoopRemoveSource(
                    Quartz.CFRunLoopGetCurrent(),
                    self._tap_source,
                    Quartz.kCFRunLoopCommonModes,
                )
                self._tap_source = None
            self._tap = None
            print("[MouseHook] CGEventTap disabled and removed", flush=True)

        if self._dispatch_thread:
            self._dispatch_thread.join(timeout=1)
            self._dispatch_thread = None


MouseHook._platform_module = sys.modules[__name__]


__all__ = [
    "MouseHook",
    "HidGestureListener",
    "Quartz",
    "_QUARTZ_OK",
    "_BTN_MIDDLE",
    "_BTN_BACK",
    "_BTN_FORWARD",
    "_SMOOTH_SCROLL_MARKER",
    "_INJECTED_EVENT_MARKER",
    "_SHIFT_WHEEL_HSCROLL_MARKER",
    "_kCGEventTapDisabledByTimeout",
    "_kCGEventTapDisabledByUserInput",
]

"""Read the nearest vertical scrollbar without blocking the macOS event tap."""

import ctypes as ct
import math
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import lru_cache

from core.accessibility import _load_frameworks


@lru_cache(maxsize=1)
def _bindings():
    ax, cf = _load_frameworks()
    ref = ct.c_void_p
    out = ct.POINTER(ref)
    ax.AXUIElementCreateApplication.argtypes = [ct.c_int]
    ax.AXUIElementCreateApplication.restype = ref
    ax.AXUIElementCopyElementAtPosition.argtypes = [ref, ct.c_float, ct.c_float, out]
    ax.AXUIElementCopyAttributeValue.argtypes = [ref, ref, out]
    ax.AXUIElementSetMessagingTimeout.argtypes = [ref, ct.c_float]
    ax.AXUIElementGetTypeID.argtypes = []
    ax.AXUIElementGetTypeID.restype = ct.c_ulong
    cf.CFStringCreateWithCString.argtypes = [ref, ct.c_char_p, ct.c_uint32]
    cf.CFStringCreateWithCString.restype = ref
    cf.CFGetTypeID.argtypes = [ref]
    cf.CFGetTypeID.restype = ct.c_ulong
    cf.CFNumberGetTypeID.argtypes = []
    cf.CFNumberGetTypeID.restype = ct.c_ulong
    cf.CFNumberGetValue.argtypes = [ref, ct.c_long, ct.POINTER(ct.c_double)]
    cf.CFNumberGetValue.restype = ct.c_bool
    return ax, cf


def _edge(value, low, high):
    """CG wheel signs are positive at the top and negative at the bottom."""
    # NSScroller exposes a normalized AXValue without AXMin/MaxValue.
    if low is None and high is None and value is not None and 0 <= value <= 1:
        low, high = 0, 1
    if not all(v is not None and math.isfinite(v) for v in (value, low, high)) or low >= high:
        return None
    if value == low:
        return 1
    if value == high:
        return -1
    return 0 if low < value < high else None


def _window_owner(point):
    import objc
    import Quartz

    x, y = point
    with objc.autorelease_pool():
        options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
        windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
        for window in windows or ():
            if window.get("kCGWindowLayer") != 0 or not window.get("kCGWindowAlpha", 1):
                continue
            bounds = window["kCGWindowBounds"]
            if (0 <= x - bounds["X"] < bounds["Width"]
                    and 0 <= y - bounds["Y"] < bounds["Height"]):
                return int(window["kCGWindowOwnerPID"])
    return None


def chrome_at_point(point):
    """Identify the window receiving the wheel without activating it."""
    try:
        from AppKit import NSRunningApplication

        pid = _window_owner(point)
        if pid:
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            identifier = app.bundleIdentifier() if app else None
            if identifier:
                return identifier.casefold() == "com.google.chrome"
    except Exception:
        # A window may disappear between the two lookups.
        pass
    return None


def vertical_edge(point):
    """Return +1, -1, 0 (interior), or None (no reliable scroll range)."""
    # An in-process AX hit test calls Qt Quick synchronously on this worker.
    # Never hit-test Mouser, even if the window order changes mid-request.
    pid = _window_owner(point)
    if not pid or pid == os.getpid():
        return None
    ax, cf = _bindings()
    with ExitStack() as refs:
        def keep(ref):
            if ref:
                refs.callback(cf.CFRelease, ref)
            return ref

        def key(name):
            return keep(cf.CFStringCreateWithCString(None, name, 0x08000100))  # UTF-8

        def read(element, attribute):
            value = ct.c_void_p()
            if attribute and not ax.AXUIElementCopyAttributeValue(element, attribute, ct.byref(value)):
                return keep(value.value)
            return None

        def number(bar, name):
            ref = read(bar, key(name))
            if ref and cf.CFGetTypeID(ref) == cf.CFNumberGetTypeID():
                value = ct.c_double()
                if cf.CFNumberGetValue(ref, 13, ct.byref(value)):  # kCFNumberDoubleType
                    return value.value
            return None

        application = keep(ax.AXUIElementCreateApplication(pid))
        if not application:
            return None
        ax.AXUIElementSetMessagingTimeout(application, 0.025)
        hit = ct.c_void_p()
        if ax.AXUIElementCopyElementAtPosition(application, *point, ct.byref(hit)):
            return None
        element = keep(hit.value)
        parent = key(b"AXParent")
        scrollbar = key(b"AXVerticalScrollBar")
        element_type = ax.AXUIElementGetTypeID()
        # Read only scrollbar numbers, never the value of the hit control.
        for _ in range(20):
            if not element or cf.CFGetTypeID(element) != element_type:
                break
            ax.AXUIElementSetMessagingTimeout(element, 0.025)
            bar = read(element, scrollbar)
            if bar and cf.CFGetTypeID(bar) == element_type:
                ax.AXUIElementSetMessagingTimeout(bar, 0.025)
                return _edge(number(bar, b"AXValue"), number(bar, b"AXMinValue"),
                             number(bar, b"AXMaxValue"))
            element = read(element, parent)
    return None


class ScrollEdgeMonitor:
    """One in-flight AX request. Stale replies never stop a new gesture."""

    def __init__(self):
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Mouser-scroll")
        self._future = None
        self.reset()

    def reset(self):
        self._motion = None
        self._blocked = 0
        self._next = 0
        self._request = None

    def close(self):
        self.reset()
        self._worker.shutdown(wait=False, cancel_futures=True)

    def _poll(self, motion, point, now):
        result = None
        if self._future is not None:
            if not self._future.done():
                return None
            future, self._future = self._future, None
            if self._request is not None:
                owner, origin, sent = self._request
                if owner is motion and now - sent < .10 and math.dist(point, origin) <= 10:
                    try:
                        result = future.result()
                    except Exception:
                        result = None
                    if result is None:
                        self._next = now + .20
        if now >= self._next:
            self._request = motion, point, now
            self._future = self._worker.submit(vertical_edge, point)
            self._next = now + (.08 if self._blocked else .025)
        return result

    def reached(self, motion, point, now):
        if self._blocked or not motion.pending[0] or motion.pending[1]:
            return False
        edge = self._poll(motion, point, now)
        if not edge or edge * motion.pending[0] <= 0:
            return False
        self._motion = motion
        self._blocked = edge
        self._point = point
        self._last = now
        return True

    def suppress(self, motion, delta, point, now):
        if not self._blocked:
            if not motion.active or motion.pending[0] * delta < 0:
                self.reset()
            return False
        if (self._motion is not motion or self._blocked * delta <= 0
                or now - self._last > .35 or math.dist(self._point, point) > 10):
            self.reset()
            return False
        # A lazy-loaded document can grow under a spinning wheel.
        edge = self._poll(motion, point, now)
        if edge is not None and edge != self._blocked:
            self.reset()
            return False
        self._last = now
        return True

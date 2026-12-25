"""Settings and time-based damping for discrete mouse wheel events."""

import math


# Default, minimum, maximum. Duration is a curve control, not seconds.
PARAMETERS = {
    "min_step": (33.6, 1.0, 100.0),
    "speed_gain": (2.7, 1.0, 10.0),
    "duration": (4.3, 1.0, 5.0),
}


def scroll_settings(raw=None):
    """Return a fresh, bounded snapshot, including for pre-feature configs."""
    raw = raw if isinstance(raw, dict) else {}
    overrides = raw.get("overrides")
    result = {
        "enabled": raw.get("enabled") is True,
        "elastic": raw.get("elastic", True) is True,
        "overrides": {
            key: value for key, value in overrides.items()
            if isinstance(key, str) and key and isinstance(value, bool)
        } if isinstance(overrides, dict) else {},
    }
    for key, (default, low, high) in PARAMETERS.items():
        value = raw.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value):
            value = default
        result[key] = round(max(low, min(high, value)), 2)
    return result


def enabled_for_app(settings, identities):
    # The detector orders nested bundles before their host.
    overrides = {key.casefold(): value for key, value in settings["overrides"].items()}
    for identity in identities:
        key = identity.casefold()
        if key in overrides:
            return overrides[key]
    return settings["enabled"]


class ScrollMotion:
    """Accumulate two axes independently and emit whole pixels per frame."""

    # Only these last pixels participate in AppKit's elastic gesture.
    # Keep the budget independent of speed, duration and wheel burst size.
    ELASTIC_PIXELS = 12
    # A wheel caught by a finger after a fast spin can report one reverse
    # notch. Don't turn that braking motion into a full minimum-step glide.
    _BURST_GAP = 0.10
    _BRAKE_WINDOW = 0.085
    _BRAKE_TICKS = 4

    def __init__(self, settings, *, browser_momentum=False):
        self.elastic = settings["elastic"]
        self.default_browser_momentum = self.elastic and browser_momentum
        self.min_step = settings["min_step"]
        gain = settings["speed_gain"]
        # A measured vertical notch at step 33.6 and gain 2.7 travels 89 px.
        # Scale only the gain above unity, leaving horizontal input unchanged.
        self.gains = (1 + 0.97 * (gain - 1), gain)
        # Two time constants fitted to isolated wheel ticks: a short ramp
        # followed by a long coast. At the default duration the peak is near
        # 90 ms and an ordinary tick finishes in about 0.8 seconds.
        duration = settings["duration"]
        scale = (duration / 4.3) ** 0.65
        self.rise = 0.052 * scale
        self.coast = 0.194 * scale
        self.horizontal_tau = duration * 0.02
        self.reset()

    def reset(self):
        self.browser_momentum = self.default_browser_momentum
        self.pending = [0.0, 0.0]
        self.fraction = [0.0, 0.0]
        self.drive = 0.0
        self.last_vertical = None
        self.rapid_ticks = 0
        self.last_frame = None
        self.rebounding = False

    def rebound(self, now):
        # Drop the entire coast, even when many free-spin notches are queued.
        self.pending[0] = math.copysign(self.ELASTIC_PIXELS, self.pending[0])
        self.fraction[0] = self.drive = 0.0
        self.last_vertical = None
        self.rebounding = True
        # Let AppKit consume any batched high-speed pixels before beginning
        # the elastic gesture, otherwise they can stretch the view as well.
        self.last_frame = now

    @property
    def active(self):
        return self.last_frame is not None

    @property
    def elastic_tail(self):
        return (self.elastic and not self.pending[1]
                and abs(round(self.pending[0] + self.fraction[0])) <= self.ELASTIC_PIXELS)

    def add(self, vertical, horizontal, now):
        if self.rebounding:
            self.reset()
        if (vertical * self.pending[0] < 0 and not horizontal and not self.pending[1]
                and self.rapid_ticks >= self._BRAKE_TICKS and self.last_vertical is not None
                and now - self.last_vertical <= self._BRAKE_WINDOW
                and abs(vertical) <= min(33.6, self.min_step)):
            # End this burst immediately. A second reverse tick starts a
            # fresh glide without waiting for a debounce timer.
            self.reset()
            return
        if not self.active:
            self.last_frame = now
        for axis, delta in enumerate((vertical, horizontal)):
            if not delta:
                continue
            if delta * self.pending[axis] < 0:
                # A reversal should respond immediately, even during a long glide.
                self.pending[axis] = self.fraction[axis] = 0.0
                if axis == 0:
                    self.drive = 0.0
                    self.last_vertical = None
            minimum = self.min_step
            if axis == 0 and self.last_vertical is not None:
                # Lift only the floor for a quick burst. Already accelerated
                # macOS deltas must not receive a second speed multiplier.
                gap = max(0, now - self.last_vertical)
                minimum *= 1 + max(0, 1 - gap / 0.12)
            distance = math.copysign(max(abs(delta), minimum) * self.gains[axis], delta)
            if axis == 0:
                if self.last_vertical is None or now - self.last_vertical > self._BURST_GAP:
                    self.rapid_ticks = 0
                self.rapid_ticks += 1
                self.last_vertical = now
                if not self.pending[0]:
                    self.drive = math.copysign(self._STOP_OFFSET, delta)
                self.drive += distance
            self.pending[axis] += distance

    # Shift the asymptote slightly beyond the target so the last few pixels
    # finish without a long wait. Never emit the extra distance.
    _STOP_OFFSET = 1.49

    def _vertical_tail(self, remaining, elapsed):
        if not remaining:
            return 0.0
        # Exact solution of two cascaded first-order filters. New wheel input
        # increases both states equally, leaving the current speed continuous.
        fast = math.exp(-elapsed / self.rise)
        slow = math.exp(-elapsed / self.coast)
        offset = math.copysign(self._STOP_OFFSET, remaining)
        tail = (remaining + offset) * slow - offset
        tail += self.drive * self.rise * (slow - fast) / (self.coast - self.rise)
        self.drive *= fast
        if tail * remaining <= 0:
            return 0.0
        return tail

    def advance(self, now):
        if not self.active:
            return (0, 0)
        if self.rebounding:
            if now - self.last_frame < 1 / 30:
                return (0, 0)
            # Release AppKit after six small frames, regardless of gain.
            step = max(-2, min(2, int(self.pending[0])))
            self.pending[0] -= step
            if not self.pending[0]:
                self.reset()
            return (step, 0)
        # Don't dump an entire glide into one frame after a busy run loop.
        elapsed = min(1 / 30, max(0, now - self.last_frame))
        self.last_frame = now
        pixels = []
        for axis, remaining in enumerate(self.pending):
            if axis == 0:
                tail = self._vertical_tail(remaining, elapsed)
            else:
                tail = remaining * math.exp(-elapsed / self.horizontal_tau)
            if abs(tail) < 0.5:
                tail = 0.0
                if axis == 0:
                    self.drive = 0.0
                    self.last_vertical = None
            step = remaining - tail + self.fraction[axis]
            whole = round(step)
            self.fraction[axis] = step - whole
            self.pending[axis] = tail
            pixels.append(whole)
        if not any(self.pending):
            self.reset()
        return tuple(pixels)

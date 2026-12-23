"""One-shot "Click" timing for the Trackpad L/R Click back-button options.

Some games only register a trackpad side click when the touch starts before the
physical click and outlives it.  A press therefore plays this fixed sequence:

    0.0 s  touch down
    0.1 s  physical click down
    0.4 s  physical click up
    0.7 s  touch up

It runs to completion even if the button is released early.  Pressing again while
it runs does nothing; a new sequence needs a new press after it ended.
"""

from config import SWITCH_BUTTONS, TRACKPAD_CLICK_MODE_BASE

CLICK_DOWN_S = 0.1
CLICK_UP_S = 0.4
TOUCH_UP_S = 0.7

_CLICK_BIT = SWITCH_BUTTONS["PS_C_Click"]
_TOUCH_BITS = {token: SWITCH_BUTTONS[base] & ~_CLICK_BIT
               for token, base in TRACKPAD_CLICK_MODE_BASE.items()}


class TrackpadClickSequencer:
    """Per-controller sequences, tracked separately for each mapping key."""

    def __init__(self):
        self._held = set()
        self._running = {}  # key -> (start time, touch bit)

    def update(self, key, token, is_pressed, now):
        """Feed one mapping's state for this report; starts on a press edge."""
        if not is_pressed:
            self._held.discard(key)
            return
        if key in self._held:
            return
        self._held.add(key)
        running = self._running.get(key)
        if running is None or now - running[0] >= TOUCH_UP_S:
            self._running[key] = (now, _TOUCH_BITS[token])

    def buttons(self, now):
        """Button bits every running sequence asks for at this moment."""
        mask = 0
        for key, (start, touch_bit) in list(self._running.items()):
            elapsed = now - start
            if elapsed >= TOUCH_UP_S:
                del self._running[key]
                continue
            mask |= touch_bit
            if CLICK_DOWN_S <= elapsed < CLICK_UP_S:
                mask |= _CLICK_BIT
        return mask

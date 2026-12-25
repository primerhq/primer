"""In-process throttling of sign-in attempts, per ``(username, client address)``.

After 5 attempts the next must wait 2, 4, 8 ... seconds (at most 15 min); a refused attempt is not examined and does not
extend the wait; a success or an idle hour forgets the key. An attempt counts when it STARTS, so parallel guesses cannot
all pass, and the key is the submitted string, so a 429 reveals no account. State is per process, unpersisted and
bounded (``max_entries``). The address is ``request.client.host`` only: behind a proxy, set ``FORWARDED_ALLOW_IPS``. It
slows guessing one account; it does not stop password spraying.
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

DEFAULT_FREE_ATTEMPTS = 5
DEFAULT_BASE_DELAY_SECONDS = 2.0
DEFAULT_MAX_DELAY_SECONDS = 900.0
DEFAULT_FORGET_AFTER_SECONDS = 3600.0
DEFAULT_MAX_ENTRIES = 10_000

# A username is at most 64 characters (LoginBody); the cap keeps a key small whatever a caller passes.
_USERNAME_KEY_LIMIT = 128
# Doubling past this is already far over any max_delay; the cap only keeps the exponent a small int.
_MAX_EXPONENT = 30
# How many of the oldest keys eviction looks at for one that is not waiting, before it gives up and evicts the oldest.
_EVICTION_SCAN = 64


@dataclass(slots=True)
class _Entry:
    attempts: int
    blocked_until: float
    touched: float
    # Whether a refusal in the CURRENT wait has already been announced (see LoginThrottle.first_refusal); a new wait resets it.
    announced: bool = False


class LoginThrottle:
    """Bounded, in-process counter of sign-in attempts. See the module docstring for the rule and its limits."""

    def __init__(
        self,
        *,
        free_attempts: int = DEFAULT_FREE_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY_SECONDS,
        max_delay: float = DEFAULT_MAX_DELAY_SECONDS,
        forget_after: float = DEFAULT_FORGET_AFTER_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if free_attempts < 1 or max_entries < 1 or base_delay <= 0 or max_delay < base_delay or forget_after <= 0:
            raise ValueError("the throttle needs free_attempts >= 1, max_entries >= 1, 0 < base_delay <= max_delay and forget_after > 0")
        self._free_attempts = free_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._forget_after = forget_after
        self._max_entries = max_entries
        self._clock = clock
        # Oldest first: an entry moves to the end each time an attempt for it is let through.
        self._entries: OrderedDict[tuple[str, str], _Entry] = OrderedDict()

    def reserve(self, username: str, client: str) -> int:
        """Count an attempt about to be made, or refuse it: ``0`` to proceed (already counted), else the whole seconds
        to wait (nothing counted, the wait not extended).
        """
        now = self._clock()
        key = (username[:_USERNAME_KEY_LIMIT], client)
        entry = self._entries.get(key)
        if entry is not None:
            if entry.blocked_until > now:
                return max(1, math.ceil(entry.blocked_until - now))
            if now - entry.touched >= self._forget_after:
                del self._entries[key]
                entry = None
        if entry is None:
            self._make_room(now)
            entry = _Entry(attempts=0, blocked_until=0.0, touched=now)
            self._entries[key] = entry
        entry.attempts += 1
        entry.touched = now
        if entry.attempts >= self._free_attempts:
            exponent = min(entry.attempts - self._free_attempts, _MAX_EXPONENT)
            entry.blocked_until = now + min(self._base_delay * 2**exponent, self._max_delay)
            entry.announced = False
        self._entries.move_to_end(key)
        return 0

    def first_refusal(self, username: str, client: str) -> bool:
        """Whether the refusal :meth:`reserve` just answered is the FIRST of this wait, so a caller logs one line per
        wait. Call it right after :meth:`reserve`; neither awaits.
        """
        entry = self._entries.get((username[:_USERNAME_KEY_LIMIT], client))
        if entry is None or entry.announced or entry.blocked_until <= self._clock():
            return False
        entry.announced = True
        return True

    def succeeded(self, username: str, client: str) -> None:
        """Forget ``(username, client)``: the next failures start counting from zero."""
        self._entries.pop((username[:_USERNAME_KEY_LIMIT], client), None)

    def refund(self, username: str, client: str) -> None:
        """Give back the attempt :meth:`reserve` counted, because it did not fail (for a budget that counts failures
        only, yet counts at the start). A wait it set is lifted once the count is below the free attempts.
        """
        entry = self._entries.get((username[:_USERNAME_KEY_LIMIT], client))
        if entry is None or entry.attempts <= 0:
            return
        entry.attempts -= 1
        if entry.attempts < self._free_attempts:
            entry.blocked_until = 0.0
            entry.announced = False

    def __len__(self) -> int:
        return len(self._entries)

    def _make_room(self, now: float) -> None:
        while len(self._entries) >= self._max_entries:
            victim = None
            for scanned, (key, entry) in enumerate(self._entries.items()):
                if entry.blocked_until <= now:
                    victim = key
                    break
                if scanned + 1 >= _EVICTION_SCAN:
                    break
            if victim is None:
                victim = next(iter(self._entries))
            del self._entries[victim]


__all__ = [
    "DEFAULT_BASE_DELAY_SECONDS",
    "DEFAULT_FORGET_AFTER_SECONDS",
    "DEFAULT_FREE_ATTEMPTS",
    "DEFAULT_MAX_DELAY_SECONDS",
    "DEFAULT_MAX_ENTRIES",
    "LoginThrottle",
]

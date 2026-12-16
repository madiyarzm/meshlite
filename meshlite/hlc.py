"""Hybrid logical clock (HLC): timestamps that follow real time but never go backwards.

A timestamp is (physical_ms, counter, site_id):
- physical_ms: the largest wall-clock time (milliseconds since 1970) this device has seen,
  from its own clock or from a change it received.
- counter: separates events that share the same physical_ms.
- site_id: the device that made the change; breaks ties, so two devices never produce
  the same timestamp.

Comparing two timestamps compares physical_ms, then counter, then site_id. We store them as
fixed-width text so that plain text comparison (and SQL max()) gives exactly that order.

Reference: Kulkarni et al., "Logical Physical Clocks", 2014.
"""

import re
import time

PHYSICAL_DIGITS = 15  # enough for the year 33,000
COUNTER_DIGITS = 6
SITE_ID_LENGTH = 16  # hex characters (64 random bits)
MAX_PHYSICAL = 10**PHYSICAL_DIGITS - 1
MAX_COUNTER = 10**COUNTER_DIGITS - 1

# Lowercase hex only: "A" and "a" would sort differently and break the tie rule.
HLC_PATTERN = re.compile(
    rf"^(\d{{{PHYSICAL_DIGITS}}})\.(\d{{{COUNTER_DIGITS}}})\.([0-9a-f]{{{SITE_ID_LENGTH}}})$"
)
SITE_ID_PATTERN = re.compile(rf"^[0-9a-f]{{{SITE_ID_LENGTH}}}$")


class HLCError(ValueError):
    """A malformed timestamp, or a clock that can't move forward."""


def wall_clock_ms():
    return time.time_ns() // 1_000_000


def format_hlc(physical_ms, counter, site_id):
    if not 0 <= physical_ms <= MAX_PHYSICAL:
        raise HLCError(f"physical time out of range: {physical_ms}")
    if not 0 <= counter <= MAX_COUNTER:
        raise HLCError(f"counter out of range: {counter}")
    if not isinstance(site_id, str) or SITE_ID_PATTERN.match(site_id) is None:
        raise HLCError(f"bad site id: {site_id!r}")
    return f"{physical_ms:0{PHYSICAL_DIGITS}d}.{counter:0{COUNTER_DIGITS}d}.{site_id}"


def parse_hlc(text):
    """Text -> (physical_ms, counter, site_id). Raises HLCError on anything malformed."""
    if not isinstance(text, str):
        raise HLCError(f"timestamp must be text, got {type(text).__name__}")
    match = HLC_PATTERN.match(text)
    if match is None:
        raise HLCError(f"malformed timestamp: {text!r}")
    return int(match.group(1)), int(match.group(2)), match.group(3)


def next_hlc(last_hlc, now_ms, site_id):
    """The timestamp for a new local change.

    last_hlc: the largest timestamp this device knows (its own or received), or None.
    Received timestamps don't need a separate rule here: they are stored in the log, and
    the caller passes the largest one in the log as last_hlc. So a new change always sorts
    after every change this device has seen, which is what makes "edit after reading wins"
    hold even when this device's wall clock is behind.
    """
    if last_hlc is None:
        return format_hlc(now_ms, 0, site_id)

    last_physical, last_counter, _ = parse_hlc(last_hlc)
    if now_ms > last_physical:
        # The wall clock moved past everything we've seen: use it, restart the counter.
        return format_hlc(now_ms, 0, site_id)

    # The wall clock is behind or equal (same millisecond, clock set back, or a peer's
    # clock is ahead of ours): keep the physical part and count up instead.
    if last_counter >= MAX_COUNTER:
        raise HLCError(
            "clock counter is full: a million changes within one millisecond of a "
            "timestamp ahead of this device's clock. Check the system clock."
        )
    return format_hlc(last_physical, last_counter + 1, site_id)

"""Estimate recent Linux swap traffic from two host counter snapshots."""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from pathlib import Path

_VMSTAT = Path("/proc/vmstat")
MAX_SAMPLE_GAP_SEC = 30


@dataclass(frozen=True)
class SwapSample:
    observed_at: float
    pages_in: int
    pages_out: int


def read_swap_sample() -> SwapSample | None:
    """Read cumulative page counts only on Linux, off the event loop."""
    if sys.platform != "linux":
        return None
    try:
        counts = {}
        for line in _VMSTAT.read_text(encoding="ascii").splitlines():
            name, _, value = line.partition(" ")
            if name in {"pswpin", "pswpout"}:
                count = int(value)
                if count < 0 or count >= 2**64:
                    return None
                counts[name] = count
        return SwapSample(time.monotonic(), counts["pswpin"], counts["pswpout"])
    except (OSError, ValueError, KeyError):
        return None


class SwapMeter:
    """Update on the event loop after discarding superseded probes."""

    def __init__(self) -> None:
        self.previous: SwapSample | None = None
        self.rate: float | None = None

    def observe(self, current: SwapSample | None) -> float | None:
        last = self.previous
        if last is None or current is None:
            self.previous = current
            self.rate = None
            return None
        elapsed = current.observed_at - last.observed_at
        if elapsed <= 0:
            return self.rate
        incoming = current.pages_in - last.pages_in
        outgoing = current.pages_out - last.pages_out
        if incoming < 0 or outgoing < 0 or elapsed > MAX_SAMPLE_GAP_SEC:
            # Counter reset or a long idle gap. Start a fresh interval.
            self.rate = None
        elif elapsed < 1:
            # Rapid forced probes must neither clear pressure nor amplify a burst.
            return self.rate
        else:
            self.rate = (incoming + outgoing) / elapsed
        self.previous = current
        return self.rate

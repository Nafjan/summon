"""Monotonic-clock liveness tracker (catches hung CLIs without screen scraping)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class LivenessTracker:
    startup_timeout_s: float = 60.0
    silence_timeout_s: float = 180.0
    wall_timeout_s: float = 600.0
    started_at: float = field(default_factory=time.monotonic)
    last_output_at: float | None = None

    def mark_output(self, now: float | None = None) -> None:
        self.last_output_at = time.monotonic() if now is None else now

    def check(self, now: float | None = None) -> str | None:
        """Return timeout reason ('wall_timeout' | 'startup_timeout' | 'silence_timeout') or None."""
        t = time.monotonic() if now is None else now
        if self.wall_timeout_s > 0 and (t - self.started_at) >= self.wall_timeout_s:
            return "wall_timeout"
        if self.last_output_at is None:
            if self.startup_timeout_s > 0 and (t - self.started_at) >= self.startup_timeout_s:
                return "startup_timeout"
            return None
        if self.silence_timeout_s > 0 and (t - self.last_output_at) >= self.silence_timeout_s:
            return "silence_timeout"
        return None

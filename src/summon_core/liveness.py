"""Monotonic-clock liveness tracker with overlapping multi-tool grace."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class LivenessTracker:
    startup_timeout_s: float = 120.0
    soft_silence_s: float = 300.0
    silence_timeout_s: float = 900.0
    tool_timeout_s: float = 900.0
    wall_timeout_s: float = 1800.0
    started_at: float = field(default_factory=time.monotonic)
    last_output_at: float | None = None
    last_event_at: float | None = None
    open_tools: dict[str, float] = field(default_factory=dict)
    _tool_seq: int = 0

    @property
    def open_tool(self) -> str | None:
        if not self.open_tools:
            return None
        return min(self.open_tools.items(), key=lambda kv: kv[1])[0]

    def mark_output(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self.last_output_at = t
        self.last_event_at = t

    def mark_tool_start(self, name: str, now: float | None = None, *, tool_id: str | None = None) -> str:
        t = time.monotonic() if now is None else now
        key = tool_id if (tool_id and tool_id not in self.open_tools) else None
        if not key:
            self._tool_seq += 1
            key = f"{name or 'tool'}#{self._tool_seq}"
        self.open_tools[key] = t
        self.last_event_at = t
        self.last_output_at = t
        return key

    def mark_tool_end(self, now: float | None = None, *, tool_id: str | None = None, name: str | None = None) -> None:
        t = time.monotonic() if now is None else now
        if tool_id and tool_id in self.open_tools:
            self.open_tools.pop(tool_id, None)
        elif name:
            # Close oldest matching unnamed tool entry
            matches = [k for k in self.open_tools if k == name or k.startswith(f"{name}#")]
            if matches:
                oldest = min(matches, key=lambda k: self.open_tools[k])
                self.open_tools.pop(oldest, None)
        elif self.open_tools:
            oldest = min(self.open_tools, key=lambda k: self.open_tools[k])
            self.open_tools.pop(oldest, None)
        self.last_event_at = t
        self.last_output_at = t

    def is_soft_stalled(self, now: float | None = None) -> bool:
        if self.open_tools:
            return False
        t = time.monotonic() if now is None else now
        ref = self.last_event_at or self.last_output_at
        return ref is not None and self.soft_silence_s > 0 and (t - ref) >= self.soft_silence_s

    def check(self, now: float | None = None) -> str | None:
        """Return timeout reason or None (active open tools use tool_timeout_s from oldest start)."""
        t = time.monotonic() if now is None else now
        if self.wall_timeout_s > 0 and (t - self.started_at) >= self.wall_timeout_s:
            return "wall_timeout"
        if self.open_tools:
            oldest_start = min(self.open_tools.values())
            if self.tool_timeout_s > 0 and (t - oldest_start) >= self.tool_timeout_s:
                return "tool_timeout"
            return None
        if self.last_output_at is None:
            if self.startup_timeout_s > 0 and (t - self.started_at) >= self.startup_timeout_s:
                return "startup_timeout"
            return None
        if self.silence_timeout_s > 0 and (t - self.last_output_at) >= self.silence_timeout_s:
            return "silence_timeout"
        return None

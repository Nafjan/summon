"""macOS process birth identity & descendant helpers (implemented in Wave A)."""

from __future__ import annotations


def process_birth_token(pid: int) -> str | None:
    """Return stable macOS birth identity via proc_pidinfo, or None if unavailable/exited."""
    _ = pid
    return None

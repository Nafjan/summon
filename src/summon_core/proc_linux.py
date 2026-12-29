"""Linux systemd-run --user --scope containment seam (Linux containment track).

Contract exported to src/summon_core/proc.py (keep all imports lazy so Windows CI stays clean):
- probe() -> bool
- wrap(argv: list[str], unit: str, *, grace_s: float = 2.0) -> list[str]
- stop_scope(unit: str, grace_s: float = 2.0) -> bool
- unit_dead(unit: str) -> bool
"""

from __future__ import annotations


def probe() -> bool:
    """Return True iff systemd-run --user --scope is usable on the current user D-Bus."""
    return False


def wrap(argv: list[str], unit: str, *, grace_s: float = 2.0) -> list[str]:
    """Wrap argv in systemd-run --user --scope --collect --quiet -p TimeoutStopSec=<grace> --unit=<unit> --."""
    _ = (unit, grace_s)
    return list(argv)


def stop_scope(unit: str, grace_s: float = 2.0) -> bool:
    """Stop the named user scope and return True ONLY when unit_dead(unit) confirms termination."""
    _ = (unit, grace_s)
    return False


def unit_dead(unit: str) -> bool:
    """Return True ONLY when the named unit is confirmed inactive/not-found (fail closed)."""
    _ = unit
    return False

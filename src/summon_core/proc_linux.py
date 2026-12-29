"""Transient user scopes. The caller owns launch intent and the exact unit name."""

from __future__ import annotations

_cached = None
_CGROUP_ROOT = "/sys/fs/cgroup"


def _manager():
    """A new user manager or bus replaces its socket. Never reuse a stale success."""
    import os
    import re
    import stat

    runtime = os.getenv("XDG_RUNTIME_DIR")
    bus = os.getenv("DBUS_SESSION_BUS_ADDRESS")
    address = re.escape(f"unix:path={runtime}/bus")
    if not runtime or (bus and not re.fullmatch(address + r"(?:,guid=[0-9a-fA-F]{32})?", bus)):
        return None
    try:
        keys = []
        for name in ("systemd/private", "bus"):
            info = os.stat(os.path.join(runtime, name))
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                return None
            keys.append((info.st_dev, info.st_ino, info.st_ctime_ns))
        return runtime, bus, tuple(keys)
    except (AttributeError, OSError):
        return None


def _run(argv: list[str], timeout: float) -> str | None:
    import subprocess

    global _cached
    try:
        p = subprocess.run(argv, timeout=timeout, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if p.returncode == 0:
            return p.stdout
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        pass
    _cached = None
    return None


def _valid(unit: str) -> bool:
    import re

    # proc.spawn_contained also issues 12 hex digits for non-attempt helpers.
    pattern = r"summon-(?:[0-9a-f]{8}-a[0-9]+-[0-9a-f]{8}|[0-9a-f]{12})\.scope"
    return isinstance(unit, str) and bool(re.fullmatch(pattern, unit))


def wrap(argv: list[str], unit: str, *, grace_s: float = 2.0) -> list[str]:
    import math

    if not _valid(unit) or not argv or not math.isfinite(grace_s) or grace_s <= 0:
        raise ValueError("invalid scope, command or stop timeout")
    # Without this flag systemd-run expands dollar expressions even after '--'.
    return ["systemd-run", "--user", "--scope", "--collect", "--quiet",
            "--expand-environment=no", f"--description=Summon-{unit}",
            "-p", f"TimeoutStopSec={grace_s}s", f"--unit={unit}", "--", *argv]


def probe() -> bool:
    import secrets
    import sys

    global _cached
    manager = _manager() if sys.platform == "linux" else None
    if manager is None:
        _cached = None
        return False
    if manager != _cached:
        unit = f"summon-{secrets.token_hex(4)}-a0-{secrets.token_hex(4)}.scope"
        result = _run(wrap(["/bin/cat", "/proc/self/cgroup"], unit), 3.0)
        if not result or f"0::{_group(unit)}" not in result.splitlines() or _manager() != manager:
            _cached = None
            return False
        _cached = manager
    return True


def _group(unit: str) -> str:
    import os

    uid = os.getuid()
    return f"/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{unit}"


def _empty(unit: str) -> bool:
    from pathlib import Path

    # cgroup v2 populated covers the entire subtree, including nested cgroups.
    root = Path(_CGROUP_ROOT)
    path = root / _group(unit).lstrip("/")
    try:
        fields = dict(line.split() for line in (path / "cgroup.events").read_text().splitlines())
        return fields.get("populated") == "0"
    except FileNotFoundError:
        # A collected scope has no directory. A hidden hierarchy is ambiguous.
        try:
            path.stat()
        except FileNotFoundError:
            return (root / "cgroup.controllers").is_file() and path.parent.is_dir()
        except OSError:
            pass
        return False
    except (OSError, ValueError):
        return False


def _state(unit: str) -> str | None:
    if not _valid(unit):
        return None
    manager = _manager()
    if manager is None:
        return None
    props = "Id,LoadState,ActiveState,Job,Transient,Description,ControlGroup"
    output = _run(["systemctl", "--user", "show", unit, f"--property={props}"], 0.5)
    if manager != _manager():
        return None
    if not output:
        return "retry"
    fields = dict(line.partition("=")[::2] for line in output.splitlines() if "=" in line)
    active = fields.get("ActiveState")
    # A timed-out stop leaves its own job alive until the last process dies.
    stopping = active == "deactivating" and fields.get("Job", "").isdigit()
    if fields.get("Id") != unit or (fields.get("Job") != "" and not stopping):
        return None
    if fields.get("LoadState") == "not-found":
        if active == "inactive" and fields.get("ControlGroup") == "" and fields.get("Transient") == "no":
            return "inactive"
        return None
    if (fields.get("LoadState") != "loaded" or fields.get("Transient") != "yes"
            or fields.get("Description") != f"Summon-{unit}"):
        return None
    group = fields.get("ControlGroup")
    if group == _group(unit) or (active == "inactive" and group == ""):
        return active
    return None


def unit_dead(unit: str) -> bool:
    """Check after launch is settled. Absence cannot rule out a future spawn."""
    return _state(unit) == "inactive" and _empty(unit)


def stop_scope(unit: str, grace_s: float = 2.0) -> bool:
    import math
    import time

    if not math.isfinite(grace_s) or grace_s < 0:
        return False
    manager = _manager()
    deadline = time.monotonic() + grace_s
    state = _state(unit)
    while state == "retry" and time.monotonic() < deadline and manager == _manager():
        time.sleep(0.025)
        state = _state(unit)
    if manager is None or manager != _manager():
        return False
    if state == "inactive":
        return unit_dead(unit)
    if state not in ("active", "deactivating"):
        return False
    escalate = _run(["systemctl", "--user", "stop", unit], max(0, deadline - time.monotonic()) + 0.25) is None
    deadline = time.monotonic() + 0.75
    while manager == _manager():
        state = _state(unit)
        if escalate and state in ("active", "deactivating") and manager == _manager():
            _run(["systemctl", "--user", "kill", "-s", "SIGKILL", unit], 0.5)
            escalate = False
            continue
        if state == "inactive" and unit_dead(unit):
            return manager == _manager()
        if time.monotonic() >= deadline:
            break
        time.sleep(0.025)
    return False

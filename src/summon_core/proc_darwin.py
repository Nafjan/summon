"""macOS process birth identity using proc_pidinfo (microsecond start time, no locale drift)."""

from __future__ import annotations

import ctypes
import errno
import os
import subprocess
import sys


def probe_process(pid: int) -> tuple[str, str | None]:
    """Return ('alive', birth_token), ('dead', None), or ('unavailable', None)."""
    if sys.platform != "darwin" or pid <= 0:
        return ("unavailable", None)
    try:
        try:
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        except OSError:
            libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libproc.proc_pidinfo.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
        ]
        libproc.proc_pidinfo.restype = ctypes.c_int
        ctypes.set_errno(0)
        buf = (ctypes.c_uint8 * 256)()
        ret = libproc.proc_pidinfo(int(pid), 3, ctypes.c_uint64(0), buf, ctypes.sizeof(buf))
        if ret >= 136:
            pbi_status = ctypes.c_uint32.from_buffer(buf, 4).value
            if pbi_status == 5:  # SZOMB
                return ("dead", None)
            tvsec = ctypes.c_uint64.from_buffer(buf, 120).value
            tvusec = ctypes.c_uint64.from_buffer(buf, 128).value
            if tvsec:
                return ("alive", f"darwin:{pid}:{tvsec}.{tvusec}")
        elif ret == 0 and ctypes.get_errno() == errno.ESRCH:
            return ("dead", None)
    except Exception:
        pass
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        env["TZ"] = "UTC"
        res = subprocess.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(int(pid))],
            env=env, capture_output=True, text=True, timeout=3,
        )
        if res.returncode == 0:
            first = next((ln.strip() for ln in res.stdout.splitlines() if ln.strip()), "")
            parts = first.split(None, 1)
            if not parts or parts[0].startswith("Z"):
                return ("dead", None)
            if len(parts) > 1 and parts[1].strip():
                return ("alive", f"darwin-ps:{pid}:{parts[1].strip()}")
            return ("dead", None)
        if not res.stderr.strip():
            return ("dead", None)
    except Exception:
        pass
    return ("unavailable", None)


def process_birth_token(pid: int) -> str | None:
    """Return stable macOS birth identity via libproc proc_pidinfo, or ps fallback."""
    state, tok = probe_process(pid)
    return tok if state == "alive" else None


def pgid_has_living(pgid: int) -> bool:
    """Return True if any non-zombie process belongs to pgid (fail-closed True on error)."""
    if sys.platform != "darwin" or pgid <= 0:
        return True
    try:
        out = subprocess.check_output(
            ["ps", "-ax", "-o", "pgid=", "-o", "stat="],
            text=True, stderr=subprocess.DEVNULL, timeout=3,
        )
    except Exception:
        return True
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) == int(pgid):
            if not parts[1].startswith("Z"):
                return True
    return False

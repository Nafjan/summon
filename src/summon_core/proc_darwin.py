"""macOS process birth identity using proc_pidinfo (microsecond start time, no locale drift)."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys


def process_birth_token(pid: int) -> str | None:
    """Return stable macOS birth identity via libproc proc_pidinfo, or conservative ps fallback."""
    if sys.platform != "darwin" or pid <= 0:
        return None
    try:
        # PROC_PIDTBSDINFO = 3, struct proc_bsdinfo start time fields (pbi_start_tvsec/tvusec)
        libproc = ctypes.CDLL("libproc.dylib")
        buf = (ctypes.c_uint8 * 256)()
        ret = libproc.proc_pidinfo(int(pid), 3, ctypes.c_uint64(0), buf, ctypes.sizeof(buf))
        if ret >= 136:
            tvsec = ctypes.c_uint64.from_buffer(buf, 120).value
            tvusec = ctypes.c_uint64.from_buffer(buf, 128).value
            if tvsec:
                return f"darwin:{pid}:{tvsec}.{tvusec}"
    except Exception:
        pass
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        env["TZ"] = "UTC"
        out = subprocess.check_output(
            ["ps", "-o", "lstart=", "-p", str(int(pid))],
            env=env, text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).strip()
        if out:
            return f"darwin-ps:{pid}:{out}"
    except Exception:
        pass
    return None

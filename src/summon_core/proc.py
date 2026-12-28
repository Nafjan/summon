"""Portable process-tree containment, hidden Windows spawns, and PID birth tokens."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Mapping

_NT = os.name == "nt"
_JOB_AVAILABLE = False
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JobObjectExtendedLimitInformation = 9

if _NT:  # pragma: no cover - platform-gated Windows kernel32 bindings
    try:
        import ctypes
        from ctypes import wintypes

        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        _k32.CreateJobObjectW.restype = wintypes.HANDLE
        _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        _k32.SetInformationJobObject.restype = wintypes.BOOL
        _k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        _k32.AssignProcessToJobObject.restype = wintypes.BOOL
        _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        _k32.TerminateJobObject.restype = wintypes.BOOL
        _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        _k32.CloseHandle.restype = wintypes.BOOL
        _k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _k32.OpenProcess.restype = wintypes.HANDLE
        _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _k32.GetProcessTimes.restype = wintypes.BOOL
        _k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        _JOB_AVAILABLE = True
    except Exception:
        _JOB_AVAILABLE = False

_BOOTSTRAP_PY = (
    "import json,msvcrt,os,subprocess,sys;"
    "h=int(sys.argv[1]);"
    "fd=msvcrt.open_osfhandle(h,os.O_RDONLY);"
    "go=os.read(fd,1);"
    "os.close(fd);"
    "sys.exit(125) if go!=b'G' else None;"
    "argv=json.loads(sys.argv[2]);"
    "r=subprocess.run(argv,stdin=sys.stdin,stdout=sys.stdout,stderr=sys.stderr,close_fds=True);"
    "sys.exit(r.returncode)"
)


def _hidden_startupinfo():
    if not _NT:
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


def popen_flags(*, detached: bool = False) -> dict:
    """Single platform spawn-flag definition (no flashing Windows consoles)."""
    if not _NT:
        return {"start_new_session": True}
    out: dict = {"startupinfo": _hidden_startupinfo()}
    if detached:
        out["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        out["creationflags"] = subprocess.CREATE_NO_WINDOW
    return out


def run_flags() -> dict:
    if not _NT:
        return {}
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": _hidden_startupinfo()}


def scrub_provider_env(env: Mapping[str, str]) -> dict[str, str]:
    """Strip internal Summon control variables before launching any vendor CLI."""
    return {
        k: v for k, v in env.items()
        if not k.startswith("SUMMON_")
    }


def _create_job(memory_limit_mb: int | None) -> tuple[int | None, bool]:
    if not (_NT and _JOB_AVAILABLE):
        return None, False
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        return None, False
    info = _EXTENDED_LIMIT()
    flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    hard_cap = False
    if memory_limit_mb and memory_limit_mb > 0:
        flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = int(memory_limit_mb) * 1024 * 1024
        hard_cap = True
    info.BasicLimitInformation.LimitFlags = flags
    ok = _k32.SetInformationJobObject(
        job, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
    )
    if not ok:
        _k32.CloseHandle(job)
        return None, False
    return int(job), hard_cap


@dataclass
class ContainedProcess:
    proc: subprocess.Popen[bytes]
    job_handle: int | None = None
    hard_cap: bool = False
    birth: str | None = None

    @property
    def pid(self) -> int:
        return self.proc.pid


def spawn_contained(
    argv: list[str],
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stdin_pipe: bool = True,
    memory_limit_mb: int | None = None,
    require_containment: bool = False,
) -> ContainedProcess:
    """Spawn a child tree inside a kill-on-close Job Object (Win) or session (POSIX).

    On Windows, a tiny Python bootstrap waits for a single 'G' byte over a control pipe
    so the Job Object is assigned BEFORE the vendor executable is ever spawned,
    eliminating the post-spawn grandchild escape race.
    """
    import json

    clean_env = scrub_provider_env(env) if env is not None else scrub_provider_env(os.environ)
    kwargs = popen_flags(detached=False)
    stdin_arg = subprocess.PIPE if stdin_pipe else subprocess.DEVNULL

    if _NT and _JOB_AVAILABLE:
        import msvcrt

        r_fd, w_fd = os.pipe()
        r_handle = msvcrt.get_osfhandle(r_fd)
        os.set_handle_inheritable(r_handle, True)
        boot_argv = [sys.executable, "-c", _BOOTSTRAP_PY, str(r_handle), json.dumps(argv)]
        proc = subprocess.Popen(
            boot_argv,
            cwd=cwd,
            env=clean_env,
            stdin=stdin_arg,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=False,
            **kwargs,
        )
        os.close(r_fd)
        job_handle, hard_cap = _create_job(memory_limit_mb)
        assigned = False
        if job_handle is not None:
            assigned = bool(_k32.AssignProcessToJobObject(job_handle, ctypes.c_void_p(int(proc._handle))))
            if not assigned:
                _k32.CloseHandle(job_handle)
                job_handle = None
                hard_cap = False
        if require_containment and not assigned:
            os.close(w_fd)
            proc.kill()
            proc.wait(timeout=5)
            raise RuntimeError("mandatory Windows Job Object containment failed")
        os.write(w_fd, b"G")
        os.close(w_fd)
        return ContainedProcess(proc=proc, job_handle=job_handle, hard_cap=hard_cap,
                                birth=process_birth_token(proc.pid))

    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=clean_env,
        stdin=stdin_arg,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **kwargs,
    )
    return ContainedProcess(proc=proc, job_handle=None, hard_cap=False,
                            birth=process_birth_token(proc.pid))


def stop_tree(cp: ContainedProcess, *, grace_s: float = 2.0) -> bool:
    """Terminate the entire process tree regardless of whether the leader already exited."""
    if _NT and cp.job_handle:
        handle = cp.job_handle
        cp.job_handle = None
        terminated = False
        try:
            terminated = bool(_k32.TerminateJobObject(handle, 1))
        finally:
            closed = bool(_k32.CloseHandle(handle))
        try:
            cp.proc.wait(timeout=max(0.5, grace_s))
        except subprocess.TimeoutExpired:
            pass
        return terminated or closed

    if not _NT:
        try:
            pgid = os.getpgid(cp.proc.pid)
        except OSError:
            pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + max(0.2, grace_s)
            while time.monotonic() < deadline and cp.proc.poll() is None:
                time.sleep(0.05)
            if cp.proc.poll() is None:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
    if cp.proc.poll() is None:
        cp.proc.kill()
    try:
        cp.proc.wait(timeout=max(0.5, grace_s))
    except subprocess.TimeoutExpired:
        return False
    return True


def close_job(cp: ContainedProcess) -> None:
    if _NT and cp.job_handle:
        handle = cp.job_handle
        cp.job_handle = None
        try:
            _k32.CloseHandle(handle)
        except Exception:
            pass


def process_birth_token(pid: int) -> str | None:
    """Return a platform-specific PID start-time identity token (never raises)."""
    if pid <= 0:
        return None
    if _NT and _JOB_AVAILABLE:
        handle = _k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            c, e, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not _k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                return None
            ft = (c.dwHighDateTime << 32) | c.dwLowDateTime
            return f"win:{pid}:{ft}"
        finally:
            _k32.CloseHandle(handle)
    if os.path.exists(f"/proc/{pid}/stat"):
        try:
            txt = open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace").read()
            tail = txt.rsplit(")", 1)[1].split()
            start_ticks = tail[19]
            return f"linux:{pid}:{start_ticks}"
        except Exception:
            return None
    return f"pid:{pid}"


def is_process_alive(pid: int | None, birth: str | None) -> bool:
    if not pid or pid <= 0:
        return False
    current = process_birth_token(int(pid))
    if current is None:
        return False
    if birth is None:
        return True
    return current == birth

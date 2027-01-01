"""Portable process-tree containment, handle-isolated Windows spawns, and birth tokens."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Mapping

_NT = os.name == "nt"
_BOOT_ID_CACHE: str | None = None
_JOB_AVAILABLE = False
_k32 = None
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JobObjectExtendedLimitInformation = 9
_STILL_ACTIVE = 259
_CMD_META_RE = re.compile(r'["%^&|<>!]')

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
        _k32.GetExitCodeProcess.restype = wintypes.BOOL
        _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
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
        _k32 = None
        _JOB_AVAILABLE = False

_BOOTSTRAP_PY = (
    "import json,msvcrt,os,subprocess,sys;"
    "fd=msvcrt.open_osfhandle(int(sys.argv[1]),os.O_RDONLY);"
    "go=os.read(fd,1);"
    "os.close(fd);"
    "sys.exit(125) if go!=b'G' else None;"
    "argv=json.loads(sys.argv[2]);"
    "si=subprocess.STARTUPINFO();"
    "si.dwFlags|=subprocess.STARTF_USESHOWWINDOW;si.wShowWindow=0;"
    "r=subprocess.run(argv,stdin=sys.stdin,stdout=sys.stdout,stderr=sys.stderr,"
    "close_fds=True,creationflags=0x08000000,startupinfo=si);"
    "sys.exit(r.returncode)"
)


def _hidden_startupinfo(*, handle_list: list[int] | None = None):
    if not _NT or not hasattr(subprocess, "STARTUPINFO"):
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
    info.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    if handle_list:
        info.lpAttributeList = {"handle_list": handle_list}
    return info


def popen_flags(*, detached: bool = False, handle_list: list[int] | None = None) -> dict:
    if not _NT:
        return {"start_new_session": True}
    out: dict = {}
    si = _hidden_startupinfo(handle_list=handle_list)
    if si is not None:
        out["startupinfo"] = si
    if detached:
        out["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    else:
        out["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return out


def run_flags() -> dict:
    if not _NT:
        return {}
    out: dict = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    si = _hidden_startupinfo()
    if si is not None:
        out["startupinfo"] = si
    return out


def check_cmd_shim_safety(argv: list[str]) -> None:
    """Block cmd.exe metacharacter injection when targeting .cmd/.bat shims on Windows."""
    if not _NT or not argv:
        return
    exe = argv[0].lower()
    if exe.endswith((".cmd", ".bat")):
        for arg in argv[1:]:
            if _CMD_META_RE.search(str(arg)):
                raise ValueError(f"unsafe cmd.exe metacharacter in argument for {argv[0]!r}")


def apply_env_overrides(base: Mapping[str, str], overrides: Mapping[str, str | None]) -> dict[str, str]:
    """Strip SUMMON_* control vars; apply overrides where None means explicit unset."""
    env = {k: v for k, v in base.items() if not k.startswith("SUMMON_")}
    for k, v in overrides.items():
        if k.startswith("SUMMON_"):
            continue
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    return env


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


class ContainmentUnavailableError(RuntimeError):
    """Raised before Popen when mandatory OS-level containment is unavailable."""


@dataclass
class ContainedProcess:
    proc: subprocess.Popen[bytes]
    job_handle: int | None = None
    pgid: int | None = None
    contained: bool = False
    hard_cap: bool = False
    birth: str | None = None
    scope_unit: str | None = None

    @property
    def pid(self) -> int:
        return self.proc.pid


def containment_available() -> bool:
    """Return True iff OS-level full-tree containment is currently available."""
    if sys.platform == "linux":
        from summon_core import proc_linux

        return bool(proc_linux.probe())
    if _NT:
        return bool(_JOB_AVAILABLE)
    return True


def spawn_contained(
    argv: list[str],
    *,
    cwd: str | None = None,
    env: Mapping[str, str | None] | None = None,
    stdin_pipe: bool = True,
    memory_limit_mb: int | None = None,
    require_containment: bool = False,
    unit_hint: str | None = None,
) -> ContainedProcess:
    """Spawn a child tree inside a kill-on-close Job Object (Win) or session (POSIX)."""
    check_cmd_shim_safety(argv)
    clean_env = (
        apply_env_overrides(os.environ, env) if env is not None
        else apply_env_overrides(os.environ, {})
    )
    stdin_arg = subprocess.PIPE if stdin_pipe else subprocess.DEVNULL

    if _NT and _JOB_AVAILABLE:
        import msvcrt

        r_fd, w_fd = os.pipe()
        r_closed = False
        w_closed = False
        proc = None
        job_handle = None
        try:
            r_handle = msvcrt.get_osfhandle(r_fd)
            os.set_handle_inheritable(r_handle, True)
            boot_argv = [sys.executable, "-c", _BOOTSTRAP_PY, str(r_handle), json.dumps(argv)]
            kwargs = popen_flags(detached=False, handle_list=[int(r_handle)])
            proc = subprocess.Popen(
                boot_argv,
                cwd=cwd,
                env=clean_env,
                stdin=stdin_arg,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                **kwargs,
            )
            os.close(r_fd)
            r_closed = True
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
                w_closed = True
                proc.kill()
                proc.wait(timeout=5)
                raise ContainmentUnavailableError("containment_unavailable: mandatory Windows Job Object containment failed")
            os.write(w_fd, b"G")
            os.close(w_fd)
            w_closed = True
            return ContainedProcess(
                proc=proc, job_handle=job_handle, contained=assigned,
                hard_cap=hard_cap, birth=process_birth_token(proc.pid),
            )
        except BaseException:
            if not r_closed:
                os.close(r_fd)
            if not w_closed:
                os.close(w_fd)
            if job_handle is not None:
                _k32.CloseHandle(job_handle)
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            raise

    scope_unit: str | None = None
    spawn_argv = argv
    contained = not _NT
    if sys.platform == "linux":
        from summon_core import proc_linux

        if proc_linux.probe():
            raw_unit = unit_hint or f"summon-{os.urandom(6).hex()}.scope"
            scope_unit = raw_unit if raw_unit.endswith(".scope") else f"{raw_unit}.scope"
            spawn_argv = proc_linux.wrap(argv, scope_unit)
            contained = True
        else:
            contained = False
            if require_containment:
                raise ContainmentUnavailableError(
                    "containment_unavailable: Linux user systemd manager unavailable at launch"
                )

    if require_containment and not contained:
        raise ContainmentUnavailableError("containment_unavailable: mandatory OS containment unavailable at launch")

    proc = subprocess.Popen(
        spawn_argv,
        cwd=cwd,
        env=clean_env,
        stdin=stdin_arg,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **popen_flags(detached=False),
    )
    return ContainedProcess(
        proc=proc, job_handle=None, pgid=proc.pid if not _NT else None,
        contained=contained, hard_cap=False, birth=process_birth_token(proc.pid),
        scope_unit=scope_unit,
    )


def stop_process_group(cp: ContainedProcess, *, grace_s: float = 2.0) -> bool:
    """Best-effort fallback stop for leader/process group (does not certify escaped descendants)."""
    if _NT:
        if cp.proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(cp.proc.pid)],
                           capture_output=True, **run_flags())
        try:
            cp.proc.wait(timeout=max(0.5, grace_s))
        except subprocess.TimeoutExpired:
            return False
        return cp.proc.poll() is not None
    pgid = cp.pgid or cp.proc.pid
    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + max(0.2, grace_s)
    while time.monotonic() < deadline and cp.proc.poll() is None:
        time.sleep(0.05)
    # Always send SIGKILL to process group to reap any grandchildren still in the group
    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            pass
    try:
        cp.proc.wait(timeout=max(0.5, grace_s))
    except subprocess.TimeoutExpired:
        return False
    return cp.proc.poll() is not None


def stop_tree(cp: ContainedProcess, *, grace_s: float = 2.0) -> bool:
    """Terminate entire process tree whether or not the leader already exited."""
    if sys.platform == "linux" and cp.scope_unit:
        from summon_core import proc_linux

        stopped = bool(proc_linux.stop_scope(cp.scope_unit, grace_s))
        try:
            cp.proc.wait(timeout=max(0.2, grace_s))
        except subprocess.TimeoutExpired:
            pass
        if cp.proc.poll() is None:
            # Launcher may be delayed before registering the scope: stop it directly, then re-stop scope.
            try:
                cp.proc.terminate()
            except OSError:
                pass
            if hasattr(os, "killpg"):
                try:
                    os.killpg(cp.pgid or cp.proc.pid, signal.SIGTERM)
                except OSError:
                    pass
            try:
                cp.proc.wait(timeout=max(0.2, grace_s))
            except subprocess.TimeoutExpired:
                pass
            if cp.proc.poll() is None:
                try:
                    cp.proc.kill()
                except OSError:
                    pass
                if hasattr(os, "killpg"):
                    try:
                        os.killpg(cp.pgid or cp.proc.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
                    except OSError:
                        pass
                try:
                    cp.proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            if cp.proc.poll() is None:
                return False
            stopped = bool(proc_linux.stop_scope(cp.scope_unit, grace_s))
        return bool(cp.proc.poll() is not None and stopped and proc_linux.unit_dead(cp.scope_unit))
    if _NT:
        if cp.job_handle:
            handle = cp.job_handle
            cp.job_handle = None
            terminated = False
            try:
                terminated = bool(_k32.TerminateJobObject(handle, 1))
            finally:
                _k32.CloseHandle(handle)
            try:
                cp.proc.wait(timeout=max(0.5, grace_s))
            except subprocess.TimeoutExpired:
                pass
            return terminated
        stop_process_group(cp, grace_s=grace_s)
        return False
    if sys.platform == "linux":
        # Uncontained Linux fallback: reap the group, but never claim escaped setsid descendants are dead.
        stop_process_group(cp, grace_s=grace_s)
        return False
    return stop_process_group(cp, grace_s=grace_s)


def close_job(cp: ContainedProcess) -> None:
    if _NT and cp.job_handle:
        handle = cp.job_handle
        cp.job_handle = None
        try:
            _k32.CloseHandle(handle)
        except Exception:
            pass


def _linux_boot_id() -> str | None:
    global _BOOT_ID_CACHE
    if sys.platform != "linux":
        return None
    if _BOOT_ID_CACHE is not None:
        return _BOOT_ID_CACHE
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        if val:
            _BOOT_ID_CACHE = val
            return val
    except OSError:
        return None
    return None


def birth_token_pid(token: str | None) -> int | None:
    """Parse PID from an OS birth token (format: <os>:<pid>:...)."""
    if not token:
        return None
    parts = str(token).split(":")
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])
    return None


def _linux_birth_matches_boot(birth: str | None) -> bool:
    if sys.platform != "linux" or not birth:
        return False
    parts = str(birth).split(":")
    cur_boot = _linux_boot_id()
    return bool(len(parts) >= 4 and parts[0] == "linux" and cur_boot and parts[3] == cur_boot)


def linux_birth_is_prior_boot(birth: str | None) -> bool:
    """Return True ONLY when birth carries a valid 4-part Linux boot_id different from current boot."""
    if sys.platform != "linux" or not birth:
        return False
    parts = str(birth).split(":")
    cur_boot = _linux_boot_id()
    return bool(len(parts) >= 4 and parts[0] == "linux" and cur_boot and parts[3] and parts[3] != cur_boot)


def _birth_matches_os(birth: str | None) -> bool:
    if not birth:
        return False
    prefix = str(birth).split(":", 1)[0]
    if _NT:
        return prefix == "win"
    if sys.platform == "darwin":
        return prefix in ("darwin", "darwin-ps", "posix")
    if sys.platform == "linux":
        return prefix == "linux"
    return prefix == "posix"


def make_scope_unit_hint(root_tag: str, attempt_id: int) -> str | None:
    """Generate a Linux systemd scope unit name (matching proc_linux._valid) ONLY on Linux."""
    if sys.platform != "linux":
        return None
    return f"summon-{root_tag}-a{int(attempt_id)}-{os.urandom(4).hex()}.scope"


def stop_scope_unit(scope_unit: str | None, *, grace_s: float = 2.0) -> bool:
    """Stop a Linux systemd user scope unit if applicable; fail closed otherwise."""
    if sys.platform == "linux" and scope_unit:
        from summon_core import proc_linux

        return bool(proc_linux.stop_scope(scope_unit, grace_s))
    return False


def process_birth_token(pid: int) -> str | None:
    """Return OS birth identity for a LIVING process, or None if exited/absent."""
    if pid <= 0:
        return None
    if _NT and _k32 is not None:
        handle = _k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            code = wintypes.DWORD(0)
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
                return None
            c, e, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not _k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                return None
            ft = (c.dwHighDateTime << 32) | c.dwLowDateTime
            return f"win:{pid}:{ft}"
        finally:
            _k32.CloseHandle(handle)
    if sys.platform == "darwin":
        from summon_core import proc_darwin

        return proc_darwin.process_birth_token(int(pid))
    if os.path.exists(f"/proc/{pid}/stat"):
        try:
            txt = open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace").read()
            tail = txt.rsplit(")", 1)[1].split()
            if tail[0] == "Z":  # zombie
                return None
            boot = _linux_boot_id()
            return f"linux:{pid}:{tail[19]}:{boot}" if boot else f"linux:{pid}:{tail[19]}"
        except Exception:
            return None
    if os.name == "nt":
        # Never call os.kill(pid, 0) on Windows: signal 0 is CTRL_C_EVENT.
        return None
    try:
        os.kill(int(pid), 0)
    except OSError:
        return None
    return f"posix:{pid}"


def is_process_alive(pid: int | None, birth: str | None) -> bool:
    if not pid or pid <= 0:
        return False
    if birth is not None and not _birth_matches_os(birth):
        return False
    if sys.platform == "darwin":
        from summon_core import proc_darwin

        state, current = proc_darwin.probe_process(int(pid))
        if state == "unavailable":
            return True
        if state == "dead" or current is None:
            return False
        return True if birth is None else (current == birth)
    current = process_birth_token(int(pid))
    if current is None:
        return False
    if birth is None:
        return True
    if current == birth:
        return True
    # Conservative pre-upgrade handling: legacy 3-part Linux tokens without boot_id match a live process.
    if sys.platform == "linux":
        b_str = str(birth)
        if b_str.startswith("linux:") and len(b_str.split(":")) == 3 and current.startswith(b_str + ":"):
            return True
    return False


def _posix_pgid_alive(pgid: int) -> bool:
    if sys.platform == "darwin":
        from summon_core import proc_darwin

        return bool(proc_darwin.pgid_has_living(pgid))
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def kill_pid_tree(
    pid: int | None, birth: str | None, *, scope_unit: str | None = None, grace_s: float = 1.5,
) -> bool:
    """Terminate an orphaned process tree ONLY after verifying its OS birth token."""
    if not pid or pid <= 0 or not birth or not _birth_matches_os(birth):
        return False
    if sys.platform == "linux" and scope_unit:
        from summon_core import proc_linux

        proc_linux.stop_scope(scope_unit, grace_s)
        if is_process_alive(pid, birth):
            if not _linux_birth_matches_boot(birth):
                return False
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + max(0.2, grace_s)
            while time.monotonic() < deadline and is_process_alive(pid, birth):
                time.sleep(0.05)
            if is_process_alive(pid, birth):
                try:
                    os.kill(int(pid), getattr(signal, "SIGKILL", signal.SIGTERM))
                except OSError:
                    pass
                k_deadline = time.monotonic() + 0.3
                while time.monotonic() < k_deadline and is_process_alive(pid, birth):
                    time.sleep(0.05)
            if is_process_alive(pid, birth):
                return False
            proc_linux.stop_scope(scope_unit, grace_s)
        return bool(not is_process_alive(pid, birth) and proc_linux.unit_dead(scope_unit))
    if sys.platform == "linux" and not _linux_birth_matches_boot(birth):
        # Never send group signals using an earlier boot or missing boot identity.
        return False
    if not is_process_alive(pid, birth):
        return False
    if _NT:
        try:
            res = subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))], capture_output=True, **run_flags())
        except OSError:
            return False
        if res.returncode != 0:
            return False
        deadline = time.monotonic() + max(0.3, grace_s)
        while time.monotonic() < deadline and is_process_alive(pid, birth):
            time.sleep(0.05)
        return not is_process_alive(pid, birth)
    try:
        pgid = os.getpgid(int(pid))
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return False if sys.platform == "linux" else (not is_process_alive(pid, birth))
    deadline = time.monotonic() + max(0.3, grace_s)
    while time.monotonic() < deadline and is_process_alive(pid, birth):
        time.sleep(0.05)
    if is_process_alive(pid, birth):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    kill_deadline = time.monotonic() + 0.3
    while time.monotonic() < kill_deadline:
        alive = is_process_alive(pid, birth)
        pg_alive = False
        if pgid == int(pid):
            pg_alive = _posix_pgid_alive(pgid)
        if not alive and not pg_alive:
            return False if sys.platform == "linux" else True
        time.sleep(0.05)
    if sys.platform == "linux":
        # Without a cgroup scope_unit, escaped setsid grandchildren cannot be proven dead.
        return False
    if is_process_alive(pid, birth):
        return False
    if pgid == int(pid):
        return not _posix_pgid_alive(pgid)
    return True


def verify_descendants_dead(
    pid: int | None, birth: str | None, *, scope_unit: str | None = None, grace_s: float = 1.0,
) -> bool:
    """Confirm no descendants survive after a leader process has already exited."""
    if birth and not _birth_matches_os(birth):
        return False
    if sys.platform == "linux" and scope_unit:
        from summon_core import proc_linux

        if pid and pid > 0 and is_process_alive(pid, birth):
            return False
        return bool(proc_linux.unit_dead(scope_unit))
    if not pid or pid <= 0:
        return True
    if not birth:
        return False
    if _NT:
        return False
    if sys.platform == "linux":
        # Best-effort pgid cleanup ONLY for current boot, then fail closed without a scope.
        if _linux_birth_matches_boot(birth) and process_birth_token(int(pid)) is None and hasattr(os, "killpg"):
            for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
                try:
                    os.killpg(int(pid), sig)
                except OSError:
                    pass
        return False
    if sys.platform == "darwin":
        from summon_core import proc_darwin

        state, _ = proc_darwin.probe_process(int(pid))
        if state != "dead":
            return False
    elif process_birth_token(int(pid)) is not None:
        return False
    pgid = int(pid)
    if not _posix_pgid_alive(pgid):
        return True
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + max(0.2, grace_s)
    while time.monotonic() < deadline:
        if not _posix_pgid_alive(pgid):
            return True
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    kill_deadline = time.monotonic() + 0.3
    while time.monotonic() < kill_deadline:
        if not _posix_pgid_alive(pgid):
            return True
        time.sleep(0.05)
    return False

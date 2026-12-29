"""Portable tests and opt-in Linux tests for user-manager scopes."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from summon_core import proc, proc_linux
from summon_core.lease import acquire_lease
from summon_core.store import Store


UNIT = "summon-0123abcd-a1-deadbeef.scope"
GROUP = f"/user.slice/user-1000.slice/user@1000.service/app.slice/{UNIT}"


def _state(**overrides: str) -> str:
    fields = {
        "Id": UNIT,
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "Transient": "yes",
        "Description": f"Summon-{UNIT}",
        "ControlGroup": GROUP,
        "Job": "",
    }
    return "\n".join(f"{key}={value}" for key, value in (fields | overrides).items())


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_linux, "_manager", lambda: ("manager", 1))
    monkeypatch.setattr(proc_linux, "_group", lambda unit: GROUP)
    monkeypatch.setattr(proc_linux, "_empty", lambda unit: True)


@pytest.mark.parametrize(
    ("show", "empty", "dead"),
    [
        (_state(), True, True),
        (_state(LoadState="not-found", Transient="no", Description="", ControlGroup=""), True, True),
        (_state(), False, False),
        (_state(ActiveState="active"), True, False),
        (_state(Job="99"), True, False),
        (_state(Description="Foreign scope"), True, False),
        (_state(ControlGroup="/unrelated.scope"), True, False),
        (_state(Transient="no"), True, False),
        (_state(Id="foreign.scope"), True, False),
        (_state(LoadState="not-found", ActiveState="active"), True, False),
        ("ActiveState=inactive", True, False),
        (None, True, False),
    ],
)
def test_unit_dies_only_with_unambiguous_proof(
    manager: None,
    monkeypatch: pytest.MonkeyPatch,
    show: str | None,
    empty: bool,
    dead: bool,
) -> None:
    calls = []

    def run(argv: list[str], timeout: float) -> str | None:
        calls.append(argv)
        assert timeout > 0
        return show

    monkeypatch.setattr(proc_linux, "_run", run)
    monkeypatch.setattr(proc_linux, "_empty", lambda unit: empty)
    assert proc_linux.unit_dead(UNIT) is dead
    assert calls
    for argv in calls:
        assert argv[0] == "systemctl"
        assert {"--user", "show", UNIT}.issubset(argv)


def test_unavailable_manager_never_confirms_death(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

    def run(argv: list[str], timeout: float) -> str:
        pytest.fail("must not call the user manager without a session bus")

    monkeypatch.setattr(proc_linux, "_run", run)
    monkeypatch.setattr(proc_linux, "_cached", None)
    assert proc_linux.probe() is False
    assert proc_linux.unit_dead(UNIT) is False
    assert proc_linux.stop_scope(UNIT, grace_s=0.1) is False


def test_spawn_facade_without_user_bus_uses_uncontained_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(proc, "_NT", False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    worker = SimpleNamespace(pid=40)
    argv = ["example", "$HOME"]

    def popen(command: list[str], **options) -> SimpleNamespace:
        assert command == argv
        assert options["start_new_session"] is True
        return worker

    monkeypatch.setattr(proc.subprocess, "Popen", popen)
    monkeypatch.setattr(proc, "process_birth_token", lambda pid: None)
    cp = proc.spawn_contained(argv, unit_hint=UNIT)
    assert cp.proc is worker
    assert not cp.contained
    assert cp.scope_unit is None
    assert cp.pgid == worker.pid
    assert not proc.verify_descendants_dead(cp.pid, cp.birth, scope_unit=cp.scope_unit)


def test_manager_accepts_local_bus_address_with_guid(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = "/example-runtime"
    address = f"unix:path={runtime}/bus,guid=000102030405060708090a0b0c0d0e0f"
    paths = []

    def socket_stat(path: str) -> SimpleNamespace:
        paths.append(path)
        return SimpleNamespace(
            st_mode=stat.S_IFSOCK, st_uid=1000, st_dev=1, st_ino=len(paths), st_ctime_ns=2
        )

    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", address)
    with monkeypatch.context() as patch:
        patch.setattr(os, "getuid", lambda: 1000, raising=False)
        patch.setattr(os, "stat", socket_stat)
        manager = proc_linux._manager()
    assert manager is not None
    assert paths == [os.path.join(runtime, endpoint) for endpoint in ("systemd/private", "bus")]


def test_probe_rechecks_when_manager_identity_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = ("manager", 1)
    available = True
    units = []

    def run(argv: list[str], timeout: float) -> str | None:
        unit = next(arg.removeprefix("--unit=") for arg in argv if arg.startswith("--unit="))
        units.append(unit)
        return f"0::{proc_linux._group(unit)}\n" if available else None

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(proc_linux, "_cached", None)
    monkeypatch.setattr(proc_linux, "_manager", lambda: manager)
    monkeypatch.setattr(proc_linux, "_group", lambda unit: f"/expected.slice/{unit}")
    monkeypatch.setattr(proc_linux, "_run", run)
    assert proc_linux.probe()
    assert proc_linux.probe()
    assert len(units) == 1
    manager = ("manager", 2)
    available = False
    assert not proc_linux.probe()
    available = True
    assert proc_linux.probe()
    assert len(units) == len(set(units)) == 3


def test_probe_rejects_unexpected_cgroup(
    manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(proc_linux, "_cached", None)
    monkeypatch.setattr(proc_linux, "_run", lambda argv, timeout: "0::/unexpected.slice\n")
    assert not proc_linux.probe()


def test_unit_dead_rejects_show_reply_after_manager_changes(
    manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = ("manager", 1)

    def run(argv: list[str], timeout: float) -> str:
        nonlocal identity
        assert "show" in argv
        identity = ("manager", 2)
        return _state()

    monkeypatch.setattr(proc_linux, "_manager", lambda: identity)
    monkeypatch.setattr(proc_linux, "_run", run)
    assert not proc_linux.unit_dead(UNIT)


def test_stop_scope_never_targets_proven_foreign_unit(
    manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(argv: list[str], timeout: float) -> str:
        assert "show" in argv
        return _state(Description="Foreign scope")

    monkeypatch.setattr(proc_linux, "_run", run)
    assert proc_linux.stop_scope(UNIT, grace_s=0.1) is False


@pytest.mark.parametrize(
    "unit",
    [
        "summon-*.scope",
        "foreign.scope",
        "--all",
        "../summon-0123abcd-a1-deadbeef.scope",
        "summon-0123abcd-aX-deadbeef.scope",
    ],
)
def test_unsafe_scope_name_is_rejected_before_systemctl(
    manager: None, monkeypatch: pytest.MonkeyPatch, unit: str
) -> None:
    def run(argv: list[str], timeout: float) -> str:
        pytest.fail("unsafe scope name reached systemctl")

    monkeypatch.setattr(proc_linux, "_run", run)
    assert not proc_linux.unit_dead(unit)
    assert not proc_linux.stop_scope(unit, grace_s=0.1)
    with pytest.raises(ValueError):
        proc_linux.wrap(["example"], unit)


@pytest.mark.parametrize(
    ("scope_exists", "events", "empty"),
    [
        (True, "populated 0\nfrozen 0\n", True),
        (True, "populated 1\nfrozen 0\n", False),
        (True, "populated\n", False),
        (False, None, True),
        (True, None, False),
    ],
    ids=["empty", "populated", "malformed", "collected", "missing-events"],
)
def test_recursive_cgroup_population(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope_exists: bool,
    events: str | None,
    empty: bool,
) -> None:
    monkeypatch.setattr(proc_linux, "_CGROUP_ROOT", str(tmp_path))
    monkeypatch.setattr(proc_linux, "_group", lambda unit: GROUP)
    (tmp_path / "cgroup.controllers").touch()
    group = tmp_path / GROUP.lstrip("/")
    group.parent.mkdir(parents=True)
    if scope_exists:
        group.mkdir()
    if events is not None:
        (group / "cgroup.events").write_text(events, encoding="utf-8")
    assert proc_linux._empty(UNIT) is empty


@pytest.mark.parametrize("escalate", [False, True])
def test_stop_scope_checks_death_after_stop_or_kill(
    manager: None, monkeypatch: pytest.MonkeyPatch, escalate: bool
) -> None:
    active = "active"
    signal_commands = []

    def run(argv: list[str], timeout: float) -> str | None:
        nonlocal active
        assert argv[0] == "systemctl"
        assert UNIT in argv and "--user" in argv
        if "show" in argv:
            job = "99" if active == "deactivating" else ""
            return _state(ActiveState=active, Job=job)
        if "stop" in argv:
            signal_commands.append("stop")
            if escalate:
                active = "deactivating"
                return None
            active = "inactive"
            return ""
        assert "kill" in argv
        assert "SIGKILL" in argv
        signal_commands.append("kill")
        active = "inactive"
        return ""

    monkeypatch.setattr(proc_linux, "_run", run)
    monkeypatch.setattr(proc_linux, "_empty", lambda unit: active == "inactive")
    assert proc_linux.stop_scope(UNIT, grace_s=0.1)
    assert signal_commands == (["stop", "kill"] if escalate else ["stop"])


def test_stop_scope_recovers_after_first_show_timeout(
    manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    timed_out = False
    stopped = False

    def run(argv: list[str], timeout: float) -> str | None:
        nonlocal stopped, timed_out
        assert argv[0] == "systemctl"
        assert UNIT in argv and "--user" in argv
        if "show" in argv:
            if not timed_out:
                timed_out = True
                return None
            return _state(ActiveState="inactive" if stopped else "active")
        assert "stop" in argv
        stopped = True
        return ""

    monkeypatch.setattr(proc_linux, "_run", run)
    assert proc_linux.stop_scope(UNIT, grace_s=0.1)
    assert stopped


def test_timed_out_stop_escalates_after_ownership_is_verified_again(
    manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop_requested = show_timed_out = deactivation_verified = killed = False

    def run(argv: list[str], timeout: float) -> str | None:
        nonlocal stop_requested, show_timed_out, deactivation_verified, killed
        assert argv[0] == "systemctl"
        assert UNIT in argv and "--user" in argv
        if "show" in argv:
            if killed:
                return _state()
            if not stop_requested:
                return _state(ActiveState="active")
            if not show_timed_out:
                show_timed_out = True
                return None
            deactivation_verified = True
            return _state(ActiveState="deactivating", Job="99")
        if "stop" in argv:
            stop_requested = True
            return None
        assert "kill" in argv and "SIGKILL" in argv
        assert deactivation_verified
        killed = True
        return ""

    monkeypatch.setattr(proc_linux, "_run", run)
    monkeypatch.setattr(proc_linux, "_empty", lambda unit: killed)
    assert proc_linux.stop_scope(UNIT, grace_s=0.1)
    assert stop_requested and show_timed_out and killed


def test_wrap_retains_literal_arguments_and_scope_options() -> None:
    argv = ["example", "$HOME", "two words", "", "--"]
    wrapped = proc_linux.wrap(argv, UNIT, grace_s=0.25)
    assert wrapped[:5] == ["systemd-run", "--user", "--scope", "--collect", "--quiet"]
    assert "--expand-environment=no" in wrapped
    assert f"--unit={UNIT}" in wrapped
    assert wrapped[wrapped.index("-p") + 1] in {"TimeoutStopSec=0.25", "TimeoutStopSec=0.25s"}
    assert wrapped[wrapped.index("--") + 1:] == argv
    helper_unit = "summon-0123456789ab.scope"
    assert f"--unit={helper_unit}" in proc_linux.wrap(argv, helper_unit)


live_linux = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("SUMMON_LIVE_LINUX") != "1",
    reason="requires SUMMON_LIVE_LINUX=1 on Linux with a user manager",
)

GRACE = 0.5
DOUBLE_FORK = """
import os
from pathlib import Path
import sys
import time

if os.fork() != 0:
    if len(sys.argv) > 2:
        if sys.argv[2] == "keep-leader":
            time.sleep(12)
        else:
            release = Path(sys.argv[2])
            deadline = time.monotonic() + 8
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
    os._exit(0)
os.setsid()
if os.fork() != 0:
    os._exit(0)
pid = os.getpid()
stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
marker = Path(sys.argv[1])
pending = marker.with_suffix(".pending")
pending.write_text(f"{pid} {stat[19]}")
pending.replace(marker)
time.sleep(12)
"""
LAUNCH_SUPERVISOR = """
import subprocess
import sys
from summon_core import proc_linux

unit, source, ready, grace = sys.argv[1:]
worker = subprocess.Popen(proc_linux.wrap(
    [sys.executable, "-c", source, ready, "keep-leader"], unit, grace_s=float(grace)
))
worker.wait()
"""
RECOVER_SCOPE = """
import sys
from summon_core import proc_linux

unit, grace = sys.argv[1:]
if proc_linux.unit_dead(unit):
    raise SystemExit("expected surviving descendants")
if not proc_linux.stop_scope(unit, grace_s=float(grace)):
    raise SystemExit("stop could not prove scope death")
if not proc_linux.unit_dead(unit):
    raise SystemExit("fresh process lost scope death proof")
"""


def _new_unit() -> str:
    nonce = uuid.uuid4().hex
    return f"summon-{nonce[:8]}-a1-{nonce[8:16]}.scope"


def _ready(marker: Path) -> tuple[int, str]:
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        try:
            pid, birth = marker.read_text().split()
        except FileNotFoundError:
            time.sleep(0.02)
            continue
        return int(pid), birth
    pytest.fail("scope worker did not write its readiness file")


def _worker_alive(pid: int, birth: str) -> bool:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return False
    return fields[0] != "Z" and fields[19] == birth


def _python_env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(Path(proc_linux.__file__).resolve().parents[1])}


def _reap(process: subprocess.Popen) -> None:
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


@live_linux
def test_live_scope_stops_setsid_double_fork(tmp_path: Path) -> None:
    assert proc_linux.probe()
    unit = _new_unit()
    ready = tmp_path / "ready"
    argv = [sys.executable, "-c", DOUBLE_FORK, str(ready)]
    process = subprocess.Popen(proc_linux.wrap(argv, unit, grace_s=GRACE), stdin=subprocess.DEVNULL)
    try:
        pid, birth = _ready(ready)
        assert _worker_alive(pid, birth)
        assert not proc_linux.unit_dead(unit)
        started = time.monotonic()
        assert proc_linux.stop_scope(unit, grace_s=GRACE)
        assert time.monotonic() - started <= GRACE + 2.0
        assert not _worker_alive(pid, birth)
        assert proc_linux.unit_dead(unit)
    finally:
        if ready.exists() and not proc_linux.unit_dead(unit):
            proc_linux.stop_scope(unit, grace_s=GRACE)
        _reap(process)


@live_linux
def test_live_fresh_process_recovers_scope_after_supervisor_sigkill(tmp_path: Path) -> None:
    assert proc_linux.probe()
    unit = _new_unit()
    ready = tmp_path / "ready"
    supervisor = subprocess.Popen(
        [sys.executable, "-c", LAUNCH_SUPERVISOR, unit, DOUBLE_FORK, str(ready), str(GRACE)],
        env=_python_env(),
        stdin=subprocess.DEVNULL,
    )
    try:
        pid, birth = _ready(ready)
        assert _worker_alive(pid, birth)
        assert supervisor.poll() is None
        supervisor.kill()
        assert supervisor.wait(timeout=2) != 0
        assert _worker_alive(pid, birth)
        recovered = subprocess.run(
            [sys.executable, "-c", RECOVER_SCOPE, unit, str(GRACE)],
            env=_python_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert recovered.returncode == 0, recovered.stderr
        assert not _worker_alive(pid, birth)
        assert proc_linux.unit_dead(unit)
    finally:
        if ready.exists() and not proc_linux.unit_dead(unit):
            proc_linux.stop_scope(unit, grace_s=GRACE)
        _reap(supervisor)


@live_linux
def test_live_scope_passes_literal_argv_stdio_and_exit_status() -> None:
    assert proc_linux.probe()
    unit = _new_unit()
    source = (
        "import json,sys; "
        "print(json.dumps([sys.argv[1], sys.stdin.readline().strip()])); "
        "print('test stderr', file=sys.stderr); "
        "sys.exit(17)"
    )
    result = subprocess.run(
        proc_linux.wrap([sys.executable, "-c", source, "$HOME"], unit, grace_s=GRACE),
        input="test stdin\n",
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 17
    assert json.loads(result.stdout) == ["$HOME", "test stdin"]
    assert result.stderr.strip() == "test stderr"


@live_linux
@pytest.mark.parametrize("use_hint", [False, True], ids=["generated-unit", "namespaced-hint"])
def test_live_facade_proves_scope_death(tmp_path: Path, use_hint: bool) -> None:
    assert proc_linux.probe()
    ready = tmp_path / "facade-ready"
    release = tmp_path / "release-leader"
    hint = _new_unit() if use_hint else None
    cp = proc.spawn_contained([sys.executable, "-c", DOUBLE_FORK, str(ready), str(release)], unit_hint=hint)
    try:
        pid, birth = _ready(ready)
        assert _worker_alive(pid, birth)
        assert cp.contained
        assert cp.scope_unit is not None
        if use_hint:
            assert cp.scope_unit == hint
        else:
            assert re.fullmatch(r"summon-[0-9a-f]{12}\.scope", cp.scope_unit)
        assert cp.birth is not None and proc.is_process_alive(cp.pid, cp.birth)
        with Store(tmp_path / "lease.db") as store:
            store.upsert_account("example-account", "claude", "default:claude")
            first_task = store.add_task({"role": "maker"})
            second_task = store.add_task({"role": "maker"})
            store.set_task_state(first_task, "running")
            resource = "example-resource"
            with store.tx() as conn:
                first = conn.execute(
                    """INSERT INTO attempt(task, account, pid, birth, scope_unit, launch_state, started)
                       VALUES (?, 'example-account', ?, ?, ?, 'running', 1)""",
                    (first_task, cp.pid, cp.birth, cp.scope_unit),
                ).lastrowid
                second = conn.execute(
                    "INSERT INTO attempt(task, account, started) VALUES (?, 'example-account', 2)",
                    (second_task,),
                ).lastrowid
                assert first is not None and second is not None
                old_fence = acquire_lease(store, resource, first, conn=conn)
                assert old_fence is not None
                conn.execute("UPDATE lease SET expires = 1 WHERE resource = ?", (resource,))

            release.touch()
            assert cp.proc.wait(timeout=2) == 0
            assert not proc.is_process_alive(cp.pid, cp.birth)
            assert _worker_alive(pid, birth)
            assert not proc.verify_descendants_dead(cp.pid, cp.birth, scope_unit=cp.scope_unit)
            assert acquire_lease(store, resource, second) is None

            assert proc.stop_tree(cp, grace_s=GRACE)
            assert not _worker_alive(pid, birth)
            assert proc.verify_descendants_dead(cp.pid, cp.birth, scope_unit=cp.scope_unit)
            new_fence = acquire_lease(store, resource, second)
            assert new_fence is not None and new_fence > old_fence
    finally:
        if ready.exists() and cp.scope_unit and not proc_linux.unit_dead(cp.scope_unit):
            proc.stop_tree(cp, grace_s=GRACE)
        _reap(cp.proc)
        for stream in (cp.proc.stdin, cp.proc.stdout, cp.proc.stderr):
            if stream is not None:
                stream.close()

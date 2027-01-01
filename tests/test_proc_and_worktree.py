from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from summon_core.proc import close_job, is_process_alive, spawn_contained, stop_tree
from summon_core.store import Store
from summon_core.worktree import commit_all, create_worktree, gc_worktrees, is_clean


def test_contained_spawn_kills_grandchild_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "grand.pid"
    parent_code = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "time.sleep(60)"
    )
    cp = spawn_contained([sys.executable, "-c", parent_code], stdin_pipe=False)
    try:
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "grandchild pid file was not written"
        grand_pid = int(pid_file.read_text().strip())
        assert is_process_alive(grand_pid, None)
        stopped = stop_tree(cp)
        if cp.contained:
            assert stopped
        else:
            assert cp.proc.poll() is not None
        time.sleep(0.3)
        assert not is_process_alive(grand_pid, None), "grandchild survived stop_tree!"
    finally:
        close_job(cp)


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_worktree_create_eol_and_safe_gc(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    base_sha = _init_repo(repo)
    wt, branch, got_base = create_worktree(repo, state, "lane-1")
    assert got_base == base_sha
    assert branch.startswith("summon/lane-1-")
    assert is_clean(wt)

    # Dirty tree must NOT be pruned by gc
    (wt / "dirty.txt").write_text("keep me\n", encoding="utf-8")
    with Store(state / "summon.db") as st:
        res1 = gc_worktrees(repo, st, state)
        assert str(wt.resolve()) in res1["skipped"]
        assert wt.exists()

        # Once committed/clean and unleased, gc removes it cleanly
        commit_all(wt, "clean commit")
        res2 = gc_worktrees(repo, st, state)
        assert str(wt.resolve()) in res2["removed"]
        assert not wt.exists()


def test_darwin_pgid_has_living_ignores_zombies_and_fails_closed(monkeypatch) -> None:
    from summon_core import proc_darwin

    seen_argvs: list[list[str]] = []

    def _fake_ps(argv, *a, **k):
        seen_argvs.append(list(argv))
        return "  4242 Z+\n  9999 S+\n"

    monkeypatch.setattr(proc_darwin.sys, "platform", "darwin")
    monkeypatch.setattr(proc_darwin.subprocess, "check_output", _fake_ps)
    assert proc_darwin.pgid_has_living(4242) is False
    assert proc_darwin.pgid_has_living(9999) is True
    assert seen_argvs[0] == ["ps", "-ax", "-o", "pgid=", "-o", "stat="]

    from summon_core import proc as proc_mod

    monkeypatch.setattr(proc_mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        proc_mod.os,
        "killpg",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("EPERM on zombie pgid")),
        raising=False,
    )
    assert proc_mod._posix_pgid_alive(4242) is False

    def _boom_cdll(*a, **k):
        raise OSError("libproc unavailable")

    import subprocess as sp

    monkeypatch.setattr(proc_darwin.ctypes, "CDLL", _boom_cdll)
    monkeypatch.setattr(
        proc_darwin.subprocess,
        "run",
        lambda argv, *a, **k: (
            seen_argvs.append(list(argv)),
            sp.CompletedProcess(argv, 0, stdout="Z+ Thu Dec 31 22:00:00 2026\n", stderr=""),
        )[1],
    )
    assert proc_darwin.process_birth_token(4242) is None
    assert seen_argvs[-1] == ["ps", "-o", "stat=", "-o", "lstart=", "-p", "4242"]

    monkeypatch.setattr(
        proc_darwin.subprocess,
        "run",
        lambda argv, *a, **k: sp.CompletedProcess(argv, 0, stdout="S+ Thu Dec 31 22:00:00 2026\n", stderr=""),
    )
    assert proc_darwin.process_birth_token(9999) == "darwin-ps:9999:Thu Dec 31 22:00:00 2026"

    def _boom(*a, **k):
        raise OSError("ps unavailable")

    monkeypatch.setattr(proc_darwin.subprocess, "check_output", _boom)
    assert proc_darwin.pgid_has_living(4242) is True


def test_darwin_probe_unavailable_fails_closed(monkeypatch) -> None:
    import subprocess as sp
    from summon_core import proc as proc_mod
    from summon_core import proc_darwin

    monkeypatch.setattr(proc_darwin.sys, "platform", "darwin")
    monkeypatch.setattr(proc_mod.sys, "platform", "darwin")
    monkeypatch.setattr(proc_mod, "_NT", False)
    monkeypatch.setattr(proc_darwin.ctypes, "CDLL", lambda *a, **k: (_ for _ in ()).throw(OSError("no libproc")))
    monkeypatch.setattr(proc_darwin.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no ps")))
    assert proc_darwin.probe_process(5555) == ("unavailable", None)
    assert proc_mod.is_process_alive(5555, "darwin:5555:1.1") is True
    assert proc_mod.verify_descendants_dead(5555, "darwin:5555:1.1") is False

    monkeypatch.setattr(
        proc_darwin.subprocess,
        "run",
        lambda *a, **k: sp.CompletedProcess(a[0], 1, stdout="", stderr=""),
    )
    assert proc_darwin.probe_process(5555) == ("dead", None)
    assert proc_mod.is_process_alive(5555, "darwin:5555:1.1") is False

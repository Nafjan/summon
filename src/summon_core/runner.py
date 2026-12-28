"""Headless turn runner: deadlock-free stdin/pipes, supervisor ownership, LF logs."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_adapters.base import TurnRequest
from summon_core.capacity import add_cooldown
from summon_core.lease import FAR_FUTURE_MS, acquire_lease, release_leases
from summon_core.liveness import LivenessTracker
from summon_core.proc import close_job, is_process_alive, process_birth_token, spawn_contained, stop_tree
from summon_core.store import Store, canonical_json, now_ms


def reconcile_running_attempts(store: Store) -> list[int]:
    """Mark attempts 'unknown' ONLY when their owning supervisor process is dead."""
    ts = now_ms()
    marked: list[int] = []
    with store.tx() as conn:
        rows = conn.execute(
            """SELECT a.id, a.task, a.pid, a.birth, a.supervisor, t.spec_json
               FROM attempt a JOIN task t ON t.id = a.task
               WHERE a.ended IS NULL"""
        ).fetchall()
        for r in rows:
            # If supervisor is still alive, DO NOT kill a legitimate starting attempt!
            if r["supervisor"]:
                try:
                    spid = int(str(r["supervisor"]).split(":")[1])
                    if is_process_alive(spid, r["supervisor"]):
                        continue
                except Exception:
                    pass
            if is_process_alive(r["pid"], r["birth"]):
                continue
            spec = json.loads(r["spec_json"])
            if spec.get("side_effects"):
                conn.execute(
                    "UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?",
                    (FAR_FUTURE_MS, r["id"]),
                )
            conn.execute("UPDATE attempt SET ended = ?, error = 'supervisor_crashed' WHERE id = ?", (ts, r["id"]))
            conn.execute(
                "UPDATE task SET state = 'unknown', reason = 'attempt ended without receipt (reconcile before retry)' WHERE id = ?",
                (r["task"],),
            )
            store.append_event("attempt.reconciled_unknown", {"attempt_id": int(r["id"])}, task_id=int(r["task"]), conn=conn)
            marked.append(int(r["task"]))
    return marked


def _drain_pipe(pipe, chunks: list[bytes], tracker: LivenessTracker) -> None:
    try:
        while True:
            chunk = pipe.read1(8192) if hasattr(pipe, "read1") else pipe.read(8192)
            if not chunk:
                break
            tracker.mark_output()
            chunks.append(chunk)
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _write_stdin(pipe, data: bytes) -> None:
    try:
        pipe.write(data)
        pipe.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def run_attempt(
    store: Store,
    task_id: int,
    account: dict[str, Any],
    prompt: str,
    cwd: Path,
    logs_dir: Path,
    *,
    permission: str = "read-only",
    model: str | None = None,
    effort: str | None = None,
    wall_timeout_s: float = 600.0,
    silence_timeout_s: float = 180.0,
    memory_limit_mb: int | None = None,
    base_sha: str | None = None,
    attempt_id: int | None = None,
) -> dict[str, Any]:
    """Execute one contained headless adapter turn and persist full provenance."""
    adapter = get_adapter(account["cli"])
    if permission == "read-only" and not adapter.supports_read_only:
        if attempt_id is not None:
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET ended = ?, error = 'permission_unsupported' WHERE id = ?", (now_ms(), attempt_id))
            release_leases(store, attempt_id)
        return {
            "ok": False, "attempt_id": attempt_id, "error_kind": "permission_unsupported",
            "summary": f"{adapter.name} has no enforced read-only sandbox (use --write in isolated worktree)",
            "served_model": None, "served_vendor": None, "proof": "absent",
        }

    acct_home = account["profile"] if (account["profile"] and not str(account["profile"]).startswith("default")) else None
    req = TurnRequest(
        prompt=prompt, cwd=str(cwd), permission=permission, model=model, effort=effort,
        account_alias=account["alias"], account_home=acct_home, policy=account.get("policy") or {},
    )
    try:
        cmd = adapter.build_command(req)
    except Exception as exc:
        err = f"build_failed: {str(exc)[:180]}"
        if attempt_id is not None:
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET ended = ?, error = ? WHERE id = ?", (now_ms(), err, int(attempt_id)))
                store.append_event("attempt.end", {"attempt_id": int(attempt_id), "error": err}, task_id=int(task_id), conn=conn)
            release_leases(store, int(attempt_id))
        return {
            "ok": False, "attempt_id": attempt_id, "error_kind": "build_failed",
            "summary": err, "served_model": None, "served_vendor": None, "proof": "absent",
        }
    env = dict(os.environ)
    env.update(cmd.env)

    logs_dir.mkdir(parents=True, exist_ok=True)
    supervisor = process_birth_token(os.getpid())
    if attempt_id is None:
        with store.tx() as conn:
            cur = conn.execute(
                "INSERT INTO attempt(task, account, asked, base, supervisor, started) VALUES (?, ?, ?, ?, ?, ?)",
                (int(task_id), account["alias"], model, base_sha, supervisor, now_ms()),
            )
            attempt_id = int(cur.lastrowid)
            fence = acquire_lease(store, f"worktree:{cwd.resolve()}", attempt_id, conn=conn)
            if fence is None:
                conn.execute("UPDATE attempt SET ended = ?, error = 'worktree_busy' WHERE id = ?", (now_ms(), attempt_id))
                return {
                    "ok": False, "attempt_id": attempt_id, "error_kind": "worktree_busy",
                    "summary": f"worktree locked by another active attempt: {cwd}",
                    "served_model": None, "served_vendor": None, "proof": "absent",
                }
            conn.execute("UPDATE task SET state = 'running' WHERE id = ?", (int(task_id),))
            store.append_event(
                "attempt.start",
                {"attempt_id": attempt_id, "account": account["alias"], "cli": adapter.name, "asked": model},
                task_id=int(task_id), conn=conn,
            )
    else:
        with store.tx() as conn:
            fence = acquire_lease(store, f"worktree:{cwd.resolve()}", int(attempt_id), conn=conn)
            if fence is None:
                conn.execute("UPDATE attempt SET ended = ?, error = 'worktree_busy' WHERE id = ?", (now_ms(), int(attempt_id)))
                return {
                    "ok": False, "attempt_id": attempt_id, "error_kind": "worktree_busy",
                    "summary": f"worktree locked by another active attempt: {cwd}",
                    "served_model": None, "served_vendor": None, "proof": "absent",
                }
            conn.execute("UPDATE attempt SET base = ? WHERE id = ?", (base_sha, int(attempt_id)))

    cp = None
    timed_out_reason: str | None = None
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    spawn_error: str | None = None

    try:
        cp = spawn_contained(
            cmd.argv, cwd=str(cwd), env=env,
            stdin_pipe=cmd.stdin_text is not None,
            memory_limit_mb=memory_limit_mb,
        )
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET pid = ?, birth = ? WHERE id = ?", (cp.pid, cp.birth, attempt_id))

        # Start drainers & liveness clock FIRST, then write stdin concurrently (zero deadlock!)
        tracker = LivenessTracker(
            startup_timeout_s=min(90.0, wall_timeout_s),
            silence_timeout_s=silence_timeout_s,
            wall_timeout_s=wall_timeout_s,
        )
        t_out = threading.Thread(target=_drain_pipe, args=(cp.proc.stdout, out_chunks, tracker), daemon=True)
        t_err = threading.Thread(target=_drain_pipe, args=(cp.proc.stderr, err_chunks, tracker), daemon=True)
        t_out.start()
        t_err.start()
        t_in = None
        if cmd.stdin_text is not None and cp.proc.stdin is not None:
            t_in = threading.Thread(target=_write_stdin, args=(cp.proc.stdin, cmd.stdin_text.encode("utf-8")), daemon=True)
            t_in.start()

        while cp.proc.poll() is None:
            reason = tracker.check()
            if reason is not None:
                timed_out_reason = reason
                stop_tree(cp)
                break
            time.sleep(0.05)
        if t_in is not None:
            t_in.join(timeout=1.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        exit_code = int(cp.proc.returncode or 0)
        # Ensure no leftover background child survives normal exit
        stop_tree(cp, grace_s=0.5)
    except Exception as exc:
        spawn_error = f"spawn_failed: {str(exc)[:180]}"
        exit_code = -1
    finally:
        if cp is not None:
            close_job(cp)
        release_leases(store, attempt_id)

    stdout_txt = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_txt = b"".join(err_chunks).decode("utf-8", errors="replace")
    log_bytes = f"--- STDOUT ---\n{stdout_txt}\n--- STDERR ---\n{stderr_txt}\n".replace("\r\n", "\n").encode("utf-8")
    log_path = logs_dir / f"attempt-{attempt_id}.log"
    log_path.write_bytes(log_bytes)

    if spawn_error is not None or timed_out_reason is not None:
        err = spawn_error or timed_out_reason
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET ended = ?, error = ? WHERE id = ?", (now_ms(), err, attempt_id))
            store.append_event("attempt.end", {"attempt_id": attempt_id, "error": err}, task_id=int(task_id), conn=conn)
        return {
            "ok": False, "attempt_id": attempt_id, "error_kind": "spawn_failed" if spawn_error else timed_out_reason,
            "summary": f"attempt {attempt_id} failed: {err}", "log_path": str(log_path),
            "served_model": None, "served_vendor": None, "proof": "absent",
        }

    parsed = adapter.parse_output(stdout_txt, stderr_txt, exit_code)
    # Persist learned auth/rate-limit health immediately
    if parsed.error_kind == "auth_expired":
        with store.tx() as conn:
            conn.execute("UPDATE account SET auth = 'expired' WHERE alias = ?", (account["alias"],))
    elif parsed.error_kind == "rate_limited":
        add_cooldown(store, account["alias"], "rate_limited (auto cooldown)", duration_s=60.0)

    with store.tx() as conn:
        conn.execute(
            "UPDATE attempt SET served = ?, vendor = ?, proof = ?, ended = ?, error = ?, result_json = ? WHERE id = ?",
            (
                parsed.served_model, parsed.served_vendor, parsed.proof, now_ms(), parsed.error_kind,
                canonical_json({"summary": parsed.summary[:1000], "exit_code": exit_code, "usage": parsed.usage}),
                attempt_id,
            ),
        )
        store.append_event(
            "attempt.end",
            {"attempt_id": attempt_id, "ok": parsed.ok, "served": parsed.served_model,
             "vendor": parsed.served_vendor, "proof": parsed.proof, "error": parsed.error_kind},
            task_id=int(task_id), conn=conn,
        )
    return {
        "ok": parsed.ok, "attempt_id": attempt_id, "exit_code": exit_code,
        "error_kind": parsed.error_kind, "summary": parsed.summary, "full_text": parsed.text,
        "served_model": parsed.served_model, "served_vendor": parsed.served_vendor,
        "proof": parsed.proof, "usage": parsed.usage, "log_path": str(log_path),
    }

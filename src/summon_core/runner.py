"""Headless turn runner with concurrent pipe draining, silence clocks, and reconciliation."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_adapters.base import TurnRequest
from summon_core.lease import acquire_lease, release_leases
from summon_core.liveness import LivenessTracker
from summon_core.proc import close_job, is_process_alive, spawn_contained, stop_tree
from summon_core.store import Store, canonical_json, now_ms


def reconcile_running_attempts(store: Store) -> list[int]:
    """On startup, mark crashed/dead 'running' attempts as 'unknown' (never auto-retry!)."""
    ts = now_ms()
    marked: list[int] = []
    with store.tx() as conn:
        rows = conn.execute(
            "SELECT id, task, pid, birth FROM attempt WHERE ended IS NULL"
        ).fetchall()
        for r in rows:
            if is_process_alive(r["pid"], r["birth"]):
                continue
            conn.execute(
                "UPDATE attempt SET ended = ?, error = 'supervisor_crashed' WHERE id = ?",
                (ts, r["id"]),
            )
            conn.execute(
                "UPDATE task SET state = 'unknown', reason = 'attempt ended without receipt (reconcile before retry)' WHERE id = ?",
                (r["task"],),
            )
            store.append_event("attempt.reconciled_unknown", {"attempt_id": int(r["id"])}, task_id=int(r["task"]), conn=conn)
            marked.append(int(r["task"]))
    return marked


def _drain_pipe(pipe, chunks: list[str], tracker: LivenessTracker) -> None:
    try:
        for raw in iter(pipe.readline, b""):
            if not raw:
                break
            tracker.mark_output()
            chunks.append(raw.decode("utf-8", errors="replace"))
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
) -> dict[str, Any]:
    """Execute one contained headless adapter turn and persist full provenance."""
    adapter = get_adapter(account["cli"])
    if permission == "read-only" and not adapter.supports_read_only:
        return {
            "ok": False,
            "error_kind": "permission_unsupported",
            "summary": f"{adapter.name} has no enforced read-only sandbox (use --write in isolated worktree)",
            "served_model": None,
            "served_vendor": None,
            "proof": "absent",
        }

    req = TurnRequest(
        prompt=prompt,
        cwd=str(cwd),
        permission=permission,
        model=model,
        effort=effort,
        account_alias=account["alias"],
        account_home=account["profile"] if account["profile"] != "default" else None,
        policy=account.get("policy") or {},
    )
    cmd = adapter.build_command(req)
    env = dict(os.environ)
    env.update(cmd.env)

    logs_dir.mkdir(parents=True, exist_ok=True)
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO attempt(task, account, asked, base, started)
               VALUES (?, ?, ?, ?, ?)""",
            (int(task_id), account["alias"], model, base_sha, now_ms()),
        )
        attempt_id = int(cur.lastrowid)
        acquire_lease(store, f"worktree:{cwd.resolve()}", attempt_id, conn=conn)
        conn.execute("UPDATE task SET state = 'running' WHERE id = ?", (int(task_id),))
        store.append_event(
            "attempt.start",
            {"attempt_id": attempt_id, "account": account["alias"], "cli": adapter.name, "asked": model},
            task_id=int(task_id),
            conn=conn,
        )

    temp_files: list[Path] = []
    cp = None
    timed_out_reason: str | None = None
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    try:
        cp = spawn_contained(
            cmd.argv,
            cwd=str(cwd),
            env=env,
            stdin_pipe=cmd.stdin_text is not None,
            memory_limit_mb=memory_limit_mb,
        )
        with store.tx() as conn:
            conn.execute(
                "UPDATE attempt SET pid = ?, birth = ? WHERE id = ?",
                (cp.pid, cp.birth, attempt_id),
            )
        if cmd.stdin_text is not None and cp.proc.stdin is not None:
            try:
                cp.proc.stdin.write(cmd.stdin_text.encode("utf-8"))
                cp.proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                cp.proc.stdin.close()

        tracker = LivenessTracker(
            startup_timeout_s=min(90.0, wall_timeout_s),
            silence_timeout_s=silence_timeout_s,
            wall_timeout_s=wall_timeout_s,
        )
        t_out = threading.Thread(target=_drain_pipe, args=(cp.proc.stdout, stdout_chunks, tracker), daemon=True)
        t_err = threading.Thread(target=_drain_pipe, args=(cp.proc.stderr, stderr_chunks, tracker), daemon=True)
        t_out.start()
        t_err.start()

        while cp.proc.poll() is None:
            reason = tracker.check()
            if reason is not None:
                timed_out_reason = reason
                stop_tree(cp)
                break
            time.sleep(0.05)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        exit_code = int(cp.proc.returncode or 0)
    finally:
        if cp is not None:
            close_job(cp)
        for tf in temp_files:
            try:
                tf.unlink(missing_ok=True)
            except OSError:
                pass
        release_leases(store, attempt_id)

    stdout_txt = "".join(stdout_chunks)
    stderr_txt = "".join(stderr_chunks)
    log_path = logs_dir / f"attempt-{attempt_id}.log"
    log_path.write_text(f"--- STDOUT ---\n{stdout_txt}\n--- STDERR ---\n{stderr_txt}\n", encoding="utf-8")

    if timed_out_reason is not None:
        with store.tx() as conn:
            conn.execute(
                "UPDATE attempt SET ended = ?, error = ? WHERE id = ?",
                (now_ms(), timed_out_reason, attempt_id),
            )
            store.append_event("attempt.end", {"attempt_id": attempt_id, "error": timed_out_reason}, task_id=int(task_id), conn=conn)
        return {
            "ok": False,
            "attempt_id": attempt_id,
            "error_kind": timed_out_reason,
            "summary": f"attempt {attempt_id} killed: {timed_out_reason}",
            "log_path": str(log_path),
            "served_model": None,
            "served_vendor": None,
            "proof": "absent",
        }

    parsed = adapter.parse_output(stdout_txt, stderr_txt, exit_code)
    with store.tx() as conn:
        conn.execute(
            """UPDATE attempt SET served = ?, vendor = ?, proof = ?, ended = ?,
                 error = ?, result_json = ? WHERE id = ?""",
            (
                parsed.served_model,
                parsed.served_vendor,
                parsed.proof,
                now_ms(),
                parsed.error_kind,
                canonical_json({"summary": parsed.summary[:1000], "exit_code": exit_code, "usage": parsed.usage}),
                attempt_id,
            ),
        )
        store.append_event(
            "attempt.end",
            {
                "attempt_id": attempt_id,
                "ok": parsed.ok,
                "served": parsed.served_model,
                "vendor": parsed.served_vendor,
                "proof": parsed.proof,
                "error": parsed.error_kind,
            },
            task_id=int(task_id),
            conn=conn,
        )
    return {
        "ok": parsed.ok,
        "attempt_id": attempt_id,
        "exit_code": exit_code,
        "error_kind": parsed.error_kind,
        "summary": parsed.summary,
        "full_text": parsed.text,
        "served_model": parsed.served_model,
        "served_vendor": parsed.served_vendor,
        "proof": parsed.proof,
        "usage": parsed.usage,
        "log_path": str(log_path),
    }

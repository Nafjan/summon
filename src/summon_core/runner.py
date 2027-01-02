"""Headless turn runner: non-blocking writer queue, live logs, session locks, nested cleanup."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_adapters.base import (
    TurnRequest, adapter_interrupt_input, adapter_parse_event,
    adapter_steer_input, adapter_steer_mode, validate_resume_ref,
)
from summon_core.capacity import (
    add_cooldown, check_and_trip_infra_breaker, normalize_error_sig,
    persist_observed_account_state, probe_cli_version_cached,
)
from summon_core.digest import extract_failure_excerpt
from summon_core.lease import FAR_FUTURE_MS, acquire_lease, release_leases
from summon_core.live_codex import run_codex_app_server_turn
from summon_core.liveness import LivenessTracker
from summon_core.proc import (
    ContainmentUnavailableError, birth_token_pid, close_job, containment_available,
    is_process_alive, kill_pid_tree, make_scope_unit_hint, process_birth_token, spawn_contained,
    stop_scope_unit, stop_tree, verify_descendants_dead,
)
from summon_core.store import (
    Store, canonical_json, ensure_private_dir, now_ms, open_private_binary,
)


def _reconcile_attempt_tree_dead(r: Any) -> bool:
    if not r["pid"] and not r["scope_unit"]:
        return r["launch_state"] != "spawning"
    if not r["pid"]:
        return False
    if not r["birth"]:
        return False
    if is_process_alive(r["pid"], r["birth"]):
        return bool(
            kill_pid_tree(r["pid"], r["birth"], scope_unit=r["scope_unit"])
            if r["scope_unit"] else kill_pid_tree(r["pid"], r["birth"])
        )
    if r["scope_unit"] and sys.platform == "linux":
        return bool(stop_scope_unit(r["scope_unit"]))
    return bool(verify_descendants_dead(r["pid"], r["birth"], scope_unit=r["scope_unit"]))


def reconcile_running_attempts(store: Store) -> list[int]:
    """Terminate orphaned children of dead supervisors, recover session refs, release ordinary leases."""
    ts = now_ms()
    marked: list[int] = []
    rows = store.query(
        """SELECT a.id, a.task, a.account, a.asked, a.effort_asked, a.resume_ref,
                  a.pid, a.birth, a.supervisor, a.scope_unit, a.launch_state, t.spec_json, t.session_json
           FROM attempt a JOIN task t ON t.id = a.task WHERE a.ended IS NULL"""
    )
    dead_rows = []
    for r in rows:
        if r["supervisor"]:
            spid = birth_token_pid(r["supervisor"])
            if spid and is_process_alive(spid, r["supervisor"]):
                continue
        dead_rows.append((r, _reconcile_attempt_tree_dead(r)))

    fin_rows = store.query(
        """SELECT t.id AS task, a.id, a.account, a.pid, a.birth, a.supervisor, a.scope_unit, a.launch_state, t.spec_json
           FROM task t
           JOIN attempt a ON a.id = (SELECT max(id) FROM attempt WHERE task = t.id)
           WHERE t.state = 'running' AND a.ended IS NOT NULL"""
    )
    dead_fin = []
    for r in fin_rows:
        spid = birth_token_pid(r["supervisor"])
        sup_alive = bool(spid and is_process_alive(spid, r["supervisor"]))
        if not sup_alive:
            dead_fin.append((r, _reconcile_attempt_tree_dead(r)))

    if not dead_rows and not dead_fin:
        return []
    with store.tx() as conn:
        for r, tree_dead in dead_rows:
            spec = json.loads(r["spec_json"])
            if spec.get("side_effects") or not tree_dead:
                conn.execute("UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?", (FAR_FUTURE_MS, r["id"]))
            else:
                conn.execute("DELETE FROM lease WHERE holder = ? AND indeterminate = 0", (r["id"],))
            conn.execute(
                "UPDATE attempt SET ended = ?, phase = 'uncertain', error = 'supervisor_crashed', "
                "launch_state = CASE WHEN launch_state = 'spawning' THEN 'aborted' ELSE launch_state END "
                "WHERE id = ?",
                (ts, r["id"]),
            )
            store.expire_attempt_controls(int(r["id"]), forward_steers_to_mail=True, conn=conn)
            # Recover session_id from live attempt when missing OR superseded by a fresh run
            if r["resume_ref"]:
                prev_sj: dict[str, Any] = {}
                if r["session_json"]:
                    try:
                        prev_sj = json.loads(r["session_json"])
                    except ValueError:
                        prev_sj = {}
                if prev_sj.get("session_id") != r["resume_ref"]:
                    srec = {**prev_sj, "account": r["account"], "session_id": r["resume_ref"],
                            "model": r["asked"] or prev_sj.get("model"),
                            "effort": r["effort_asked"] or prev_sj.get("effort"),
                            "cli": spec.get("cli") or prev_sj.get("cli")}
                    conn.execute("UPDATE task SET session_json = ? WHERE id = ?", (canonical_json(srec), r["task"]))
            conn.execute(
                "UPDATE task SET state = 'unknown', reason = 'attempt ended without receipt (reconcile before retry)' WHERE id = ?",
                (r["task"],),
            )
            store.append_event("attempt.reconciled_unknown", {"attempt_id": int(r["id"])}, task_id=int(r["task"]), conn=conn)
            marked.append(int(r["task"]))
        for r, tree_dead in dead_fin:
            spec = json.loads(r["spec_json"])
            if spec.get("side_effects") or not tree_dead:
                conn.execute("UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?", (FAR_FUTURE_MS, r["id"]))
                if not tree_dead:
                    store.append_event("lease.indeterminate", {"attempt": int(r["id"]), "phase": "finalizing"},
                                       task_id=int(r["task"]), conn=conn)
            else:
                conn.execute("DELETE FROM lease WHERE holder = ? AND indeterminate = 0", (r["id"],))
            conn.execute(
                "UPDATE task SET state = 'unknown', reason = 'supervisor crashed during commit/gate finalization' WHERE id = ? AND state = 'running'",
                (r["task"],),
            )
            store.append_event("attempt.reconciled_unknown", {"attempt_id": int(r["id"]), "phase": "finalizing"},
                               task_id=int(r["task"]), conn=conn)
            marked.append(int(r["task"]))
    return marked


def _effective_steer_mode(adapter: Any, cmd: Any, *, resumable: bool, resume_ref: str | None) -> str:
    if cmd.transport == "codex_app_server":
        return "live"
    am = adapter_steer_mode(adapter)
    if cmd.keep_stdin_open and am in ("live", "next_turn"):
        return am
    if resumable or resume_ref:
        return "stop_resume"
    return "none"


MAX_RETAINED_BYTES = 16 * 1024 * 1024
MAX_HEAD_BYTES = 1 * 1024 * 1024
MAX_TAIL_BYTES = 15 * 1024 * 1024
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_LINE_QUEUE = 4096


class _BoundedStreamCapture:
    """Keep a bounded head + newline-aligned rolling tail so terminal JSON results survive >16 MiB turns."""

    def __init__(self, head_cap: int = MAX_HEAD_BYTES, tail_cap: int = MAX_TAIL_BYTES) -> None:
        self._head_cap = head_cap
        self._tail_cap = tail_cap
        self._head: list[bytes] = []
        self._head_len = 0
        self._tail: deque[bytes] = deque()
        self._tail_len = 0
        self._truncated = False

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._head_len < self._head_cap:
            take = min(len(chunk), self._head_cap - self._head_len)
            self._head.append(chunk[:take])
            self._head_len += take
            chunk = chunk[take:]
        if not chunk:
            return
        if len(chunk) >= self._tail_cap:
            self._tail.clear()
            self._tail.append(chunk[-self._tail_cap:])
            self._tail_len = self._tail_cap
            self._truncated = True
            return
        self._tail.append(chunk)
        self._tail_len += len(chunk)
        while self._tail_len > self._tail_cap and self._tail:
            self._truncated = True
            excess = self._tail_len - self._tail_cap
            first = self._tail[0]
            if len(first) <= excess:
                self._tail.popleft()
                self._tail_len -= len(first)
            else:
                self._tail[0] = first[excess:]
                self._tail_len -= excess

    def getvalue(self) -> bytes:
        head_b = b"".join(self._head)
        if not self._tail:
            return head_b
        tail_b = b"".join(self._tail)
        if self._truncated:
            nl = tail_b.find(b"\n")
            if nl != -1 and nl + 1 < len(tail_b):
                tail_b = tail_b[nl + 1:]
            return head_b + (b"\n" if head_b and not head_b.endswith(b"\n") else b"") + tail_b
        return head_b + tail_b


def _put_bounded(q: queue.Queue[str], item: str) -> None:
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(item)
        except queue.Full:
            pass


def _drain_stream(
    pipe, chunks: list[bytes] | _BoundedStreamCapture, tracker: LivenessTracker,
    log_fh, log_lock: threading.Lock, line_q: queue.Queue[str] | None = None,
    eof_event: threading.Event | None = None,
) -> None:
    buf = b""
    skip_long_line = False
    retained = 0
    try:
        while True:
            chunk = pipe.read1(8192) if hasattr(pipe, "read1") else pipe.read(8192)
            if not chunk:
                if eof_event is not None:
                    eof_event.set()
                break
            tracker.mark_output()
            if isinstance(chunks, _BoundedStreamCapture):
                chunks.append(chunk)
            elif retained < MAX_RETAINED_BYTES:
                keep = chunk[: MAX_RETAINED_BYTES - retained]
                chunks.append(keep)
                retained += len(keep)
            with log_lock:
                log_fh.write(chunk.replace(b"\r\n", b"\n"))
                log_fh.flush()
            if line_q is not None:
                data = chunk
                while data:
                    if skip_long_line:
                        nl = data.find(b"\n")
                        if nl == -1:
                            data = b""
                            break
                        data = data[nl + 1:]
                        skip_long_line = False
                        continue
                    nl = data.find(b"\n")
                    if nl == -1:
                        if len(buf) + len(data) > MAX_LINE_BYTES:
                            buf = b""
                            skip_long_line = True
                            data = b""
                        else:
                            buf += data
                            data = b""
                    else:
                        raw_ln = buf + data[:nl]
                        buf = b""
                        data = data[nl + 1:]
                        _put_bounded(line_q, raw_ln.decode("utf-8", errors="replace").rstrip("\r"))
        if line_q is not None and not skip_long_line and buf.strip():
            _put_bounded(line_q, buf.decode("utf-8", errors="replace").rstrip("\r"))
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _stdin_writer_loop(pipe, write_q: queue.Queue[tuple[bytes, Any] | None]) -> None:
    """Single ordered non-blocking writer thread (acks controls ONLY after write+flush)."""
    failed = False
    try:
        while True:
            item = write_q.get()
            if item is None:
                break
            data, on_done = item
            if failed:
                if on_done is not None:
                    on_done(False, "stdin pipe closed")
                continue
            try:
                pipe.write(data)
                pipe.flush()
                if on_done is not None:
                    on_done(True, None)
            except (BrokenPipeError, OSError) as exc:
                failed = True
                if on_done is not None:
                    on_done(False, f"stdin write failed: {exc}")
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _finalize_attempt(
    store: Store, task_id: int, attempt_id: int, account_alias: str,
    *, ok: bool, served_model: str | None, served_vendor: str | None, proof: str,
    error_kind: str | None, summary: str, exit_code: int, usage: dict[str, Any],
    session_id: str | None = None, effort_served: str | None = None,
    rate_limits: list[Any] | None = None, cred_exp_ms: int | None = None,
    phase: str | None = None, cli_name: str | None = None,
    spawned: bool = True,
    cleanup_verified: bool | None = True,
    contained: bool = True,
    uncontained_fallback: bool = False,
) -> None:
    if error_kind == "auth_expired":
        with store.tx() as conn:
            conn.execute("UPDATE account SET auth = 'expired' WHERE alias = ?", (account_alias,))
    elif error_kind == "rate_limited":
        add_cooldown(store, account_alias, "rate_limited (auto cooldown)", duration_s=60.0)
    if rate_limits or cred_exp_ms is not None:
        rl_dicts = [w.to_dict() if hasattr(w, "to_dict") else w for w in (rate_limits or [])]
        persist_observed_account_state(store, account_alias, rate_limits=rl_dicts, auth_expires_ms=cred_exp_ms)
        # Apply cooldown immediately if provider reported a hard rejection event
        for wd in rl_dicts:
            src = str(wd.get("source") or "").lower()
            if "rejected" in src or wd.get("remaining_pct") == 0.0:
                rst = wd.get("reset_at_ms")
                dur = max(10.0, min(3600.0, ((int(rst) - now_ms()) / 1000.0) if rst else 60.0))
                add_cooldown(store, account_alias, f"rate_limit rejected ({wd.get('kind')})", duration_s=dur)
                break
    cleanup_fatal = bool(spawned and (cleanup_verified is False) and (not uncontained_fallback))
    ev_cv = (bool(cleanup_verified) if cleanup_verified is not None else False) if spawned else None
    ev_ct = bool(contained) if spawned else False
    ev_fb = bool(uncontained_fallback) if spawned else False
    if cleanup_fatal:
        final_phase = "cleanup_unverified"
    else:
        final_phase = phase or ("checked" if ok else ("cancelled" if error_kind == "cancelled_by_operator" else (
            "interrupted" if error_kind == "interrupted_by_operator" else "failed"
        )))
    err_sig = normalize_error_sig(summary) if (not ok and error_kind) else None
    cli_ver = probe_cli_version_cached(cli_name) if cli_name else None
    with store.tx() as conn:
        conn.execute(
            """UPDATE attempt SET served = ?, vendor = ?, proof = ?, ended = ?, error = ?,
               result_json = ?, resume_ref = COALESCE(?, resume_ref),
               effort_served = COALESCE(?, effort_served), phase = ?, tool = NULL,
               error_sig = COALESCE(?, error_sig), cli_version = COALESCE(?, cli_version),
               launch_state = CASE WHEN launch_state = 'spawning' THEN 'failed' ELSE launch_state END
               WHERE id = ?""",
            (
                served_model, served_vendor, proof, now_ms(), error_kind,
                canonical_json({"summary": summary[:1000], "exit_code": exit_code, "usage": usage}),
                session_id, effort_served, final_phase, err_sig, cli_ver, attempt_id,
            ),
        )
        store.expire_attempt_controls(attempt_id, forward_steers_to_mail=True, conn=conn)
        store.append_event(
            "attempt.end",
            {"attempt_id": attempt_id, "ok": ok, "served": served_model, "vendor": served_vendor,
             "proof": proof, "error": error_kind, "error_sig": err_sig, "session_id": session_id,
             "phase": final_phase, "spawned": bool(spawned), "cleanup_verified": ev_cv,
             "contained": ev_ct, "uncontained_fallback": ev_fb},
            task_id=int(task_id), conn=conn,
        )
    if not ok and error_kind and cli_name:
        check_and_trip_infra_breaker(store, account_alias, cli_name, error_kind, err_sig, int(attempt_id))


def _fail_early(store: Store, task_id: int, attempt_id: int | None, error_kind: str, summary: str) -> dict[str, Any]:
    if attempt_id is not None:
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET ended = ?, error = ?, phase = 'failed' WHERE id = ?", (now_ms(), error_kind, int(attempt_id)))
            store.expire_attempt_controls(int(attempt_id), forward_steers_to_mail=True, conn=conn)
            store.append_event(
                "attempt.end",
                {"attempt_id": int(attempt_id), "ok": False, "error": error_kind, "phase": "failed",
                 "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False},
                task_id=int(task_id), conn=conn,
            )
        release_leases(store, int(attempt_id))
    return {"ok": False, "attempt_id": attempt_id, "error_kind": error_kind, "summary": summary,
            "served_model": None, "served_vendor": None, "proof": "absent",
            "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False}


def _safe_upsert_dialogue(store: Store, task_id: int, attempt_id: int, text: str) -> None:
    try:
        store.upsert_attempt_dialogue(task_id, attempt_id, text)
    except Exception:
        pass


def _pin_attempt_leases_indeterminate(store: Store, task_id: int, attempt_id: int, reason: str) -> None:
    with store.tx() as conn:
        cur = conn.execute(
            "UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?",
            (FAR_FUTURE_MS, int(attempt_id)),
        )
        if cur.rowcount > 0:
            store.append_event(
                "lease.indeterminate",
                {"attempt": int(attempt_id), "reason": reason},
                task_id=int(task_id), conn=conn,
            )


def _release_non_worktree_leases(store: Store, attempt_id: int, *, release_worktree: bool, wt_resource: str | None) -> None:
    if release_worktree or not wt_resource:
        release_leases(store, attempt_id)
        return
    with store.tx() as conn:
        conn.execute("DELETE FROM lease WHERE holder = ? AND indeterminate = 0 AND resource <> ?", (int(attempt_id), wt_resource))
        # Pin worktree lease until execute_task finishes commit+gate and explicitly releases it
        conn.execute("UPDATE lease SET expires = ? WHERE holder = ? AND resource = ?", (FAR_FUTURE_MS, int(attempt_id), wt_resource))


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
    wall_timeout_s: float = 1800.0,
    silence_timeout_s: float = 900.0,
    memory_limit_mb: int | None = None,
    base_sha: str | None = None,
    attempt_id: int | None = None,
    resume_ref: str | None = None,
    resumable: bool = False,
    live_steer: bool = False,
    exact_model: bool = False,
    verify_model_on_first_event: bool = False,
    release_worktree_lease: bool = True,
    require_containment: bool = False,
) -> dict[str, Any]:
    """Execute one contained headless adapter turn with live steering & guaranteed cleanup."""
    adapter = get_adapter(account["cli"])
    if permission == "read-only" and not adapter.supports_read_only:
        return _fail_early(store, task_id, attempt_id, "permission_unsupported",
                           f"{adapter.name} has no enforced read-only sandbox (use --write in isolated worktree)")
    try:
        canon_sid = validate_resume_ref(resume_ref)
    except ValueError as exc:
        return _fail_early(store, task_id, attempt_id, "invalid_resume_ref", str(exc))

    acct_home = account["profile"] if (account["profile"] and not str(account["profile"]).startswith("default")) else None
    req = TurnRequest(
        prompt=prompt, cwd=str(cwd), permission=permission, model=model, effort=effort,
        account_alias=account["alias"], account_home=acct_home, policy=account.get("policy") or {},
        resume_ref=canon_sid, resumable=resumable, live_steer=live_steer,
    )
    try:
        cmd = adapter.build_command(req)
    except Exception as exc:
        return _fail_early(store, task_id, attempt_id, "build_failed", f"build_failed: {str(exc)[:180]}")

    steer_mode = _effective_steer_mode(adapter, cmd, resumable=resumable, resume_ref=canon_sid)
    needs_containment = bool(require_containment or permission != "read-only" or canon_sid or resumable or live_steer)
    if sys.platform == "linux" and needs_containment and not containment_available():
        return _fail_early(
            store, task_id, attempt_id, "containment_unavailable",
            "Linux user systemd manager unavailable (systemd-run --user --scope required for write, resumable, live-steer, or session tasks)",
        )
    wt_resource = f"worktree:{cwd.resolve()}" if permission != "read-only" else None
    ensure_private_dir(logs_dir)
    supervisor = process_birth_token(os.getpid())

    with store.tx() as conn:
        if attempt_id is None:
            cur = conn.execute(
                """INSERT INTO attempt(task, account, asked, base, supervisor, started, steer_mode, effort_asked, phase)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'starting')""",
                (int(task_id), account["alias"], model, base_sha, supervisor, now_ms(), steer_mode, effort),
            )
            attempt_id = int(cur.lastrowid)
            conn.execute("UPDATE task SET state = 'running' WHERE id = ?", (int(task_id),))
            store.append_event("attempt.start", {"attempt_id": attempt_id, "account": account["alias"],
                                                 "cli": adapter.name, "asked": model, "steer_mode": steer_mode},
                               task_id=int(task_id), conn=conn)
        else:
            conn.execute("UPDATE attempt SET base = ?, steer_mode = ?, effort_asked = ?, phase = 'starting' WHERE id = ?",
                         (base_sha, steer_mode, effort, int(attempt_id)))
        if wt_resource and acquire_lease(store, wt_resource, int(attempt_id), conn=conn) is None:
            conn.execute("UPDATE attempt SET ended = ?, error = 'worktree_busy', phase = 'failed' WHERE id = ?", (now_ms(), int(attempt_id)))
            store.append_event(
                "attempt.end",
                {"attempt_id": int(attempt_id), "ok": False, "error": "worktree_busy", "phase": "failed",
                 "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False},
                task_id=int(task_id), conn=conn,
            )
            return {"ok": False, "attempt_id": attempt_id, "error_kind": "worktree_busy",
                    "summary": f"worktree locked by another active attempt: {cwd}",
                    "served_model": None, "served_vendor": None, "proof": "absent",
                    "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False}
        if canon_sid and acquire_lease(store, f"session:{adapter.name}:{canon_sid}", int(attempt_id), conn=conn) is None:
            conn.execute("UPDATE attempt SET ended = ?, error = 'session_busy', phase = 'failed' WHERE id = ?", (now_ms(), int(attempt_id)))
            store.append_event(
                "attempt.end",
                {"attempt_id": int(attempt_id), "ok": False, "error": "session_busy", "phase": "failed",
                 "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False},
                task_id=int(task_id), conn=conn,
            )
            release_leases(store, int(attempt_id), conn=conn)
            return {"ok": False, "attempt_id": attempt_id, "error_kind": "session_busy",
                    "summary": f"session {adapter.name}:{canon_sid} already has an active writer",
                    "served_model": None, "served_vendor": None, "proof": "absent",
                    "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False}

    log_path = logs_dir / f"attempt-{attempt_id}.log"
    if cmd.transport == "codex_app_server":
        codex_fatal = True
        try:
            res = run_codex_app_server_turn(
                store, task_id, int(attempt_id), cmd, req, cwd, log_path, cmd.env,
                wall_timeout_s=wall_timeout_s, silence_timeout_s=silence_timeout_s,
                memory_limit_mb=memory_limit_mb, exact_model=(exact_model or verify_model_on_first_event),
                require_containment=needs_containment,
            )
            codex_spawned = bool(res.get("spawned", True))
            codex_cleanup_ok = res.get("cleanup_verified", True if codex_spawned else None)
            codex_contained = bool(res.get("contained", True)) if codex_spawned else False
            codex_uncontained_fb = bool(res.get("uncontained_fallback", False)) if codex_spawned else False
            codex_fatal = bool(codex_spawned and (codex_cleanup_ok is False) and (not codex_uncontained_fb))
            _finalize_attempt(
                store, task_id, int(attempt_id), account["alias"],
                ok=res["ok"], served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof") or "absent", error_kind=res.get("error_kind"),
                summary=res.get("summary") or "", exit_code=int(res.get("exit_code") or 0),
                usage=res.get("usage") or {}, session_id=res.get("session_id"), effort_served=res.get("effort_served"),
                rate_limits=res.get("rate_limits"), cred_exp_ms=res.get("cred_exp_ms"),
                cli_name=account["cli"], spawned=codex_spawned, cleanup_verified=codex_cleanup_ok,
                contained=codex_contained, uncontained_fallback=codex_uncontained_fb,
            )
            return {
                **res, "steer_mode": steer_mode, "spawned": codex_spawned,
                "cleanup_verified": codex_cleanup_ok, "contained": codex_contained,
                "uncontained_fallback": codex_uncontained_fb,
            }
        finally:
            if codex_fatal:
                _pin_attempt_leases_indeterminate(store, task_id, int(attempt_id), "codex stop_tree unverified")
            else:
                _release_non_worktree_leases(store, int(attempt_id), release_worktree=release_worktree_lease, wt_resource=wt_resource)

    env = dict(os.environ)
    env.update(cmd.env)
    cp = None
    log_fh = None
    t_out = None
    t_err = None
    t_in = None
    write_q: queue.Queue[tuple[bytes, Any] | None] = queue.Queue()
    ack_q: queue.Queue[tuple[int, str, str | None]] = queue.Queue()
    stdout_eof = threading.Event()
    dispatched_ctrls: set[int] = set()
    inflight_steers: dict[int, tuple[str, str]] = {}
    immediate_abort: str | None = None
    graceful_stop: str | None = None
    interrupt_deadline: float | None = None
    abort_summary: str | None = None
    out_chunks = _BoundedStreamCapture()
    err_chunks = _BoundedStreamCapture()
    line_q: queue.Queue[str] = queue.Queue(maxsize=MAX_LINE_QUEUE)
    log_lock = threading.Lock()
    live_session_id: str | None = canon_sid
    session_locked = bool(canon_sid)
    first_model_seen: str | None = None
    seen_result = False
    control_acked = False
    stdin_eof_sent = False
    last_db_ts = 0.0
    live_text_parts: list[str] = []
    live_text_len = 0
    last_dlg_ts = 0.0
    last_dlg_flushed_len = 0
    observed_rates: list[Any] = []
    observed_cred_exp: int | None = None
    check_first_model = exact_model or verify_model_on_first_event
    exit_code = -1
    cp_spawned = False
    tree_contained = True
    tree_stopped = True
    leader_exited = True
    cleanup_verified: bool | None = None
    uncontained_fallback = False
    cleanup_fatal = False
    has_structured_events = callable(getattr(adapter, "parse_event", None))

    def _cleanup_policy(extra_session: bool = False) -> tuple[bool | None, bool]:
        if not cp_spawned:
            return None, False
        if tree_stopped:
            return True, False
        has_excl = bool(
            extra_session or wt_resource or session_locked or live_session_id or canon_sid
            or store.query_one("SELECT 1 FROM lease WHERE holder = ?", (int(attempt_id),))
        )
        return False, bool(not tree_contained and leader_exited and not has_excl)

    def _flush_acks() -> None:
        while True:
            try:
                _cid, _st, _rsn = ack_q.get_nowait()
            except queue.Empty:
                return
            meta = inflight_steers.pop(_cid, None)
            if _st == "refused":
                with store.tx() as conn:
                    ts_a = now_ms()
                    conn.execute(
                        "UPDATE control SET status = 'refused', reason = ?, handled = ? WHERE id = ?",
                        ((_rsn or "stdin write failed")[:200], ts_a, int(_cid)),
                    )
                    if meta and str(meta[1] or "").strip():
                        conn.execute(
                            "INSERT INTO message(sender, recipient, body, sent) VALUES (?, ?, ?, ?)",
                            (str(meta[0] or "operator"), int(task_id), str(meta[1]).strip()[:500], ts_a),
                        )
                    store.append_event("control.handled", {"control_id": int(_cid), "status": "refused"}, task_id=int(task_id), conn=conn)
            else:
                store.mark_control(_cid, _st, _rsn)

    try:
        log_fh = open_private_binary(log_path)
        use_stdin = cmd.stdin_text is not None or cmd.keep_stdin_open
        root_tag = hashlib.sha256(str(store.path).encode("utf-8")).hexdigest()[:8]
        unit_hint = make_scope_unit_hint(root_tag, int(attempt_id))
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET launch_state = 'spawning', scope_unit = ? WHERE id = ?", (unit_hint, attempt_id))
        cp = spawn_contained(
            cmd.argv, cwd=str(cwd), env=env, stdin_pipe=use_stdin,
            memory_limit_mb=memory_limit_mb, require_containment=needs_containment, unit_hint=unit_hint,
        )
        cp_spawned = True
        tree_contained = bool(cp.contained)
        with store.tx() as conn:
            cur = conn.execute(
                "UPDATE attempt SET pid = ?, birth = ?, scope_unit = ?, launch_state = 'running' "
                "WHERE id = ? AND ended IS NULL AND launch_state = 'spawning'",
                (cp.pid, cp.birth, cp.scope_unit, attempt_id),
            )
            claimed = cur.rowcount == 1
        if not claimed:
            tree_stopped = bool(stop_tree(cp, grace_s=1.0)) and tree_stopped
            leader_exited = bool(cp.proc.poll() is not None) and leader_exited
            close_job(cp)
            cp = None
            immediate_abort = "launch_aborted_by_reconcile"
            abort_summary = f"attempt {attempt_id} was reconciled before spawn registration completed"
        if cp is not None:
            tracker = LivenessTracker(
                startup_timeout_s=min(120.0, wall_timeout_s),
                silence_timeout_s=silence_timeout_s,
                wall_timeout_s=wall_timeout_s,
            )
            t_out = threading.Thread(target=_drain_stream, args=(cp.proc.stdout, out_chunks, tracker, log_fh, log_lock, line_q, stdout_eof), daemon=True)
            t_err = threading.Thread(target=_drain_stream, args=(cp.proc.stderr, err_chunks, tracker, log_fh, log_lock, None), daemon=True)
            t_out.start()
            t_err.start()
            if use_stdin and cp.proc.stdin is not None:
                t_in = threading.Thread(target=_stdin_writer_loop, args=(cp.proc.stdin, write_q), daemon=True)
                t_in.start()
                if cmd.stdin_text is not None:
                    write_q.put((cmd.stdin_text.encode("utf-8"), None))
                if not cmd.keep_stdin_open:
                    write_q.put(None)
                    stdin_eof_sent = True

        def _process_events(limit: int = 64) -> None:
            nonlocal live_session_id, session_locked, first_model_seen, seen_result, control_acked
            nonlocal immediate_abort, abort_summary, observed_cred_exp, last_db_ts
            nonlocal live_text_len, last_dlg_ts, last_dlg_flushed_len
            for _ in range(limit):
                try:
                    ln = line_q.get_nowait()
                except queue.Empty:
                    return
                ev = adapter_parse_event(adapter, ln)
                if ev is None:
                    if not has_structured_events and ln.strip():
                        tracker.mark_progress()
                    continue
                if ev.kind in ("init", "thinking", "text", "tool_start", "tool_end", "result", "control_ack", "error"):
                    tracker.mark_progress()
                now_t = time.monotonic()
                if ev.session_id:
                    if canon_sid and ev.session_id != canon_sid:
                        immediate_abort = "resume_session_mismatch"
                        abort_summary = f"resume mismatch: asked={canon_sid!r} got={ev.session_id!r}"
                        return
                    if not live_session_id:
                        live_session_id = ev.session_id
                    if not session_locked:
                        if acquire_lease(store, f"session:{adapter.name}:{ev.session_id}", int(attempt_id)) is None:
                            immediate_abort = "session_busy"
                            abort_summary = f"session {adapter.name}:{ev.session_id} already has an active writer"
                            return
                        session_locked = True
                        store.update_attempt_live(int(attempt_id), resume_ref=ev.session_id, last_event_at=now_ms())
                if ev.model and first_model_seen is None:
                    first_model_seen = ev.model
                    if check_first_model and model and ev.model != model:
                        immediate_abort = "first_event_model_mismatch"
                        abort_summary = f"first-event model mismatch: asked={model!r} served={ev.model!r}"
                        return
                if ev.rate_limits:
                    observed_rates.extend(ev.rate_limits)
                if ev.credential_expires_at_ms is not None:
                    observed_cred_exp = ev.credential_expires_at_ms
                if ev.kind == "control_ack":
                    control_acked = True
                elif ev.kind == "tool_start":
                    tracker.mark_tool_start(ev.tool_name or "tool")
                    store.update_attempt_live(int(attempt_id), phase="tool", tool=tracker.open_tool, last_event_at=now_ms())
                    last_db_ts = now_t
                elif ev.kind == "tool_end":
                    tracker.mark_tool_end()
                    store.update_attempt_live(int(attempt_id), phase="tool" if tracker.open_tools else "thinking", tool=tracker.open_tool, last_event_at=now_ms())
                    last_db_ts = now_t
                elif ev.kind == "result":
                    seen_result = True
                    store.update_attempt_live(int(attempt_id), phase="finishing", tool=None, last_event_at=now_ms(), served=ev.model or first_model_seen)
                    last_db_ts = now_t
                elif ev.kind == "text" and ev.text:
                    if live_text_len < 16000:
                        chunk_t = ev.text[: 16000 - live_text_len]
                        live_text_parts.append(chunk_t)
                        live_text_len += len(chunk_t)
                    if (now_t - last_dlg_ts) >= 5.0 and (live_text_len - last_dlg_flushed_len) >= 200:
                        last_dlg_ts = now_t
                        last_dlg_flushed_len = live_text_len
                        _safe_upsert_dialogue(store, task_id, int(attempt_id), "".join(live_text_parts))
                    if (now_t - last_db_ts) >= 1.0:
                        last_db_ts = now_t
                        store.update_attempt_live(int(attempt_id), phase="thinking", last_event_at=now_ms())
                elif (now_t - last_db_ts) >= 1.0 and ev.kind != "other":
                    last_db_ts = now_t
                    store.update_attempt_live(int(attempt_id), phase=None, last_event_at=now_ms())

        while cp is not None and cp.proc.poll() is None:
            _flush_acks()
            _process_events(64)
            if immediate_abort:
                break
            pending_ctrls = store.poll_pending_controls(task_id, int(attempt_id))
            has_pending_steer = bool(inflight_steers)
            for ctrl in pending_ctrls:
                cid = int(ctrl["id"])
                if cid in dispatched_ctrls:
                    continue
                ckind = ctrl["kind"]
                if ckind == "steer":
                    has_pending_steer = True
                    dispatched_ctrls.add(cid)
                    payload = adapter_steer_input(adapter, str(ctrl["body"]))
                    if cmd.keep_stdin_open and not stdin_eof_sent and payload and graceful_stop is None:
                        target_st = "joined" if (steer_mode == "live" and not seen_result) else "next_turn"
                        inflight_steers[cid] = (str(ctrl.get("sender") or "operator"), str(ctrl["body"]))
                        def _ack_steer(ok_w: bool, err_w: str | None, _cid: int = cid, _st: str = target_st) -> None:
                            ack_q.put((_cid, _st if ok_w else "refused", f"{steer_mode} stdin delivered" if ok_w else err_w))
                        write_q.put((payload.encode("utf-8"), _ack_steer))
                    else:
                        store.mark_control(cid, "refused", f"{adapter.name} ({steer_mode}) cannot accept mid-turn stdin now")
                elif ckind in ("interrupt", "cancel"):
                    dispatched_ctrls.add(cid)
                    store.update_attempt_live(int(attempt_id), phase="stopping", last_event_at=now_ms())
                    int_msg = adapter_interrupt_input(adapter, f"r-{cid}")
                    if cmd.keep_stdin_open and not stdin_eof_sent and int_msg:
                        write_q.put((int_msg.encode("utf-8"), None))
                    store.mark_control(cid, "applied", f"{ckind} dispatched")
                    graceful_stop = "cancelled_by_operator" if ckind == "cancel" else "interrupted_by_operator"
                    abort_summary = f"attempt {attempt_id} {graceful_stop}"
                    interrupt_deadline = time.monotonic() + (1.5 if (int_msg and cmd.keep_stdin_open) else 0.1)

            if graceful_stop and (control_acked or seen_result or (interrupt_deadline is not None and time.monotonic() >= interrupt_deadline)):
                break
            if seen_result and cmd.keep_stdin_open and not has_pending_steer and not stdin_eof_sent:
                write_q.put(None)
                stdin_eof_sent = True
            t_reason = tracker.check()
            if t_reason is not None and graceful_stop is None:
                immediate_abort = t_reason
                abort_summary = f"attempt {attempt_id} failed: {t_reason}"
                break
            time.sleep(0.05)

        if cp is not None:
            tree_stopped = bool(stop_tree(cp, grace_s=1.0)) and tree_stopped
            leader_exited = bool(cp.proc.poll() is not None) and leader_exited
            close_job(cp)
            saved_cp = cp
            cp = None
        else:
            saved_cp = None
        if not stdin_eof_sent and t_in is not None:
            write_q.put(None)
            stdin_eof_sent = True
        if t_in is not None:
            t_in.join(timeout=2.0)
        _flush_acks()
        if t_out is not None:
            t_out.join(timeout=5.0)
        if t_err is not None:
            t_err.join(timeout=5.0)
        if saved_cp is not None:
            if (t_out is not None and t_out.is_alive()) or not stdout_eof.is_set():
                try:
                    if saved_cp.proc.stdout is not None:
                        saved_cp.proc.stdout.close()
                except Exception:
                    pass
                if immediate_abort is None and graceful_stop is None:
                    immediate_abort = "stdout_drain_incomplete"
                    abort_summary = "stdout reader did not reach EOF before timeout"
            else:
                while not line_q.empty():
                    _process_events(256)
                    if immediate_abort:
                        break
            exit_code = int(saved_cp.proc.returncode or 0) if saved_cp.proc.poll() is not None else -1
        else:
            exit_code = -1
    except ContainmentUnavailableError as exc:
        msg_cu = str(exc)[:180]
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=False, served_model=None, served_vendor=None, proof="absent",
            error_kind="containment_unavailable", summary=msg_cu, exit_code=-1, usage={},
            session_id=live_session_id, rate_limits=observed_rates, cred_exp_ms=observed_cred_exp,
            cli_name=account["cli"], spawned=False, cleanup_verified=None,
            contained=False, uncontained_fallback=False,
        )
        return {"ok": False, "attempt_id": attempt_id, "exit_code": -1,
                "error_kind": "containment_unavailable", "summary": msg_cu, "log_path": str(log_path),
                "served_model": None, "served_vendor": None, "proof": "absent",
                "session_id": live_session_id, "steer_mode": steer_mode,
                "spawned": False, "cleanup_verified": None, "contained": False,
                "uncontained_fallback": False}
    except BaseException as exc:
        if t_in is not None:
            if not stdin_eof_sent:
                write_q.put(None)
                stdin_eof_sent = True
            t_in.join(timeout=1.0)
        _flush_acks()
        if cp is not None:
            tree_stopped = bool(stop_tree(cp, grace_s=1.0)) and tree_stopped
            leader_exited = bool(cp.proc.poll() is not None) and leader_exited
            close_job(cp)
            cp = None
        cleanup_verified, uncontained_fallback = _cleanup_policy()
        if immediate_abort is None and graceful_stop is None:
            immediate_abort = "spawn_failed"
            abort_summary = f"spawn_failed: {str(exc)[:180]}"
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=False, served_model=first_model_seen, served_vendor=None, proof="reported" if first_model_seen else "absent",
            error_kind=immediate_abort or graceful_stop or "spawn_failed",
            summary=abort_summary or str(exc)[:180], exit_code=-1, usage={},
            session_id=live_session_id, rate_limits=observed_rates, cred_exp_ms=observed_cred_exp,
            cli_name=account["cli"], spawned=cp_spawned, cleanup_verified=cleanup_verified,
            contained=(tree_contained if cp_spawned else False), uncontained_fallback=uncontained_fallback,
        )
        raise
    finally:
        # Unconditional tree termination & Job Object close BEFORE releasing leases!
        try:
            if not stdin_eof_sent:
                write_q.put(None)
            if cp is not None:
                tree_stopped = bool(stop_tree(cp, grace_s=1.0)) and tree_stopped
                leader_exited = bool(cp.proc.poll() is not None) and leader_exited
                close_job(cp)
                cp = None
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass
        finally:
            cleanup_verified, uncontained_fallback = _cleanup_policy()
            cleanup_fatal = bool(cp_spawned and (cleanup_verified is False) and (not uncontained_fallback))
            if cleanup_fatal:
                try:
                    _pin_attempt_leases_indeterminate(store, task_id, int(attempt_id), "stop_tree unverified")
                except Exception:
                    pass
            else:
                _release_non_worktree_leases(store, int(attempt_id), release_worktree=release_worktree_lease, wt_resource=wt_resource)

    if cleanup_fatal:
        immediate_abort = immediate_abort or graceful_stop or "cleanup_unverified"
        abort_summary = abort_summary or "process tree termination unverified; leases pinned indeterminate"
    abort_reason = immediate_abort or graceful_stop
    if abort_reason is not None:
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=False, served_model=first_model_seen, served_vendor=None, proof="reported" if first_model_seen else "absent",
            error_kind=abort_reason, summary=abort_summary or abort_reason, exit_code=exit_code, usage={},
            session_id=live_session_id, rate_limits=observed_rates, cred_exp_ms=observed_cred_exp,
            cli_name=account["cli"], spawned=cp_spawned, cleanup_verified=cleanup_verified,
            contained=(tree_contained if cp_spawned else False), uncontained_fallback=uncontained_fallback,
        )
        return {"ok": False, "attempt_id": attempt_id, "exit_code": exit_code, "error_kind": abort_reason,
                "summary": abort_summary or abort_reason, "log_path": str(log_path),
                "served_model": first_model_seen, "served_vendor": None, "proof": "reported" if first_model_seen else "absent",
                "session_id": live_session_id, "steer_mode": steer_mode,
                "spawned": cp_spawned, "cleanup_verified": cleanup_verified,
                "contained": (tree_contained if cp_spawned else False),
                "uncontained_fallback": uncontained_fallback}

    stdout_txt = out_chunks.getvalue().decode("utf-8", errors="replace")
    stderr_txt = err_chunks.getvalue().decode("utf-8", errors="replace")
    try:
        parsed = adapter.parse_output(stdout_txt, stderr_txt, exit_code)
        if parsed.session_id and not live_session_id:
            live_session_id = parsed.session_id
        if cp_spawned and not tree_stopped:
            cv2, fb2 = _cleanup_policy(extra_session=bool(live_session_id))
            cleanup_verified, uncontained_fallback = cv2, fb2
        dlg_text = ((parsed.text or "").strip() or "".join(live_text_parts).strip()) if parsed.ok else "".join(live_text_parts).strip()
        if cp_spawned and not tree_stopped and (cleanup_verified is False) and not uncontained_fallback:
            # Record session & unresolved cleanup atomically BEFORE any optional lease/pin/dialogue writes
            # so concurrent connections immediately see the blocker even if lease writes fail or pause.
            with store.tx() as conn:
                conn.execute(
                    "UPDATE attempt SET resume_ref = COALESCE(?, resume_ref), phase = 'cleanup_unverified', "
                    "error = COALESCE(error, 'cleanup_unverified') WHERE id = ?",
                    (live_session_id, int(attempt_id)),
                )
                if live_session_id:
                    trow_s = conn.execute("SELECT session_json FROM task WHERE id = ?", (int(task_id),)).fetchone()
                    prev_sj = json.loads(trow_s["session_json"]) if (trow_s and trow_s["session_json"]) else {}
                    srec = {**prev_sj, "account": account["alias"], "session_id": live_session_id, "cli": adapter.name}
                    conn.execute("UPDATE task SET session_json = ? WHERE id = ?", (canonical_json(srec), int(task_id)))
            if live_session_id:
                try:
                    acquire_lease(store, f"session:{adapter.name}:{live_session_id}", int(attempt_id), indeterminate=True)
                except Exception:
                    pass
            try:
                _pin_attempt_leases_indeterminate(store, task_id, int(attempt_id), "uncontained launch with session")
            except Exception:
                pass
            err_k = parsed.error_kind or "cleanup_unverified"
            _finalize_attempt(
                store, task_id, int(attempt_id), account["alias"],
                ok=False, served_model=parsed.served_model, served_vendor=parsed.served_vendor,
                proof=parsed.proof, error_kind=err_k,
                summary=parsed.summary or "uncontained launch with session; leases pinned indeterminate",
                exit_code=exit_code, usage=parsed.usage, session_id=live_session_id,
                effort_served=parsed.effort_served, rate_limits=parsed.rate_limits or observed_rates,
                cred_exp_ms=parsed.credential_expires_at_ms or observed_cred_exp,
                cli_name=account["cli"], spawned=True, cleanup_verified=False,
                contained=tree_contained, uncontained_fallback=False,
            )
            if dlg_text:
                _safe_upsert_dialogue(store, task_id, int(attempt_id), dlg_text)
            return {
                "ok": False, "attempt_id": attempt_id, "exit_code": exit_code,
                "error_kind": err_k,
                "summary": parsed.summary or "uncontained launch with session; leases pinned indeterminate",
                "served_model": parsed.served_model, "served_vendor": parsed.served_vendor,
                "proof": parsed.proof, "usage": parsed.usage, "log_path": str(log_path),
                "session_id": live_session_id, "effort_served": parsed.effort_served,
                "steer_mode": steer_mode, "spawned": True, "cleanup_verified": False,
                "contained": tree_contained, "uncontained_fallback": False,
            }
        if canon_sid and parsed.session_id and parsed.session_id != canon_sid:
            _finalize_attempt(
                store, task_id, int(attempt_id), account["alias"],
                ok=False, served_model=parsed.served_model, served_vendor=parsed.served_vendor,
                proof=parsed.proof, error_kind="resume_session_mismatch",
                summary=f"resume mismatch: asked={canon_sid!r} got={parsed.session_id!r}",
                exit_code=exit_code, usage=parsed.usage, session_id=parsed.session_id, cli_name=account["cli"],
                spawned=cp_spawned, cleanup_verified=cleanup_verified,
                contained=(tree_contained if cp_spawned else False), uncontained_fallback=uncontained_fallback,
            )
            return {"ok": False, "attempt_id": attempt_id, "exit_code": exit_code, "error_kind": "resume_session_mismatch",
                    "summary": f"resume mismatch: asked={canon_sid!r} got={parsed.session_id!r}",
                    "log_path": str(log_path), "served_model": parsed.served_model,
                    "served_vendor": parsed.served_vendor, "proof": parsed.proof,
                    "session_id": parsed.session_id, "steer_mode": steer_mode,
                    "spawned": cp_spawned, "cleanup_verified": cleanup_verified,
                    "contained": (tree_contained if cp_spawned else False),
                    "uncontained_fallback": uncontained_fallback}
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=parsed.ok, served_model=parsed.served_model, served_vendor=parsed.served_vendor,
            proof=parsed.proof, error_kind=parsed.error_kind, summary=parsed.summary,
            exit_code=exit_code, usage=parsed.usage, session_id=live_session_id,
            effort_served=parsed.effort_served, rate_limits=parsed.rate_limits or observed_rates,
            cred_exp_ms=parsed.credential_expires_at_ms or observed_cred_exp, cli_name=account["cli"],
            spawned=cp_spawned, cleanup_verified=cleanup_verified,
            contained=(tree_contained if cp_spawned else False), uncontained_fallback=uncontained_fallback,
        )
        if dlg_text:
            _safe_upsert_dialogue(store, task_id, int(attempt_id), dlg_text)
        out_res = {
            "ok": parsed.ok, "attempt_id": attempt_id, "exit_code": exit_code,
            "error_kind": parsed.error_kind, "summary": parsed.summary, "full_text": parsed.text,
            "served_model": parsed.served_model, "served_vendor": parsed.served_vendor,
            "proof": parsed.proof, "usage": parsed.usage, "log_path": str(log_path),
            "session_id": live_session_id, "effort_served": parsed.effort_served,
            "steer_mode": steer_mode, "spawned": cp_spawned, "cleanup_verified": cleanup_verified,
            "contained": (tree_contained if cp_spawned else False), "uncontained_fallback": uncontained_fallback,
        }
        if not parsed.ok:
            ex = extract_failure_excerpt((stderr_txt + "\n" + stdout_txt).strip())
            if ex:
                out_res["failure_excerpt"] = ex
        return out_res
    except Exception as exc:
        parse_err = f"parse_failed: {str(exc)[:180]}"
        ar_chk = store.query_one("SELECT ended FROM attempt WHERE id = ?", (int(attempt_id),))
        if ar_chk is None or ar_chk["ended"] is None:
            _finalize_attempt(
                store, task_id, int(attempt_id), account["alias"],
                ok=False, served_model=first_model_seen, served_vendor=None,
                proof="reported" if first_model_seen else "absent",
                error_kind="parse_failed", summary=parse_err, exit_code=exit_code, usage={},
                session_id=live_session_id, rate_limits=observed_rates, cred_exp_ms=observed_cred_exp,
                cli_name=account["cli"], spawned=cp_spawned, cleanup_verified=cleanup_verified,
                contained=(tree_contained if cp_spawned else False), uncontained_fallback=uncontained_fallback,
            )
        return {
            "ok": False, "attempt_id": attempt_id, "exit_code": exit_code,
            "error_kind": "parse_failed", "summary": parse_err, "log_path": str(log_path),
            "served_model": first_model_seen, "served_vendor": None,
            "proof": "reported" if first_model_seen else "absent",
            "session_id": live_session_id, "steer_mode": steer_mode,
            "spawned": cp_spawned, "cleanup_verified": cleanup_verified,
            "contained": (tree_contained if cp_spawned else False), "uncontained_fallback": uncontained_fallback,
        }

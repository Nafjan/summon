"""Headless turn runner: non-blocking writer queue, live logs, session locks, nested cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import queue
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
from summon_core.lease import FAR_FUTURE_MS, acquire_lease, release_leases
from summon_core.live_codex import run_codex_app_server_turn
from summon_core.liveness import LivenessTracker
from summon_core.proc import (
    birth_token_pid, close_job, is_process_alive, kill_pid_tree, process_birth_token, spawn_contained, stop_tree,
    verify_descendants_dead,
)
from summon_core.store import Store, canonical_json, now_ms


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
        if not r["pid"]:
            tree_dead = (r["launch_state"] != "spawning") and (not r["scope_unit"])
        elif not r["birth"]:
            tree_dead = False
        elif is_process_alive(r["pid"], r["birth"]):
            # Supervisor is dead -> kill surviving orphaned child tree before marking uncertain
            tree_dead = bool(
                kill_pid_tree(r["pid"], r["birth"], scope_unit=r["scope_unit"])
                if r["scope_unit"] else kill_pid_tree(r["pid"], r["birth"])
            )
        else:
            tree_dead = bool(verify_descendants_dead(r["pid"], r["birth"], scope_unit=r["scope_unit"]))
        dead_rows.append((r, tree_dead))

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
            dead_fin.append(r)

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
        for r in dead_fin:
            spec = json.loads(r["spec_json"])
            if spec.get("side_effects"):
                conn.execute("UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?", (FAR_FUTURE_MS, r["id"]))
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


def _drain_stream(
    pipe, chunks: list[bytes], tracker: LivenessTracker,
    log_fh, log_lock: threading.Lock, line_q: queue.Queue[str] | None = None,
    eof_event: threading.Event | None = None,
) -> None:
    buf = b""
    retained = 0
    try:
        while True:
            chunk = pipe.read1(8192) if hasattr(pipe, "read1") else pipe.read(8192)
            if not chunk:
                if eof_event is not None:
                    eof_event.set()
                break
            tracker.mark_output()
            if retained < MAX_RETAINED_BYTES:
                keep = chunk[: MAX_RETAINED_BYTES - retained]
                chunks.append(keep)
                retained += len(keep)
            with log_lock:
                log_fh.write(chunk.replace(b"\r\n", b"\n"))
                log_fh.flush()
            if line_q is not None:
                buf += chunk
                while b"\n" in buf:
                    raw_ln, buf = buf.split(b"\n", 1)
                    line_q.put(raw_ln.decode("utf-8", errors="replace").rstrip("\r"))
        if line_q is not None and buf.strip():
            line_q.put(buf.decode("utf-8", errors="replace").rstrip("\r"))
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
               error_sig = COALESCE(?, error_sig), cli_version = COALESCE(?, cli_version) WHERE id = ?""",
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
             "proof": proof, "error": error_kind, "error_sig": err_sig, "session_id": session_id, "phase": final_phase},
            task_id=int(task_id), conn=conn,
        )
    if not ok and error_kind and cli_name:
        check_and_trip_infra_breaker(store, account_alias, cli_name, error_kind, err_sig, int(attempt_id))


def _fail_early(store: Store, task_id: int, attempt_id: int | None, error_kind: str, summary: str) -> dict[str, Any]:
    if attempt_id is not None:
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET ended = ?, error = ?, phase = 'failed' WHERE id = ?", (now_ms(), error_kind, int(attempt_id)))
            store.expire_attempt_controls(int(attempt_id), forward_steers_to_mail=True, conn=conn)
            store.append_event("attempt.end", {"attempt_id": int(attempt_id), "error": error_kind}, task_id=int(task_id), conn=conn)
        release_leases(store, int(attempt_id))
    return {"ok": False, "attempt_id": attempt_id, "error_kind": error_kind, "summary": summary,
            "served_model": None, "served_vendor": None, "proof": "absent"}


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
    wt_resource = f"worktree:{cwd.resolve()}" if permission != "read-only" else None
    logs_dir.mkdir(parents=True, exist_ok=True)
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
            return {"ok": False, "attempt_id": attempt_id, "error_kind": "worktree_busy",
                    "summary": f"worktree locked by another active attempt: {cwd}",
                    "served_model": None, "served_vendor": None, "proof": "absent"}
        if canon_sid and acquire_lease(store, f"session:{adapter.name}:{canon_sid}", int(attempt_id), conn=conn) is None:
            conn.execute("UPDATE attempt SET ended = ?, error = 'session_busy', phase = 'failed' WHERE id = ?", (now_ms(), int(attempt_id)))
            release_leases(store, int(attempt_id), conn=conn)
            return {"ok": False, "attempt_id": attempt_id, "error_kind": "session_busy",
                    "summary": f"session {adapter.name}:{canon_sid} already has an active writer",
                    "served_model": None, "served_vendor": None, "proof": "absent"}

    log_path = logs_dir / f"attempt-{attempt_id}.log"
    if cmd.transport == "codex_app_server":
        try:
            res = run_codex_app_server_turn(
                store, task_id, int(attempt_id), cmd, req, cwd, log_path, cmd.env,
                wall_timeout_s=wall_timeout_s, silence_timeout_s=silence_timeout_s,
                memory_limit_mb=memory_limit_mb, exact_model=(exact_model or verify_model_on_first_event),
            )
            _finalize_attempt(
                store, task_id, int(attempt_id), account["alias"],
                ok=res["ok"], served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof") or "absent", error_kind=res.get("error_kind"),
                summary=res.get("summary") or "", exit_code=int(res.get("exit_code") or 0),
                usage=res.get("usage") or {}, session_id=res.get("session_id"), effort_served=res.get("effort_served"),
                rate_limits=res.get("rate_limits"), cred_exp_ms=res.get("cred_exp_ms"),
                cli_name=account["cli"],
            )
            return {**res, "steer_mode": steer_mode}
        finally:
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
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    line_q: queue.Queue[str] = queue.Queue()
    log_lock = threading.Lock()
    live_session_id: str | None = canon_sid
    session_locked = bool(canon_sid)
    first_model_seen: str | None = None
    seen_result = False
    control_acked = False
    stdin_eof_sent = False
    last_db_ts = 0.0
    observed_rates: list[Any] = []
    observed_cred_exp: int | None = None
    check_first_model = exact_model or verify_model_on_first_event
    exit_code = -1

    try:
        log_fh = log_path.open("wb")
        use_stdin = cmd.stdin_text is not None or cmd.keep_stdin_open
        root_tag = hashlib.sha256(str(store.path).encode("utf-8")).hexdigest()[:8]
        unit_hint = f"summon-{root_tag}-a{int(attempt_id)}-{os.urandom(4).hex()}.scope"
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET launch_state = 'spawning', scope_unit = ? WHERE id = ?", (unit_hint, attempt_id))
        cp = spawn_contained(cmd.argv, cwd=str(cwd), env=env, stdin_pipe=use_stdin, memory_limit_mb=memory_limit_mb, unit_hint=unit_hint)
        with store.tx() as conn:
            cur = conn.execute(
                "UPDATE attempt SET pid = ?, birth = ?, scope_unit = ?, launch_state = 'running' "
                "WHERE id = ? AND ended IS NULL AND launch_state = 'spawning'",
                (cp.pid, cp.birth, cp.scope_unit, attempt_id),
            )
            claimed = cur.rowcount == 1
        if not claimed:
            stop_tree(cp, grace_s=1.0)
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
            for _ in range(limit):
                try:
                    ln = line_q.get_nowait()
                except queue.Empty:
                    return
                ev = adapter_parse_event(adapter, ln)
                if ev is None:
                    continue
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
                elif (now_t - last_db_ts) >= 1.0:
                    last_db_ts = now_t
                    store.update_attempt_live(int(attempt_id), phase="thinking" if ev.kind == "text" else None, last_event_at=now_ms())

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
            stop_tree(cp, grace_s=1.0)
            close_job(cp)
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
        if cp is not None:
            if (t_out is not None and t_out.is_alive()) or not stdout_eof.is_set():
                try:
                    if cp.proc.stdout is not None:
                        cp.proc.stdout.close()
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
            exit_code = int(cp.proc.returncode or 0) if cp.proc.poll() is not None else -1
        else:
            exit_code = -1
    except BaseException as exc:
        if t_in is not None:
            if not stdin_eof_sent:
                write_q.put(None)
                stdin_eof_sent = True
            t_in.join(timeout=1.0)
        _flush_acks()
        if immediate_abort is None and graceful_stop is None:
            immediate_abort = "spawn_failed"
            abort_summary = f"spawn_failed: {str(exc)[:180]}"
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=False, served_model=first_model_seen, served_vendor=None, proof="reported" if first_model_seen else "absent",
            error_kind=immediate_abort or graceful_stop or "spawn_failed",
            summary=abort_summary or str(exc)[:180], exit_code=-1, usage={},
            session_id=live_session_id, rate_limits=observed_rates, cred_exp_ms=observed_cred_exp,
            cli_name=account["cli"],
        )
        raise
    finally:
        # Unconditional tree termination & Job Object close BEFORE releasing leases!
        try:
            if not stdin_eof_sent:
                write_q.put(None)
            if cp is not None:
                stop_tree(cp, grace_s=1.0)
                close_job(cp)
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass
        finally:
            _release_non_worktree_leases(store, int(attempt_id), release_worktree=release_worktree_lease, wt_resource=wt_resource)

    abort_reason = immediate_abort or graceful_stop
    if abort_reason is not None:
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=False, served_model=first_model_seen, served_vendor=None, proof="reported" if first_model_seen else "absent",
            error_kind=abort_reason, summary=abort_summary or abort_reason, exit_code=exit_code, usage={},
            session_id=live_session_id, rate_limits=observed_rates, cred_exp_ms=observed_cred_exp,
            cli_name=account["cli"],
        )
        return {"ok": False, "attempt_id": attempt_id, "exit_code": exit_code, "error_kind": abort_reason,
                "summary": abort_summary or abort_reason, "log_path": str(log_path),
                "served_model": first_model_seen, "served_vendor": None, "proof": "reported" if first_model_seen else "absent",
                "session_id": live_session_id, "steer_mode": steer_mode}

    stdout_txt = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_txt = b"".join(err_chunks).decode("utf-8", errors="replace")
    parsed = adapter.parse_output(stdout_txt, stderr_txt, exit_code)
    if canon_sid and parsed.session_id and parsed.session_id != canon_sid:
        _finalize_attempt(
            store, task_id, int(attempt_id), account["alias"],
            ok=False, served_model=parsed.served_model, served_vendor=parsed.served_vendor,
            proof=parsed.proof, error_kind="resume_session_mismatch",
            summary=f"resume mismatch: asked={canon_sid!r} got={parsed.session_id!r}",
            exit_code=exit_code, usage=parsed.usage, session_id=parsed.session_id, cli_name=account["cli"],
        )
        return {"ok": False, "attempt_id": attempt_id, "exit_code": exit_code, "error_kind": "resume_session_mismatch",
                "summary": f"resume mismatch: asked={canon_sid!r} got={parsed.session_id!r}",
                "log_path": str(log_path), "served_model": parsed.served_model,
                "served_vendor": parsed.served_vendor, "proof": parsed.proof,
                "session_id": parsed.session_id, "steer_mode": steer_mode}
    _finalize_attempt(
        store, task_id, int(attempt_id), account["alias"],
        ok=parsed.ok, served_model=parsed.served_model, served_vendor=parsed.served_vendor,
        proof=parsed.proof, error_kind=parsed.error_kind, summary=parsed.summary,
        exit_code=exit_code, usage=parsed.usage, session_id=parsed.session_id or live_session_id,
        effort_served=parsed.effort_served, rate_limits=parsed.rate_limits or observed_rates,
        cred_exp_ms=parsed.credential_expires_at_ms or observed_cred_exp, cli_name=account["cli"],
    )
    return {
        "ok": parsed.ok, "attempt_id": attempt_id, "exit_code": exit_code,
        "error_kind": parsed.error_kind, "summary": parsed.summary, "full_text": parsed.text,
        "served_model": parsed.served_model, "served_vendor": parsed.served_vendor,
        "proof": parsed.proof, "usage": parsed.usage, "log_path": str(log_path),
        "session_id": parsed.session_id or live_session_id, "effort_served": parsed.effort_served,
        "steer_mode": steer_mode,
    }

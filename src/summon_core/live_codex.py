"""Codex app-server live JSON-RPC turn runner (non-blocking writer, strict correlation)."""

from __future__ import annotations

from collections import deque
import hashlib
import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any

from summon_adapters.base import QuotaWindow, TurnCommand, TurnRequest, canonical_vendor, truncate_summary
from summon_core.lease import acquire_lease
from summon_core.liveness import LivenessTracker
from summon_core.proc import ContainmentUnavailableError, close_job, make_scope_unit_hint, spawn_contained, stop_tree
from summon_core.store import Store, canonical_json, now_ms, open_private_binary

_OK_TERMINAL = frozenset({"completed", "succeeded", "success"})
MAX_RETAINED_BYTES = 16 * 1024 * 1024
MAX_STDERR_LINES = 200


def _to_reset_ms(raw: Any) -> int | None:
    if isinstance(raw, (int, float)):
        return int(raw * 1000) if raw < 1e12 else int(raw)
    return None


def _parse_codex_window(kind_hint: str, obj: dict[str, Any]) -> QuotaWindow | None:
    rem: float | None = None
    if isinstance(obj.get("remaining_pct"), (int, float)):
        rem = float(obj["remaining_pct"])
    elif isinstance(obj.get("remainingPercent"), (int, float)):
        rem = float(obj["remainingPercent"])
    elif isinstance(obj.get("usedPercent"), (int, float)):
        rem = 100.0 - float(obj["usedPercent"])
    elif isinstance(obj.get("used_percent"), (int, float)):
        rem = 100.0 - float(obj["used_percent"])
    elif isinstance(obj.get("utilization"), (int, float)):
        u = float(obj["utilization"])
        rem = (1.0 - u) * 100.0 if u <= 1.0 else (100.0 - u)
    if rem is None:
        return None
    kind = str(obj.get("kind") or obj.get("name") or "")
    mins = obj.get("windowDurationMins") if obj.get("windowDurationMins") is not None else obj.get("window_minutes")
    if not kind:
        if isinstance(mins, (int, float)):
            kind = "5h" if mins <= 360 else "weekly"
        else:
            kind = kind_hint
    reset_ms = _to_reset_ms(obj.get("reset_at_ms") or obj.get("resetsAt") or obj.get("resetAt"))
    return QuotaWindow(
        kind=kind or "window",
        remaining_pct=round(max(0.0, min(100.0, rem)), 2),
        reset_at_ms=reset_ms,
        source="codex_app_server",
        observed_at_ms=now_ms(),
    )


def _extract_codex_rate_limits(params: dict[str, Any]) -> list[QuotaWindow]:
    if not isinstance(params, dict):
        return []
    raw = params.get("rateLimits") if "rateLimits" in params else (
        params.get("rate_limits") if "rate_limits" in params else params
    )
    out: list[QuotaWindow] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                w = _parse_codex_window("window", item)
                if w is not None:
                    out.append(w)
    elif isinstance(raw, dict):
        direct = _parse_codex_window(str(raw.get("kind") or "window"), raw)
        if direct is not None:
            out.append(direct)
        else:
            for k, v in raw.items():
                if isinstance(v, dict):
                    w = _parse_codex_window(str(k), v)
                    if w is not None:
                        out.append(w)
    return out


def run_codex_app_server_turn(
    store: Store,
    task_id: int,
    attempt_id: int,
    cmd: TurnCommand,
    req: TurnRequest,
    cwd: Path,
    log_path: Path,
    env: dict[str, str | None],
    *,
    wall_timeout_s: float = 1800.0,
    silence_timeout_s: float = 900.0,
    memory_limit_mb: int | None = None,
    exact_model: bool = False,
    require_containment: bool = False,
) -> dict[str, Any]:
    """Run one live Codex app-server turn with ordered non-blocking writes & tree kill."""
    cp = None
    log_lock = threading.Lock()
    lines_q: queue.Queue[str | None] = queue.Queue(maxsize=4096)
    write_q: queue.Queue[tuple[bytes, int | None] | None] = queue.Queue()
    failed_steer_q: queue.Queue[tuple[int, str]] = queue.Queue()
    write_failed = threading.Event()
    stop_reading = threading.Event()
    t_in: threading.Thread | None = None
    tracker = LivenessTracker(
        startup_timeout_s=min(120.0, wall_timeout_s),
        silence_timeout_s=silence_timeout_s,
        wall_timeout_s=wall_timeout_s,
    )
    log_fh = open_private_binary(log_path)
    stderr_buf: deque[str] = deque(maxlen=MAX_STDERR_LINES)
    observed_rates: list[QuotaWindow] = []

    def _log(tag: str, text: str) -> None:
        with log_lock:
            log_fh.write(f"[{tag}] {text}\n".replace("\r\n", "\n").encode("utf-8", errors="replace"))
            log_fh.flush()

    def _put_line(val: str | None) -> None:
        while not stop_reading.is_set():
            try:
                lines_q.put(val, timeout=0.1)
                return
            except queue.Full:
                continue

    def _read_stdout() -> None:
        assert cp and cp.proc.stdout
        try:
            for raw in iter(cp.proc.stdout.readline, b""):
                txt = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                tracker.mark_output()
                _log("OUT", txt)
                _put_line(txt)
                if stop_reading.is_set():
                    break
        except Exception:
            pass
        finally:
            _put_line(None)

    def _read_stderr() -> None:
        assert cp and cp.proc.stderr
        try:
            for raw in iter(cp.proc.stderr.readline, b""):
                txt = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                tracker.mark_output()
                stderr_buf.append(txt[:4096])
                _log("ERR", txt)
        except Exception:
            pass

    def _writer_loop() -> None:
        assert cp and cp.proc.stdin
        try:
            while True:
                item = write_q.get()
                if item is None:
                    break
                data, steer_cid = item
                if write_failed.is_set():
                    if steer_cid is not None:
                        failed_steer_q.put((steer_cid, "stdin pipe closed"))
                    continue
                try:
                    cp.proc.stdin.write(data)
                    cp.proc.stdin.flush()
                except OSError as exc:
                    write_failed.set()
                    if steer_cid is not None:
                        failed_steer_q.put((steer_cid, f"stdin write failed: {exc}"))
        finally:
            try:
                cp.proc.stdin.close()
            except Exception:
                pass

    def _send(obj: dict[str, Any], *, steer_cid: int | None = None) -> bool:
        if write_failed.is_set() or not cp or not cp.proc.stdin:
            return False
        write_q.put(((json.dumps(obj) + "\n").encode("utf-8"), steer_cid))
        return True

    next_id = 1
    pending_steer: dict[int, int] = {}
    pending_steer_meta: dict[int, tuple[str, str]] = {}
    dispatched_ctrl_ids: set[int] = set()

    def _refuse_and_forward_steer(cid: int, reason: str) -> None:
        meta = pending_steer_meta.pop(cid, None)
        with store.tx() as conn:
            ts = now_ms()
            conn.execute(
                "UPDATE control SET status = 'refused', reason = ?, handled = ? WHERE id = ?",
                (reason[:200], ts, cid),
            )
            if meta and str(meta[1] or "").strip():
                conn.execute(
                    "INSERT INTO message(sender, recipient, body, sent) VALUES (?, ?, ?, ?)",
                    (str(meta[0] or "operator"), int(task_id), str(meta[1]).strip()[:500], ts),
                )
            store.append_event("control.handled", {"control_id": cid, "status": "refused"}, task_id=int(task_id), conn=conn)

    def _drain_failed_steers() -> None:
        while True:
            try:
                fcid, frsn = failed_steer_q.get_nowait()
            except queue.Empty:
                return
            for rid_k in [k for k, v in pending_steer.items() if v == fcid]:
                pending_steer.pop(rid_k, None)
            _refuse_and_forward_steer(fcid, f"{frsn}; forwarded to next-turn mail")
    thread_id: str | None = None
    active_turn_id: str | None = None
    turn_started_ack = False
    thread_default_model: str | None = None
    turn_served_model: str | None = None
    effort_served: str | None = None
    # Per-item message accumulation (fixes multi/mixed delta+completed drops)
    item_order: list[str] = []
    item_deltas: dict[str, list[str]] = {}
    item_completed: dict[str, str] = {}
    retained_bytes = 0
    anon_seq = 0
    usage: dict[str, Any] = {}
    error_kind: str | None = None
    err_msg = ""
    turn_done = False
    ok = False
    last_db_ts = 0.0

    def _wait_rpc(target_id: int, timeout_s: float = 15.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout_s
        while (rem := deadline - time.monotonic()) > 0:
            try:
                ln = lines_q.get(timeout=min(0.1, rem))
            except queue.Empty:
                continue
            if ln is None:
                return None
            if not ln.lstrip().startswith("{"):
                continue
            try:
                msg = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") == "account/rateLimits/updated":
                observed_rates.extend(_extract_codex_rate_limits(msg.get("params") or {}))
                continue
            if msg.get("id") == target_id:
                return msg
        return None

    cp_spawned = False
    tree_contained = True
    tree_stopped = True
    leader_exited = True
    cleanup_verified = True
    uncontained_fallback = False
    cleanup_fatal = False
    early_res: dict[str, Any] | None = None
    try:
        root_tag = hashlib.sha256(str(store.path).encode("utf-8")).hexdigest()[:8]
        unit_hint = make_scope_unit_hint(root_tag, int(attempt_id))
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET launch_state = 'spawning', scope_unit = ? WHERE id = ?", (unit_hint, attempt_id))
        need_cont = bool(
            require_containment or req.permission != "read-only"
            or req.resume_ref or req.resumable or req.live_steer
        )
        cp = spawn_contained(
            cmd.argv, cwd=str(cwd), env=env, stdin_pipe=True,
            memory_limit_mb=memory_limit_mb, require_containment=need_cont, unit_hint=unit_hint,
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
            early_res = {"ok": False, "attempt_id": attempt_id, "error_kind": "launch_aborted_by_reconcile",
                         "summary": "attempt reconciled before spawn registration completed", "log_path": str(log_path),
                         "served_model": None, "served_vendor": None, "proof": "absent", "rate_limits": observed_rates}
            raise StopIteration

        threading.Thread(target=_read_stdout, daemon=True).start()
        threading.Thread(target=_read_stderr, daemon=True).start()
        t_in = threading.Thread(target=_writer_loop, daemon=True)
        t_in.start()

        _send({"jsonrpc": "2.0", "id": next_id, "method": "initialize", "params": {"clientInfo": {"name": "summon", "version": "4.0"}}})
        init_resp = _wait_rpc(next_id, 15.0)
        next_id += 1
        if not init_resp or "error" in init_resp:
            early_res = {"ok": False, "attempt_id": attempt_id, "error_kind": "provider_error",
                         "summary": "codex app-server initialize failed", "log_path": str(log_path),
                         "served_model": None, "served_vendor": None, "proof": "absent"}
            raise StopIteration
        _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        sandbox = "read-only" if req.permission == "read-only" else "workspace-write"
        t_params: dict[str, Any] = {"cwd": str(cwd), "approvalPolicy": "never", "sandbox": sandbox}
        if req.model:
            t_params["model"] = req.model
        if req.resume_ref:
            t_params["threadId"] = req.resume_ref
            method = "thread/resume"
        else:
            method = "thread/start"
        _send({"jsonrpc": "2.0", "id": next_id, "method": method, "params": t_params})
        t_resp = _wait_rpc(next_id, 15.0)
        next_id += 1
        if not t_resp or "error" in t_resp or not isinstance(t_resp.get("result"), dict):
            emsg = str((t_resp or {}).get("error") or f"{method} failed")
            early_res = {"ok": False, "attempt_id": attempt_id, "error_kind": "provider_error",
                         "summary": truncate_summary(emsg), "log_path": str(log_path),
                         "served_model": None, "served_vendor": None, "proof": "absent"}
            raise StopIteration
        res_obj = t_resp["result"]
        thread_obj = res_obj.get("thread") if isinstance(res_obj.get("thread"), dict) else res_obj
        thread_id = str(thread_obj.get("id") or thread_obj.get("threadId") or "") or None
        if req.resume_ref and thread_id != req.resume_ref:
            early_res = {"ok": False, "attempt_id": attempt_id, "error_kind": "resume_session_mismatch",
                         "summary": f"resume mismatch: asked={req.resume_ref!r} got={thread_id!r}",
                         "log_path": str(log_path), "served_model": None, "served_vendor": None, "proof": "absent"}
            raise StopIteration
        if isinstance(res_obj.get("model"), str):
            thread_default_model = res_obj["model"]
        if exact_model and req.model and thread_default_model and thread_default_model != req.model:
            early_res = {"ok": False, "attempt_id": attempt_id, "error_kind": "first_event_model_mismatch",
                         "summary": f"first-event model mismatch: asked={req.model!r} got={thread_default_model!r}",
                         "log_path": str(log_path), "served_model": thread_default_model,
                         "served_vendor": canonical_vendor(thread_default_model), "proof": "inferred",
                         "session_id": thread_id, "rate_limits": observed_rates}
            raise StopIteration

        if thread_id and not req.resume_ref:
            if acquire_lease(store, f"session:codex:{thread_id}", attempt_id) is None:
                early_res = {"ok": False, "attempt_id": attempt_id, "error_kind": "session_busy",
                             "summary": f"session codex:{thread_id} locked by another attempt",
                             "log_path": str(log_path), "served_model": thread_default_model,
                             "served_vendor": canonical_vendor(thread_default_model),
                             "proof": "inferred" if thread_default_model else "absent",
                             "rate_limits": observed_rates}
                raise StopIteration
        store.update_attempt_live(
            attempt_id, phase="thinking", last_event_at=now_ms(), resume_ref=thread_id,
            served=thread_default_model, proof="inferred" if thread_default_model else None,
        )

        turn_params: dict[str, Any] = {"threadId": thread_id, "input": [{"type": "text", "text": req.prompt}]}
        if req.model:
            turn_params["model"] = req.model
        if req.effort:
            turn_params["effort"] = req.effort
        turn_start_id = next_id
        next_id += 1
        _send({"jsonrpc": "2.0", "id": turn_start_id, "method": "turn/start", "params": turn_params})

        interrupt_deadline: float | None = None
        early_notifs: list[tuple[str, dict[str, Any]]] = []
        last_dlg_ts = 0.0
        last_dlg_len = 0

        def _handle_notif(method: str, params: dict[str, Any]) -> None:
            nonlocal turn_done, ok, error_kind, err_msg, turn_served_model, effort_served, usage, anon_seq, last_db_ts, retained_bytes, last_dlg_ts, last_dlg_len
            if not active_turn_id:
                return
            if method == "turn/started":
                t_obj = params.get("turn") if isinstance(params.get("turn"), dict) else params
                ev_tid_started = str(t_obj.get("id") or params.get("turnId") or "") or None
                if ev_tid_started != active_turn_id:
                    return
                tracker.mark_progress()
                store.update_attempt_live(attempt_id, phase="thinking", last_event_at=now_ms())
                return
            ev_turn = params.get("turnId") or (params.get("turn", {}).get("id") if isinstance(params.get("turn"), dict) else None)
            if not ev_turn or str(ev_turn) != active_turn_id:
                return

            if method == "item/started":
                tracker.mark_progress()
                it = params.get("item") if isinstance(params.get("item"), dict) else {}
                tname = str(it.get("type") or "tool")
                if tname not in ("agentMessage", "agent_message", "reasoning"):
                    tracker.mark_tool_start(tname, tool_id=str(it.get("id") or "") or None)
                    store.update_attempt_live(attempt_id, phase="tool", tool=tracker.open_tool, last_event_at=now_ms())
            elif method == "item/completed":
                tracker.mark_progress()
                it = params.get("item") if isinstance(params.get("item"), dict) else {}
                itype = str(it.get("type") or "")
                iid = str(it.get("id") or "")
                if itype in ("agentMessage", "agent_message") and isinstance(it.get("text"), str):
                    if not iid:
                        anon_seq += 1
                        iid = f"_anon_{anon_seq}"
                    if iid not in item_order:
                        item_order.append(iid)
                    txt_val = it["text"]
                    sz = len(txt_val.encode("utf-8", errors="replace"))
                    # Evict oldest retained items so the final agentMessage is always preserved.
                    while item_order and retained_bytes + sz > MAX_RETAINED_BYTES and item_order[0] != iid:
                        old_id = item_order.pop(0)
                        old_c = item_completed.pop(old_id, None)
                        if old_c is not None:
                            retained_bytes = max(0, retained_bytes - len(old_c.encode("utf-8", errors="replace")))
                        old_ds = item_deltas.pop(old_id, None)
                        if old_ds:
                            retained_bytes = max(0, retained_bytes - sum(len(s.encode("utf-8", errors="replace")) for s in old_ds))
                    prev_c = item_completed.pop(iid, None)
                    if prev_c is not None:
                        retained_bytes = max(0, retained_bytes - len(prev_c.encode("utf-8", errors="replace")))
                    prev_ds = item_deltas.pop(iid, None)
                    if prev_ds:
                        retained_bytes = max(0, retained_bytes - sum(len(s.encode("utf-8", errors="replace")) for s in prev_ds))
                    if sz <= MAX_RETAINED_BYTES:
                        item_completed[iid] = txt_val
                        retained_bytes += sz
                    else:
                        keep = txt_val[-MAX_RETAINED_BYTES:]
                        item_completed[iid] = keep
                        retained_bytes += len(keep.encode("utf-8", errors="replace"))
                    now_dlg = time.monotonic()
                    if (now_dlg - last_dlg_ts) >= 5.0 or last_dlg_len == 0:
                        joined_msg = "\n".join(
                            (item_completed[i] if i in item_completed else "".join(item_deltas.get(i, [])))
                            for i in item_order
                        ).strip()
                        if joined_msg:
                            last_dlg_ts = now_dlg
                            last_dlg_len = len(joined_msg)
                            try:
                                store.upsert_attempt_dialogue(task_id, attempt_id, joined_msg)
                            except Exception:
                                pass
                elif itype != "reasoning":
                    tracker.mark_tool_end(tool_id=iid or None, name=itype or None)
                    store.update_attempt_live(attempt_id, phase="tool" if tracker.open_tools else "thinking",
                                              tool=tracker.open_tool, last_event_at=now_ms())
            elif method == "item/agentMessage/delta" and isinstance(params.get("delta"), str):
                tracker.mark_progress()
                iid = str(params.get("itemId") or params.get("item_id") or "_delta_default")
                if iid not in item_order:
                    item_order.append(iid)
                if retained_bytes < MAX_RETAINED_BYTES:
                    d_txt = params["delta"]
                    keep = d_txt[: MAX_RETAINED_BYTES - retained_bytes]
                    retained_bytes += len(keep.encode("utf-8", errors="replace"))
                    item_deltas.setdefault(iid, []).append(keep)
            elif method == "thread/tokenUsage/updated" and isinstance(params.get("tokenUsage"), dict):
                usage = params["tokenUsage"]
            elif method == "turn/completed":
                tracker.mark_progress()
                t_obj = params.get("turn") if isinstance(params.get("turn"), dict) else params
                status = str(t_obj.get("status") or "").strip().lower()
                if isinstance(t_obj.get("model"), str):
                    turn_served_model = t_obj["model"]
                if isinstance(t_obj.get("effort"), str):
                    effort_served = t_obj["effort"]
                if isinstance(t_obj.get("usage"), dict):
                    usage = t_obj["usage"]
                if status in _OK_TERMINAL:
                    ok = error_kind is None
                elif status == "interrupted":
                    error_kind = error_kind or "interrupted_by_operator"
                    ok = False
                elif status == "failed":
                    err_obj = t_obj.get("error")
                    err_msg = str(err_obj.get("message") if isinstance(err_obj, dict) else (err_obj or "failed"))
                    error_kind = error_kind or "provider_error"
                    ok = False
                else:
                    error_kind = error_kind or "unknown_terminal_status"
                    err_msg = f"unexpected turn status: {status!r}"
                    ok = False
                turn_done = True

            if (time.monotonic() - last_db_ts) >= 1.0:
                last_db_ts = time.monotonic()
                store.update_attempt_live(attempt_id, last_event_at=now_ms())

        last_ctrl_poll = 0.0
        eof_seen = False
        while not turn_done and not eof_seen:
            now_m = time.monotonic()
            if (now_m - last_ctrl_poll) >= 0.05:
                last_ctrl_poll = now_m
                _drain_failed_steers()
                for ctrl in store.poll_pending_controls(task_id, attempt_id):
                    cid = int(ctrl["id"])
                    if cid in dispatched_ctrl_ids:
                        continue
                    kind = ctrl["kind"]
                    if kind == "steer":
                        if not turn_started_ack and interrupt_deadline is None:
                            continue
                        if not active_turn_id or interrupt_deadline is not None:
                            dispatched_ctrl_ids.add(cid)
                            store.mark_control(cid, "refused", "no active turn to steer")
                        else:
                            rid = next_id
                            next_id += 1
                            dispatched_ctrl_ids.add(cid)
                            pending_steer_meta[cid] = (str(ctrl.get("sender") or "operator"), str(ctrl["body"]))
                            if _send({
                                "jsonrpc": "2.0", "id": rid, "method": "turn/steer",
                                "params": {"threadId": thread_id, "expectedTurnId": active_turn_id,
                                           "input": [{"type": "text", "text": str(ctrl["body"])}]},
                            }, steer_cid=cid):
                                pending_steer[rid] = cid
                            else:
                                _refuse_and_forward_steer(cid, "stdin closed; forwarded to next-turn mail")
                    elif kind in ("interrupt", "cancel"):
                        dispatched_ctrl_ids.add(cid)
                        store.update_attempt_live(attempt_id, phase="stopping", last_event_at=now_ms())
                        if active_turn_id and thread_id:
                            _send({"jsonrpc": "2.0", "id": next_id, "method": "turn/interrupt",
                                   "params": {"threadId": thread_id, "turnId": active_turn_id}})
                            next_id += 1
                        store.mark_control(cid, "applied", f"{kind} dispatched")
                        error_kind = "cancelled_by_operator" if kind == "cancel" else "interrupted_by_operator"
                        interrupt_deadline = time.monotonic() + 1.5

            if interrupt_deadline is not None and time.monotonic() >= interrupt_deadline:
                break
            timeout_reason = tracker.check()
            if timeout_reason is not None:
                error_kind = timeout_reason
                break

            abort_loop = False
            for batch_i in range(64):
                try:
                    ln = lines_q.get(timeout=0.05) if batch_i == 0 else lines_q.get_nowait()
                except queue.Empty:
                    break
                if ln is None:
                    eof_seen = True
                    break
                if not ln.lstrip().startswith("{"):
                    continue
                try:
                    msg = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and "method" not in msg:
                    rid = msg.get("id")
                    if rid == turn_start_id and isinstance(msg.get("result"), dict):
                        t_obj = msg["result"].get("turn") if isinstance(msg["result"].get("turn"), dict) else msg["result"]
                        active_turn_id = str(t_obj.get("id") or "") or None
                        if not active_turn_id:
                            err_msg = "turn/start response missing turn id"
                            error_kind = "provider_error"
                            abort_loop = True
                            break
                        turn_started_ack = True
                        tracker.mark_progress()
                        if isinstance(t_obj.get("model"), str):
                            turn_served_model = t_obj["model"]
                            if exact_model and req.model and turn_served_model != req.model:
                                error_kind = "first_event_model_mismatch"
                                abort_loop = True
                                break
                        for m0, p0 in early_notifs:
                            _handle_notif(m0, p0)
                            if turn_done:
                                break
                        early_notifs.clear()
                    elif rid in pending_steer:
                        cid = pending_steer.pop(rid)
                        pending_steer_meta.pop(cid, None)
                        if "error" in msg:
                            emsg = str((msg["error"] or {}).get("message") if isinstance(msg["error"], dict) else msg["error"])
                            store.mark_control(cid, "refused", emsg[:200])
                        else:
                            store.mark_control(cid, "joined", "turn/steer accepted")
                    elif rid == turn_start_id and "error" in msg:
                        err_msg = str((msg["error"] or {}).get("message") if isinstance(msg["error"], dict) else msg["error"])
                        error_kind = "provider_error"
                        abort_loop = True
                        break
                    if turn_done:
                        break
                    continue

                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                # Account-level telemetry arrives without a turn ID; capture before thread/turn filters.
                if method == "account/rateLimits/updated":
                    observed_rates.extend(_extract_codex_rate_limits(params))
                    continue
                # Strict thread/turn correlation (Seat 2 High #12)
                ev_tid = params.get("threadId")
                if ev_tid is not None and thread_id and str(ev_tid) != thread_id:
                    continue
                if not turn_started_ack:
                    if len(early_notifs) >= 256:
                        error_kind = error_kind or "early_notif_overflow"
                        err_msg = "early notification buffer exceeded 256 events before turn/start reply"
                        abort_loop = True
                        break
                    early_notifs.append((method, params))
                    continue
                _handle_notif(method, params)
                if turn_done:
                    break
            if abort_loop:
                break

        write_q.put(None)
        if t_in is not None:
            t_in.join(timeout=1.0)
        _drain_failed_steers()
        for cid in list(pending_steer.values()):
            _refuse_and_forward_steer(cid, "turn ended before steer reply; forwarded to next-turn mail")
        pending_steer.clear()
    except StopIteration:
        pass
    except ContainmentUnavailableError as exc:
        error_kind = "containment_unavailable"
        err_msg = str(exc)[:180]
    except Exception as exc:
        error_kind = "spawn_failed"
        err_msg = str(exc)[:180]
    finally:
        stop_reading.set()
        write_q.put(None)
        if t_in is not None:
            t_in.join(timeout=1.0)
        _drain_failed_steers()
        for cid in list(pending_steer.values()):
            _refuse_and_forward_steer(cid, "turn ended before steer reply; forwarded to next-turn mail")
        pending_steer.clear()
        if cp is not None:
            tree_stopped = bool(stop_tree(cp, grace_s=1.0))
            leader_exited = bool(cp.proc.poll() is not None)
            close_job(cp)
            cp = None
        cleanup_verified = None if not cp_spawned else bool(tree_stopped)
        if cp_spawned and not tree_stopped:
            has_excl = bool(
                thread_id or req.resume_ref or req.permission != "read-only"
                or store.query_one("SELECT 1 FROM lease WHERE holder = ?", (int(attempt_id),))
            )
            uncontained_fallback = bool(not tree_contained and leader_exited and not has_excl)
        else:
            uncontained_fallback = False
        cleanup_fatal = bool(cp_spawned and (cleanup_verified is False) and not uncontained_fallback)
        try:
            log_fh.close()
        except OSError:
            pass
        store.expire_attempt_controls(attempt_id, forward_steers_to_mail=True)

    if early_res is not None:
        early_res["spawned"] = cp_spawned
        early_res["cleanup_verified"] = cleanup_verified
        early_res["contained"] = tree_contained if cp_spawned else False
        early_res["uncontained_fallback"] = uncontained_fallback
        if cleanup_fatal:
            early_res["ok"] = False
            early_res["error_kind"] = early_res.get("error_kind") or "cleanup_unverified"
        return early_res
    if cleanup_fatal:
        with store.tx() as conn:
            conn.execute(
                "UPDATE attempt SET resume_ref = COALESCE(?, resume_ref), phase = 'cleanup_unverified', "
                "error = COALESCE(error, 'cleanup_unverified') WHERE id = ?",
                (thread_id, int(attempt_id)),
            )
            if thread_id:
                trow_s = conn.execute("SELECT session_json FROM task WHERE id = ?", (int(task_id),)).fetchone()
                prev_sj = json.loads(trow_s["session_json"]) if (trow_s and trow_s["session_json"]) else {}
                srec = {**prev_sj, "account": req.account_alias, "session_id": thread_id, "cli": "codex"}
                conn.execute("UPDATE task SET session_json = ? WHERE id = ?", (canonical_json(srec), int(task_id)))
        ok = False
        error_kind = error_kind or "cleanup_unverified"
        err_msg = err_msg or "process tree termination unverified; leases pinned indeterminate"
    joined = [item_completed[i] if i in item_completed else "".join(item_deltas.get(i, [])) for i in item_order]
    assistant_prose = "\n".join(s for s in joined if s).strip()
    if assistant_prose:
        try:
            store.upsert_attempt_dialogue(task_id, attempt_id, assistant_prose)
        except Exception:
            pass
    full_text = assistant_prose or err_msg or "\n".join(list(stderr_buf)[-5:])
    exit_code = 0 if ok else 1
    final_model = turn_served_model or thread_default_model
    final_proof = "reported" if turn_served_model else ("inferred" if thread_default_model else "absent")
    return {
        "ok": ok, "attempt_id": attempt_id, "exit_code": exit_code,
        "error_kind": error_kind, "summary": truncate_summary(full_text or (error_kind or "stopped")),
        "full_text": full_text, "served_model": final_model,
        "served_vendor": canonical_vendor(final_model), "proof": final_proof,
        "usage": usage, "log_path": str(log_path), "session_id": thread_id, "effort_served": effort_served,
        "rate_limits": observed_rates, "spawned": cp_spawned, "cleanup_verified": cleanup_verified,
        "contained": (tree_contained if cp_spawned else False), "uncontained_fallback": uncontained_fallback,
    }

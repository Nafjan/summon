"""Fenced resource leases, WIP backpressure counters, and dependency-aware aging queue."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from summon_core.proc import birth_token_pid, is_process_alive, verify_descendants_dead
from summon_core.store import Store, now_ms

DEFAULT_MAX_UNREAD = 10


def max_unread_wip() -> int:
    raw = os.environ.get("SUMMON_MAX_WIP")
    if raw and raw.strip().isdigit():
        return max(1, int(raw.strip()))
    return DEFAULT_MAX_UNREAD
DEFAULT_LEASE_TTL_MS = 10 * 60 * 1000
AGING_STEP_MIN = 15
FAR_FUTURE_MS = 4102444800_000  # 2100-01-01 UTC (indeterminate side-effect lock)


def _supervisor_alive(supervisor: str | None) -> bool:
    spid = birth_token_pid(supervisor)
    return bool(spid and is_process_alive(spid, supervisor))


_UNREC_ERRORS = ("cleanup_unverified", "supervisor_crashed", "orphaned_process")


def _attempt_reconciled_in_events(conn: sqlite3.Connection, task_id: int, attempt_id: int) -> bool:
    rows = conn.execute(
        "SELECT seq, data_json FROM event WHERE task = ? AND kind IN ('attempt.reconciled', 'task.reconciled') ORDER BY seq DESC",
        (int(task_id),),
    ).fetchall()
    if not rows:
        return False
    ev_row = conn.execute(
        "SELECT COALESCE(max(seq), 0) AS s FROM event WHERE task = ? "
        "AND kind IN ('attempt.start', 'attempt.end', 'attempt.reconciled_unknown') "
        "AND CAST(json_extract(data_json, '$.attempt_id') AS INTEGER) = ?",
        (int(task_id), int(attempt_id)),
    ).fetchone()
    att_seq = int(ev_row["s"] if ev_row else 0)
    for r in rows:
        if att_seq > 0 and int(r["seq"]) <= att_seq:
            continue
        try:
            d = json.loads(r["data_json"]) if r["data_json"] else {}
        except ValueError:
            d = {}
        aids = d.get("attempt_ids")
        if isinstance(aids, list) and any(x is not None and int(x) == int(attempt_id) for x in aids):
            return True
        if d.get("attempt_id") is not None and int(d["attempt_id"]) == int(attempt_id):
            return True
    return False


def _is_unreconciled_attempt(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    ph = str(row["phase"] or "")
    err = str(row["error"] or "")
    if ph in ("cleanup_unverified", "uncertain") or (err in _UNREC_ERRORS and ph != "reconciled"):
        return not _attempt_reconciled_in_events(conn, int(row["task"]), int(row["id"]))
    return False


def unreconciled_resource_blocker(
    conn: sqlite3.Connection, resource: str, *, exclude_attempt_id: int | None = None,
) -> str | None:
    """Block conflicting session/worktree claims while an earlier attempt remains unreconciled."""
    if not resource or not (resource.startswith("session:") or resource.startswith("worktree:")):
        return None
    rows = conn.execute(
        """SELECT a.id, a.task, a.phase, a.error, a.resume_ref, ac.cli, t.worktree, t.session_json, t.spec_json
           FROM attempt a JOIN task t ON t.id = a.task LEFT JOIN account ac ON ac.alias = a.account
           WHERE a.phase IN ('cleanup_unverified', 'uncertain')
              OR (a.error IN ('cleanup_unverified', 'supervisor_crashed', 'orphaned_process') AND COALESCE(a.phase, '') <> 'reconciled')
           ORDER BY a.id DESC""",
    ).fetchall()
    if not rows:
        return None
    is_sess = resource.startswith("session:")
    if is_sess:
        parts = resource.split(":", 2)
        if len(parts) < 3:
            return None
        tgt_cli, tgt_sid = parts[1], parts[2]
    else:
        tgt_wt = os.path.normcase(str(Path(resource[len("worktree:"):]).resolve()))
    for r in rows:
        aid = int(r["id"])
        if (exclude_attempt_id is not None and aid == int(exclude_attempt_id)) or _attempt_reconciled_in_events(conn, int(r["task"]), aid):
            continue
        try:
            spec = json.loads(r["spec_json"]) if r["spec_json"] else {}
        except ValueError:
            spec = {}
        try:
            sess = json.loads(r["session_json"]) if r["session_json"] else {}
        except ValueError:
            sess = {}
        if is_sess:
            r_cli = str(r["cli"] or sess.get("cli") or spec.get("cli") or "")
            if r_cli == tgt_cli and tgt_sid in (r["resume_ref"], sess.get("session_id"), spec.get("resume_ref")):
                return f"conflicting unreconciled attempt#{aid} on {resource} (reconcile t-{int(r['task'])} first)"
        else:
            cands = [r["worktree"]] + ([spec.get("cwd")] if spec.get("write") else [])
            for cpath in cands:
                if cpath and os.path.normcase(str(Path(str(cpath)).resolve())) == tgt_wt:
                    return f"conflicting unreconciled attempt#{aid} on {resource} (reconcile t-{int(r['task'])} first)"
    return None


def acquire_lease(
    store: Store,
    resource: str,
    attempt_id: int,
    *,
    ttl_ms: int = DEFAULT_LEASE_TTL_MS,
    indeterminate: bool = False,
    conn: sqlite3.Connection | None = None,
) -> int | None:
    """Acquire an exclusive fenced lease; never reclaims live or indeterminate locks."""
    def _do(c: sqlite3.Connection) -> int | None:
        if unreconciled_resource_blocker(c, resource, exclude_attempt_id=int(attempt_id)) is not None:
            return None
        ts = now_ms()
        row = c.execute(
            """SELECT l.holder, l.fence, l.expires, l.indeterminate,
                      a.id, a.task, a.phase, a.error,
                      a.pid, a.birth, a.supervisor, a.ended, a.scope_unit, a.launch_state,
                      t.state AS task_state, t.spec_json
               FROM lease l
               LEFT JOIN attempt a ON a.id = l.holder
               LEFT JOIN task t ON t.id = a.task
               WHERE l.resource = ?""",
            (resource,),
        ).fetchone()
        if row is not None and int(row["indeterminate"]) == 1:
            return None
        if row is not None and int(row["holder"]) != int(attempt_id):
            if row["id"] is not None and _is_unreconciled_attempt(c, row):
                return None
            if int(row["indeterminate"]) == 1 or int(row["expires"]) > ts:
                return None
            if _supervisor_alive(row["supervisor"]):
                return None
            if row["task_state"] == "unknown" and row["spec_json"]:
                if json.loads(row["spec_json"]).get("side_effects"):
                    return None
            if is_process_alive(row["pid"], row["birth"]):
                return None
            if (row["ended"] is None or row["task_state"] == "unknown") and (row["launch_state"] == "spawning" or row["pid"] or row["scope_unit"]):
                if not row["pid"] or not verify_descendants_dead(row["pid"], row["birth"], scope_unit=row["scope_unit"]):
                    return None
        fence = store.next_fence("lease.acquire", {"resource": resource, "attempt": attempt_id}, conn=c)
        exp_ms = FAR_FUTURE_MS if indeterminate else (ts + max(1000, int(ttl_ms)))
        ind_flag = 1 if indeterminate else 0
        c.execute(
            """INSERT INTO lease(resource, holder, fence, expires, indeterminate)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(resource) DO UPDATE SET
                 holder=excluded.holder, fence=excluded.fence,
                 expires=excluded.expires, indeterminate=excluded.indeterminate""",
            (resource, int(attempt_id), fence, exp_ms, ind_flag),
        )
        return fence

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def renew_lease(
    store: Store, resource: str, attempt_id: int, fence: int,
    *, ttl_ms: int = DEFAULT_LEASE_TTL_MS,
) -> bool:
    """Renew only if caller holds exact matching non-expired fencing token (clock sampled in-tx)."""
    with store.tx() as conn:
        ts = now_ms()
        cur = conn.execute(
            """UPDATE lease SET expires = ?
               WHERE resource = ? AND holder = ? AND fence = ? AND expires > ? AND indeterminate = 0""",
            (ts + max(1000, int(ttl_ms)), resource, int(attempt_id), int(fence), ts),
        )
        return cur.rowcount == 1


def release_leases(
    store: Store, attempt_id: int, *,
    resource: str | None = None, fence: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    def _do(c: sqlite3.Connection) -> int:
        if resource is not None and fence is not None:
            cur = c.execute(
                "DELETE FROM lease WHERE resource = ? AND holder = ? AND fence = ? AND indeterminate = 0",
                (resource, int(attempt_id), int(fence)),
            )
        else:
            cur = c.execute("DELETE FROM lease WHERE holder = ? AND indeterminate = 0", (int(attempt_id),))
        return int(cur.rowcount)

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def reconcile_expired_leases(store: Store) -> dict[str, list[int]]:
    """Mark expired dead-owner leases unknown; pin indeterminate side-effect leases."""
    ts = now_ms()
    held_unknown: list[int] = []
    released: list[int] = []
    with store.tx() as conn:
        rows = conn.execute(
            """SELECT DISTINCT l.resource, l.holder, a.task, a.pid, a.birth, a.supervisor,
                      a.ended, a.scope_unit, a.launch_state, t.state AS task_state, t.spec_json
               FROM lease l
               JOIN attempt a ON a.id = l.holder
               JOIN task t ON t.id = a.task
               WHERE l.expires <= ? AND l.indeterminate = 0""",
            (ts,),
        ).fetchall()
        seen_pinned: set[int] = set()
        for r in rows:
            if int(r["holder"]) in seen_pinned:
                continue
            spec = json.loads(r["spec_json"])
            if r["ended"] is not None:
                if _supervisor_alive(r["supervisor"]):
                    continue
                unverified_tree = r["task_state"] == "unknown" and (
                    spec.get("side_effects")
                    or (r["launch_state"] == "spawning" and not r["pid"])
                    or ((r["pid"] or r["scope_unit"]) and not verify_descendants_dead(r["pid"], r["birth"], scope_unit=r["scope_unit"]))
                )
                if unverified_tree:
                    conn.execute(
                        "UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?",
                        (FAR_FUTURE_MS, r["holder"]),
                    )
                    seen_pinned.add(int(r["holder"]))
                    store.append_event("lease.indeterminate", {"resource": r["resource"], "attempt": int(r["holder"])},
                                       task_id=int(r["task"]), conn=conn)
                    held_unknown.append(int(r["task"]))
                    continue
                conn.execute("DELETE FROM lease WHERE resource = ? AND holder = ?", (r["resource"], r["holder"]))
                store.append_event("lease.released", {"resource": r["resource"], "attempt": int(r["holder"])},
                                   task_id=int(r["task"]), conn=conn)
                released.append(int(r["holder"]))
                continue
            sup_alive = _supervisor_alive(r["supervisor"])
            if sup_alive or is_process_alive(r["pid"], r["birth"]):
                continue
            if not r["pid"]:
                tree_dead = (r["launch_state"] != "spawning") and (not r["scope_unit"])
            else:
                tree_dead = verify_descendants_dead(r["pid"], r["birth"], scope_unit=r["scope_unit"])
            if spec.get("side_effects") or not tree_dead:
                conn.execute(
                    "UPDATE lease SET indeterminate = 1, expires = ? WHERE holder = ?",
                    (FAR_FUTURE_MS, r["holder"]),
                )
                seen_pinned.add(int(r["holder"]))
                if not tree_dead:
                    conn.execute("UPDATE attempt SET ended = ?, error = 'orphaned_process' WHERE id = ? AND ended IS NULL", (ts, r["holder"]))
                conn.execute(
                    "UPDATE task SET state = 'unknown', reason = ? WHERE id = ?",
                    ("lease expired; side effect indeterminate" if spec.get("side_effects") else "orphaned descendant termination unverified", r["task"]),
                )
                store.append_event("lease.indeterminate", {"resource": r["resource"], "attempt": int(r["holder"])},
                                   task_id=int(r["task"]), conn=conn)
                held_unknown.append(int(r["task"]))
            else:
                conn.execute("DELETE FROM lease WHERE resource = ? AND holder = ?", (r["resource"], r["holder"]))
                conn.execute("UPDATE attempt SET ended = ?, error = 'orphaned_process' WHERE id = ?", (ts, r["holder"]))
                conn.execute("UPDATE task SET state = 'unknown', reason = 'supervisor lost live process' WHERE id = ?", (r["task"],))
                store.append_event("lease.orphaned", {"resource": r["resource"], "attempt": int(r["holder"])},
                                   task_id=int(r["task"]), conn=conn)
                released.append(int(r["holder"]))
    return {"held_unknown": held_unknown, "released": released}


def wip_counts(store: Store) -> dict[str, int]:
    """Unread+reserved maker count (excludes read-only Q&A marked done)."""
    ts = now_ms()
    unread_row = store.query_one(
        "SELECT COUNT(*) AS cnt, MIN(created) AS oldest FROM task WHERE state IN ('ready', 'unverified')"
    )
    running_makers = store.query_one(
        """SELECT COUNT(*) AS cnt FROM task
           WHERE state = 'running'
             AND COALESCE(json_extract(spec_json, '$.role'), 'maker') NOT IN ('review', 'merge', 'synth')"""
    )
    oldest = unread_row["oldest"] if unread_row and unread_row["oldest"] is not None else None
    unread = int(unread_row["cnt"] if unread_row else 0)
    reserved = int(running_makers["cnt"] if running_makers else 0)
    return {
        "unread": unread,
        "reserved_makers": reserved,
        "unread_and_reserved": unread + reserved,
        "oldest_unread_min": int((ts - int(oldest)) / 60000) if oldest is not None else 0,
    }


def effective_priority(base_priority: int, created_ms: int, *, now: int | None = None) -> int:
    ts = now_ms() if now is None else now
    wait_min = max(0, (ts - int(created_ms)) // 60000)
    return int(base_priority) + (wait_min // AGING_STEP_MIN)


def pick_next_queued(store: Store, *, dispatch_index: int = 0) -> list[dict[str, Any]]:
    """Order eligible queued tasks (deps satisfied!) with aging, 4th-slot fairness, and bulk dep lookup."""
    ts = now_ms()
    rows = store.query("SELECT * FROM task WHERE state = 'queued' ORDER BY created ASC")
    if not rows:
        return []
    dep_rows = store.query(
        """SELECT a.task, a.predecessor, t.state AS pred_state
           FROM task_after a
           JOIN task q ON q.id = a.task AND q.state = 'queued'
           LEFT JOIN task t ON t.id = a.predecessor"""
    )
    deps_by_task: dict[int, list[tuple[int, str | None]]] = {}
    for dr in dep_rows:
        deps_by_task.setdefault(int(dr["task"]), []).append((int(dr["predecessor"]), dr["pred_state"]))

    eligible: list[dict[str, Any]] = []
    for r in rows:
        tid = int(r["id"])
        deps = deps_by_task.get(tid, [])
        if any(st_p not in ("ready", "done", "unverified") for _, st_p in deps):
            continue
        spec = json.loads(r["spec_json"])
        # Only allow 'unverified' predecessors for advisory synthesis/review tasks
        if any(st_p == "unverified" for _, st_p in deps) and spec.get("role") not in ("synth", "review"):
            continue
        d_item = dict(r)
        d_item["spec"] = spec
        d_item["after"] = [pid for pid, _ in deps]
        d_item["effective_priority"] = effective_priority(d_item["priority"], d_item["created"], now=ts)
        eligible.append(d_item)

    if dispatch_index > 0 and dispatch_index % 4 == 3:
        ordinary = [x for x in eligible if x["priority"] <= 0]
        if ordinary:
            ordinary.sort(key=lambda x: (x["created"], x["id"]))
            rest = [x for x in eligible if x["id"] != ordinary[0]["id"]]
            rest.sort(key=lambda x: (-x["effective_priority"], x["created"], x["id"]))
            return [ordinary[0], *rest]
    eligible.sort(key=lambda x: (-x["effective_priority"], x["created"], x["id"]))
    return eligible

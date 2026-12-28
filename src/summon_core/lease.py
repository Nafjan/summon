"""Fenced resource leases, WIP backpressure counters, and aging priority queue."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from summon_core.proc import is_process_alive
from summon_core.store import Store, now_ms

DEFAULT_MAX_UNREAD = 10
DEFAULT_LEASE_TTL_MS = 10 * 60 * 1000
AGING_STEP_MIN = 15


def acquire_lease(
    store: Store,
    resource: str,
    attempt_id: int,
    *,
    ttl_ms: int = DEFAULT_LEASE_TTL_MS,
    conn: sqlite3.Connection | None = None,
) -> int | None:
    """Acquire an exclusive fenced lease or return None if currently held."""
    def _do(c: sqlite3.Connection) -> int | None:
        ts = now_ms()
        row = c.execute(
            "SELECT holder, fence, expires FROM lease WHERE resource = ?", (resource,)
        ).fetchone()
        if row is not None and int(row["expires"]) > ts and int(row["holder"]) != int(attempt_id):
            return None
        fence = store.next_fence("lease.acquire", {"resource": resource, "attempt": attempt_id}, conn=c)
        c.execute(
            """INSERT INTO lease(resource, holder, fence, expires)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(resource) DO UPDATE SET
                 holder=excluded.holder, fence=excluded.fence, expires=excluded.expires""",
            (resource, int(attempt_id), fence, ts + max(1000, int(ttl_ms))),
        )
        return fence

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def renew_lease(
    store: Store,
    resource: str,
    attempt_id: int,
    fence: int,
    *,
    ttl_ms: int = DEFAULT_LEASE_TTL_MS,
) -> bool:
    """Renew only if caller still holds the exact matching fencing token."""
    with store.tx() as conn:
        cur = conn.execute(
            "UPDATE lease SET expires = ? WHERE resource = ? AND holder = ? AND fence = ?",
            (now_ms() + max(1000, int(ttl_ms)), resource, int(attempt_id), int(fence)),
        )
        return cur.rowcount == 1


def release_leases(store: Store, attempt_id: int, *, conn: sqlite3.Connection | None = None) -> int:
    def _do(c: sqlite3.Connection) -> int:
        cur = c.execute("DELETE FROM lease WHERE holder = ?", (int(attempt_id),))
        return int(cur.rowcount)

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def reconcile_expired_leases(store: Store) -> dict[str, list[int]]:
    """Mark attempts with dead processes as unknown (retaining lease for side effects)."""
    ts = now_ms()
    held_unknown: list[int] = []
    released: list[int] = []
    with store.tx() as conn:
        rows = conn.execute(
            """SELECT DISTINCT l.resource, l.holder, a.task, a.pid, a.birth, a.ended, t.spec_json
               FROM lease l
               JOIN attempt a ON a.id = l.holder
               JOIN task t ON t.id = a.task
               WHERE l.expires <= ?""",
            (ts,),
        ).fetchall()
        for r in rows:
            if r["ended"] is not None:
                conn.execute("DELETE FROM lease WHERE resource = ? AND holder = ?", (r["resource"], r["holder"]))
                released.append(int(r["holder"]))
                continue
            if is_process_alive(r["pid"], r["birth"]):
                continue
            spec = json.loads(r["spec_json"])
            if spec.get("side_effects"):
                conn.execute(
                    "UPDATE task SET state = 'unknown', reason = 'lease expired; side effect indeterminate' WHERE id = ?",
                    (r["task"],),
                )
                held_unknown.append(int(r["task"]))
            else:
                conn.execute("DELETE FROM lease WHERE resource = ? AND holder = ?", (r["resource"], r["holder"]))
                conn.execute("UPDATE attempt SET ended = ?, error = 'orphaned_process' WHERE id = ?", (ts, r["holder"]))
                conn.execute("UPDATE task SET state = 'unknown', reason = 'supervisor lost live process' WHERE id = ?", (r["task"],))
                released.append(int(r["holder"]))
    return {"held_unknown": held_unknown, "released": released}


def wip_counts(store: Store) -> dict[str, int]:
    """Return unread+reserved maker count, integration WIP, and oldest unread age."""
    ts = now_ms()
    unread_row = store.query_one(
        """SELECT COUNT(*) AS cnt, MIN(created) AS oldest
           FROM task WHERE state IN ('ready', 'unverified')"""
    )
    running_makers = store.query_one(
        """SELECT COUNT(*) AS cnt FROM task
           WHERE state = 'running' AND json_extract(spec_json, '$.role') IS NOT 'review'
             AND json_extract(spec_json, '$.role') IS NOT 'merge'"""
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
    """Priority with waiting-time aging (+1 per 15 min) to prevent starvation."""
    ts = now_ms() if now is None else now
    wait_min = max(0, (ts - int(created_ms)) // 60000)
    return int(base_priority) + (wait_min // AGING_STEP_MIN)


def pick_next_queued(store: Store, *, dispatch_index: int = 0) -> list[dict[str, Any]]:
    """Order queued tasks with aging; every 4th slot favors oldest ordinary job (priority <= 0)."""
    ts = now_ms()
    rows = store.query("SELECT * FROM task WHERE state = 'queued' ORDER BY created ASC")
    items = []
    for r in rows:
        d = dict(r)
        d["spec"] = json.loads(d.pop("spec_json"))
        d["effective_priority"] = effective_priority(d["priority"], d["created"], now=ts)
        items.append(d)
    if dispatch_index > 0 and dispatch_index % 4 == 3:
        ordinary = [x for x in items if x["priority"] <= 0]
        if ordinary:
            ordinary.sort(key=lambda x: (x["created"], x["id"]))
            rest = [x for x in items if x["id"] != ordinary[0]["id"]]
            rest.sort(key=lambda x: (-x["effective_priority"], x["created"], x["id"]))
            return [ordinary[0], *rest]
    items.sort(key=lambda x: (-x["effective_priority"], x["created"], x["id"]))
    return items

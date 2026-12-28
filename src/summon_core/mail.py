"""Durable single-recipient mail with distinct delivered/ack/cancelled states."""

from __future__ import annotations

from typing import Any

from summon_core.store import MAX_MESSAGE_CHARS, Store, now_ms


def send_message(
    store: Store,
    sender: str,
    recipient_task: int,
    body: str,
    *,
    due: int | None = None,
) -> int:
    """Queue one addressed order/note (1 recipient, <= 500 chars)."""
    text = body.strip()
    if not text:
        raise ValueError("message body must be non-empty")
    if len(text) > MAX_MESSAGE_CHARS:
        raise ValueError(f"message body exceeds {MAX_MESSAGE_CHARS} chars")
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO message(sender, recipient, body, sent, due)
               VALUES (?, ?, ?, ?, ?)""",
            (sender.strip() or "operator", int(recipient_task), text, now_ms(), due),
        )
        mid = int(cur.lastrowid)
        store.append_event(
            "mail.sent",
            {"msg_id": mid, "sender": sender, "recipient": int(recipient_task)},
            task_id=int(recipient_task),
            conn=conn,
        )
        return mid


def pull_unread(store: Store, recipient_task: int) -> list[dict[str, Any]]:
    """Push only this recipient's uncancelled unread messages and record delivery."""
    ts = now_ms()
    with store.tx() as conn:
        rows = conn.execute(
            """SELECT id, sender, body, sent, due, delivered
               FROM message
               WHERE recipient = ? AND ack IS NULL AND cancelled IS NULL
               ORDER BY id""",
            (int(recipient_task),),
        ).fetchall()
        msgs: list[dict[str, Any]] = []
        for r in rows:
            if r["delivered"] is None:
                conn.execute("UPDATE message SET delivered = ? WHERE id = ?", (ts, r["id"]))
            msgs.append({
                "id": int(r["id"]),
                "sender": r["sender"],
                "body": r["body"],
                "sent": int(r["sent"]),
                "due": r["due"],
                "delivered": int(r["delivered"] or ts),
            })
        if msgs:
            store.append_event(
                "mail.delivered",
                {"msg_ids": [m["id"] for m in msgs]},
                task_id=int(recipient_task),
                conn=conn,
            )
        return msgs


def ack_message(store: Store, msg_id: int) -> bool:
    """Explicitly acknowledge a delivered message (never implies task completion)."""
    with store.tx() as conn:
        row = conn.execute("SELECT recipient, delivered, cancelled FROM message WHERE id = ?", (int(msg_id),)).fetchone()
        if not row or row["cancelled"] is not None or row["delivered"] is None:
            return False
        conn.execute("UPDATE message SET ack = ? WHERE id = ?", (now_ms(), int(msg_id)))
        store.append_event("mail.ack", {"msg_id": int(msg_id)}, task_id=int(row["recipient"]), conn=conn)
        return True


def cancel_message(store: Store, msg_id: int) -> bool:
    """Cancel an order so it is never redelivered after restart/compaction."""
    with store.tx() as conn:
        row = conn.execute("SELECT recipient, cancelled FROM message WHERE id = ?", (int(msg_id),)).fetchone()
        if not row or row["cancelled"] is not None:
            return False
        conn.execute("UPDATE message SET cancelled = ? WHERE id = ?", (now_ms(), int(msg_id)))
        store.append_event("mail.cancel", {"msg_id": int(msg_id)}, task_id=int(row["recipient"]), conn=conn)
        return True


def list_unread(store: Store, recipient_task: int | None = None) -> list[dict[str, Any]]:
    if recipient_task is None:
        rows = store.query(
            """SELECT id, sender, recipient, body, sent, due, delivered
               FROM message WHERE ack IS NULL AND cancelled IS NULL ORDER BY id"""
        )
    else:
        rows = store.query(
            """SELECT id, sender, recipient, body, sent, due, delivered
               FROM message WHERE recipient = ? AND ack IS NULL AND cancelled IS NULL ORDER BY id""",
            (int(recipient_task),),
        )
    return [dict(r) for r in rows]

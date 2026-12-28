"""Authoritative SQLite WAL store, views, checkpoints, and atomic exports."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

TASK_STATES = (
    "queued", "running", "held", "failed",
    "unverified", "ready", "done", "cancelled", "unknown",
)
MAX_NOTE_CHARS = 2000
MAX_CHECKPOINT_BYTES = 8000
MAX_MESSAGE_CHARS = 500
WAL_RESET_SAFE_VERSION = (3, 51, 3)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS account(
  alias TEXT PRIMARY KEY NOT NULL,
  cli TEXT NOT NULL,
  profile TEXT NOT NULL UNIQUE,
  slots INTEGER NOT NULL DEFAULT 2 CHECK(slots > 0),
  auth TEXT NOT NULL DEFAULT 'unknown',
  auth_expires_ms INTEGER,
  quota_json TEXT NOT NULL DEFAULT '[]',
  policy_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS task(
  id INTEGER PRIMARY KEY,
  parent INTEGER REFERENCES task(id),
  state TEXT NOT NULL DEFAULT 'queued'
    CHECK(state IN ('queued','running','held','failed',
                    'unverified','ready','done','cancelled','unknown')),
  spec_json TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL,
  due INTEGER,
  head TEXT,
  reason TEXT,
  note TEXT NOT NULL DEFAULT '' CHECK(length(note) <= 2000)
);

CREATE TABLE IF NOT EXISTS task_after(
  task INTEGER NOT NULL REFERENCES task(id),
  predecessor INTEGER NOT NULL REFERENCES task(id),
  PRIMARY KEY(task, predecessor),
  CHECK(task <> predecessor)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_task_queue ON task(state, priority, created);
CREATE INDEX IF NOT EXISTS idx_task_parent ON task(parent);
CREATE INDEX IF NOT EXISTS idx_task_after_pred ON task_after(predecessor);

CREATE TABLE IF NOT EXISTS attempt(
  id INTEGER PRIMARY KEY,
  task INTEGER NOT NULL REFERENCES task(id),
  account TEXT NOT NULL REFERENCES account(alias),
  asked TEXT,
  served TEXT,
  vendor TEXT,
  proof TEXT NOT NULL DEFAULT 'absent'
    CHECK(proof IN ('reported','inferred','absent')),
  base TEXT,
  head TEXT,
  resume_ref TEXT,
  pid INTEGER,
  birth TEXT,
  supervisor TEXT,
  started INTEGER NOT NULL,
  ended INTEGER,
  error TEXT,
  result_json TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_attempt_live ON attempt(task) WHERE ended IS NULL;
CREATE INDEX IF NOT EXISTS idx_attempt_task ON attempt(task, id);

CREATE TABLE IF NOT EXISTS message(
  id INTEGER PRIMARY KEY,
  sender TEXT NOT NULL,
  recipient INTEGER NOT NULL REFERENCES task(id),
  body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 500),
  sent INTEGER NOT NULL,
  due INTEGER,
  delivered INTEGER,
  ack INTEGER,
  cancelled INTEGER,
  CHECK(ack IS NULL OR delivered IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_message_inbox ON message(recipient, id)
  WHERE ack IS NULL AND cancelled IS NULL;

CREATE TABLE IF NOT EXISTS lease(
  resource TEXT PRIMARY KEY NOT NULL,
  holder INTEGER NOT NULL REFERENCES attempt(id),
  fence INTEGER NOT NULL,
  expires INTEGER NOT NULL,
  indeterminate INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_lease_expiry ON lease(expires);

CREATE TABLE IF NOT EXISTS gate_receipt(
  id INTEGER PRIMARY KEY,
  attempt INTEGER NOT NULL REFERENCES attempt(id),
  stage TEXT NOT NULL,
  sha TEXT NOT NULL,
  argv_json TEXT NOT NULL,
  exit_code INTEGER NOT NULL,
  log_sha256 TEXT NOT NULL,
  at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gate_attempt ON gate_receipt(attempt, stage, id);

CREATE TABLE IF NOT EXISTS claim(
  id INTEGER PRIMARY KEY,
  receipt INTEGER NOT NULL REFERENCES gate_receipt(id),
  sentence TEXT NOT NULL,
  scope_json TEXT NOT NULL,
  evidence_ref TEXT NOT NULL,
  evidence_sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hold(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('quota_brake','safety_hold','cooldown')),
  target TEXT NOT NULL,
  reason TEXT NOT NULL,
  until_ms INTEGER,
  substitute_route TEXT,
  owner TEXT,
  review_at INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  created INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS event(
  seq INTEGER PRIMARY KEY,
  at INTEGER NOT NULL,
  task INTEGER REFERENCES task(id),
  kind TEXT NOT NULL,
  data_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_task ON event(task, seq);

CREATE TRIGGER IF NOT EXISTS trg_event_no_update BEFORE UPDATE ON event
  BEGIN SELECT RAISE(ABORT, 'event table is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_event_no_delete BEFORE DELETE ON event
  BEGIN SELECT RAISE(ABORT, 'event table is append-only'); END;

CREATE VIEW IF NOT EXISTS claim_status AS
  SELECT c.id, c.receipt, c.sentence, c.scope_json, c.evidence_ref, c.evidence_sha256,
         r.sha AS receipt_sha, r.exit_code, r.log_sha256, r.stage AS receipt_stage,
         t.id AS task_id, t.head AS task_head,
         COALESCE(
           r.stage = 'head_green'
           AND r.exit_code = 0
           AND r.sha = t.head
           AND a.ended IS NOT NULL
           AND a.error IS NULL
           AND a.head = t.head
           AND t.state IN ('ready', 'done')
           AND a.id = (SELECT max(id) FROM attempt WHERE task = t.id)
           AND r.id = (SELECT max(id) FROM gate_receipt WHERE attempt = a.id AND stage = 'head_green')
           AND c.evidence_sha256 = summon_claim_digest(
                 c.evidence_ref, c.sentence, c.scope_json, r.id, r.log_sha256
               ),
           0
         ) AS valid
  FROM claim c
  JOIN gate_receipt r ON r.id = c.receipt
  JOIN attempt a ON a.id = r.attempt
  JOIN task t ON t.id = a.task;

CREATE VIEW IF NOT EXISTS checkpoint AS
  SELECT t.*,
         (SELECT max(id) FROM message WHERE recipient = t.id AND ack IS NOT NULL) AS last_ack,
         (SELECT max(seq) FROM event) AS revision
  FROM task t;
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_sqlite_version(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for tok in raw.split(".")[:3]:
        digits = "".join(ch for ch in tok if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def wal_reset_safe() -> bool:
    return parse_sqlite_version(sqlite3.sqlite_version) >= WAL_RESET_SAFE_VERSION


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def compute_claim_digest(
    evidence_ref: str,
    sentence: str,
    scope_json: str,
    receipt_id: int,
    log_sha256: str,
    allowed_roots: tuple[Path, ...],
) -> str | None:
    try:
        target = Path(evidence_ref).resolve(strict=True)
    except OSError:
        return None
    if not target.is_file():
        return None
    if allowed_roots:
        resolved_roots = []
        for root in allowed_roots:
            try:
                resolved_roots.append(root.resolve())
            except OSError:
                continue
        if not any(target == r or r in target.parents for r in resolved_roots):
            return None
    artifact_sha = sha256_file(target)
    if artifact_sha is None:
        return None
    payload = canonical_json([artifact_sha, sentence, scope_json, int(receipt_id), log_sha256])
    return sha256_bytes(payload.encode("utf-8"))


def atomic_write_text(path: Path, text: str, *, retries: int = 5) -> None:
    """Thread-safe atomic replace with bounded Windows sharing-violation retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    tmp = path.with_name(f".{path.name}.{tag}.tmp")
    data = text.encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        delay = 0.02
        last_err: Exception | None = None
        for _ in range(max(1, retries)):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(delay)
                delay = min(0.25, delay * 2)
        if last_err is not None:
            raise last_err
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class Store:
    """Single-file SQLite store backing all Summon v4 runtime primitives."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        allowed_evidence_roots: tuple[Path | str, ...] = (),
        read_only: bool = False,
    ) -> None:
        self.read_only = read_only
        self.evidence_roots = tuple(Path(r) for r in allowed_evidence_roots)
        self.sqlite_version = sqlite3.sqlite_version
        self.wal_reset_safe = wal_reset_safe()
        if str(db_path) == ":memory:":
            self.path = Path(":memory:")
            self._conn = sqlite3.connect(":memory:", timeout=5.0, isolation_level=None, check_same_thread=False)
        else:
            self.path = Path(db_path).expanduser().resolve()
            if read_only:
                uri = self.path.as_uri() + "?mode=ro"
                self._conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None, check_same_thread=False)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("summon_claim_digest", 5, self._sql_claim_digest)
        if not read_only:
            self._init_pragmas_and_schema()

    def _sql_claim_digest(
        self, evidence_ref: str, sentence: str, scope_json: str, receipt_id: int, log_sha256: str,
    ) -> str | None:
        return compute_claim_digest(
            evidence_ref, sentence, scope_json, receipt_id, log_sha256, self.evidence_roots
        )

    def _init_pragmas_and_schema(self) -> None:
        cur = self._conn.cursor()
        if str(self.path) != ":memory:":
            # Honor explicit journal mode override; default WAL on >=3.51.3 or DELETE on older builds
            mode = os.environ.get("SUMMON_JOURNAL_MODE")
            if not mode:
                mode = "WAL" if self.wal_reset_safe else "DELETE"
            cur.execute(f"PRAGMA journal_mode={mode}")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA recursive_triggers=ON")
        cur.execute("PRAGMA synchronous=FULL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.executescript(SCHEMA_SQL)
        self._migrate(cur)

    def _migrate(self, cur: sqlite3.Cursor) -> None:
        """Idempotently migrate existing v4 alpha SQLite tables & refresh views."""
        alters = [
            ("account", "auth_expires_ms", "ALTER TABLE account ADD COLUMN auth_expires_ms INTEGER"),
            ("attempt", "supervisor", "ALTER TABLE attempt ADD COLUMN supervisor TEXT"),
            ("lease", "indeterminate", "ALTER TABLE lease ADD COLUMN indeterminate INTEGER NOT NULL DEFAULT 0"),
        ]
        for table, col, ddl in alters:
            cols = {r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                cur.execute(ddl)
        cur.execute("DROP VIEW IF EXISTS claim_status")
        cur.executescript(
            """CREATE VIEW claim_status AS
               SELECT c.id, c.receipt, c.sentence, c.scope_json, c.evidence_ref, c.evidence_sha256,
                      r.sha AS receipt_sha, r.exit_code, r.log_sha256, r.stage AS receipt_stage,
                      t.id AS task_id, t.head AS task_head,
                      COALESCE(
                        r.stage = 'head_green'
                        AND r.exit_code = 0
                        AND r.sha = t.head
                        AND a.ended IS NOT NULL
                        AND a.error IS NULL
                        AND a.head = t.head
                        AND t.state IN ('ready', 'done')
                        AND a.id = (SELECT max(id) FROM attempt WHERE task = t.id)
                        AND r.id = (SELECT max(id) FROM gate_receipt WHERE attempt = a.id AND stage = 'head_green')
                        AND c.evidence_sha256 = summon_claim_digest(
                              c.evidence_ref, c.sentence, c.scope_json, r.id, r.log_sha256
                            ),
                        0
                      ) AS valid
               FROM claim c
               JOIN gate_receipt r ON r.id = c.receipt
               JOIN attempt a ON a.id = r.attempt
               JOIN task t ON t.id = a.task;"""
        )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self._conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self._conn.execute(sql, params).fetchone()

    def append_event(
        self, kind: str, data: dict[str, Any], *, task_id: int | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        c = conn or self._conn
        cur = c.execute(
            "INSERT INTO event(at, task, kind, data_json) VALUES (?, ?, ?, ?)",
            (now_ms(), task_id, kind, canonical_json(data)),
        )
        return int(cur.lastrowid)

    def next_fence(self, kind: str, data: dict[str, Any], *, task_id: int | None = None,
                   conn: sqlite3.Connection | None = None) -> int:
        return self.append_event(kind, data, task_id=task_id, conn=conn)

    def upsert_account(
        self, alias: str, cli: str, profile: str, *, slots: int = 2, auth: str = "unknown",
        auth_expires_ms: int | None = None, quota: list[dict[str, Any]] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO account(alias, cli, profile, slots, auth, auth_expires_ms, quota_json, policy_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(alias) DO UPDATE SET
                     cli=excluded.cli, profile=excluded.profile, slots=excluded.slots,
                     auth=excluded.auth, auth_expires_ms=excluded.auth_expires_ms,
                     quota_json=excluded.quota_json, policy_json=excluded.policy_json""",
                (
                    alias, cli, profile, max(1, int(slots)), auth, auth_expires_ms,
                    canonical_json(quota or []), canonical_json(policy or {}),
                ),
            )
            self.append_event("account.upsert", {"alias": alias, "cli": cli}, conn=conn)

    def list_accounts(self) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM account ORDER BY alias")
        return [
            {
                "alias": r["alias"], "cli": r["cli"], "profile": r["profile"],
                "slots": r["slots"], "auth": r["auth"], "auth_expires_ms": r["auth_expires_ms"],
                "quota": json.loads(r["quota_json"]), "policy": json.loads(r["policy_json"]),
            }
            for r in rows
        ]

    def _has_path_after(self, conn: sqlite3.Connection, start: int, target: int) -> bool:
        seen: set[int] = set()
        stack = [start]
        while stack:
            node = stack.pop()
            if node == target:
                return True
            if node in seen:
                continue
            seen.add(node)
            rows = conn.execute("SELECT predecessor FROM task_after WHERE task = ?", (node,)).fetchall()
            stack.extend(int(r["predecessor"]) for r in rows)
        return False

    def _has_parent_cycle(self, conn: sqlite3.Connection, task_id: int, parent_id: int) -> bool:
        cur: int | None = parent_id
        seen: set[int] = {task_id}
        while cur is not None:
            if cur in seen:
                return True
            seen.add(cur)
            row = conn.execute("SELECT parent FROM task WHERE id = ?", (cur,)).fetchone()
            cur = int(row["parent"]) if row and row["parent"] is not None else None
        return False

    def add_task(
        self, spec: dict[str, Any], *, after: list[int] | None = None,
        parent: int | None = None, priority: int = 0, due: int | None = None, note: str = "",
    ) -> int:
        if len(note) > MAX_NOTE_CHARS:
            raise ValueError(f"task note exceeds {MAX_NOTE_CHARS} chars")
        deps = [int(d) for d in (after or [])]
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO task(parent, state, spec_json, priority, created, due, note) VALUES (?, 'queued', ?, ?, ?, ?, ?)",
                (parent, canonical_json(spec), int(priority), now_ms(), due, note),
            )
            tid = int(cur.lastrowid)
            if parent is not None and self._has_parent_cycle(conn, tid, parent):
                raise ValueError(f"parent cycle detected for task {tid} -> {parent}")
            for pred in deps:
                if pred == tid or self._has_path_after(conn, pred, tid):
                    raise ValueError(f"dependency cycle detected: {tid} after {pred}")
                conn.execute("INSERT OR IGNORE INTO task_after(task, predecessor) VALUES (?, ?)", (tid, pred))
            self.append_event("task.add", {"id": tid, "after": deps, "parent": parent}, task_id=tid, conn=conn)
            return tid

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM task WHERE id = ?", (task_id,))
        if not row:
            return None
        deps = [int(r["predecessor"]) for r in self.query(
            "SELECT predecessor FROM task_after WHERE task = ? ORDER BY predecessor", (task_id,)
        )]
        d = dict(row)
        d["spec"] = json.loads(d.pop("spec_json"))
        d["after"] = deps
        return d

    def set_task_state(
        self, task_id: int, state: str, *, head: str | None = None,
        reason: str | None = None, note: str | None = None,
    ) -> None:
        if state not in TASK_STATES:
            raise ValueError(f"invalid task state: {state!r}")
        if note is not None and len(note) > MAX_NOTE_CHARS:
            raise ValueError(f"note exceeds {MAX_NOTE_CHARS} chars")
        with self.tx() as conn:
            sets = ["state = ?"]
            vals: list[Any] = [state]
            if head is not None:
                sets.append("head = ?")
                vals.append(head)
            if reason is not None:
                sets.append("reason = ?")
                vals.append(reason)
            if note is not None:
                sets.append("note = ?")
                vals.append(note)
            vals.append(task_id)
            conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE id = ?", tuple(vals))
            self.append_event("task.state", {"state": state, "head": head, "reason": reason}, task_id=task_id, conn=conn)

    def render_checkpoint(self, task_id: int) -> str:
        row = self.query_one("SELECT * FROM checkpoint WHERE id = ?", (task_id,))
        if not row:
            raise KeyError(f"task {task_id} not found")
        spec = json.loads(row["spec_json"])
        last_receipt = self.query_one(
            """SELECT r.id, r.stage, r.sha, r.exit_code, r.log_sha256
               FROM gate_receipt r JOIN attempt a ON a.id = r.attempt
               WHERE a.task = ? ORDER BY r.id DESC LIMIT 1""",
            (task_id,),
        )
        pending_msgs = self.query(
            "SELECT id, sender, body FROM message WHERE recipient = ? AND ack IS NULL AND cancelled IS NULL ORDER BY id",
            (task_id,),
        )
        deps = self.query(
            "SELECT t.id, t.state FROM task_after a JOIN task t ON t.id = a.predecessor WHERE a.task = ?",
            (task_id,),
        )
        blockers = [f"t-{d['id']}:{d['state']}" for d in deps if d["state"] not in ("ready", "done")]
        children = self.query("SELECT id, state FROM task WHERE parent = ? ORDER BY id", (task_id,))
        result_txt = (
            f"receipt#{last_receipt['id']} {last_receipt['stage']} sha={last_receipt['sha'][:12]} "
            f"exit={last_receipt['exit_code']} log={last_receipt['log_sha256'][:12]}"
            if last_receipt else "none"
        )
        title_or_prompt = str(spec.get("title") or spec.get("prompt") or "")[:200]
        commitments = ", ".join(f"t-{c['id']}:{c['state']}" for c in children) or "none"
        mail_lines = "; ".join(f"m{m['id']}:{m['sender']}:{m['body']}" for m in pending_msgs[:8]) or "none"
        next_act = spec.get("next_action") or f"resolve state={row['state']}"
        sections = [
            f"# Checkpoint t-{task_id} (rev {row['revision'] or 0})",
            f"1. Current task: {title_or_prompt} [state={row['state']}]",
            f"2. Last proven result: {result_txt}",
            f"3. Next action: {next_act}",
            f"4. Blockers: {', '.join(blockers) if blockers else (row['reason'] or 'none')}",
            f"5. Open commitments: {commitments}",
            f"6. Mail position: last_ack={row['last_ack'] or 0}; pending={mail_lines}",
        ]
        pin_ev = self.query_one(
            "SELECT data_json FROM event WHERE task = ? AND kind = 'model.pin_warning' ORDER BY seq DESC LIMIT 1",
            (task_id,),
        )
        if pin_ev:
            pdata = json.loads(pin_ev["data_json"])
            pwarns = pdata.get("warnings") or []
            if pwarns:
                sections.append(f"Model warnings: {'; '.join(str(w) for w in pwarns)}")
        if row["note"]:
            sections.append(f"Note: {row['note']}")
        text = "\n".join(sections)
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_CHECKPOINT_BYTES:
            suffix = f"\n...(truncated; full record in store task={task_id})".encode("utf-8")
            text = encoded[: MAX_CHECKPOINT_BYTES - len(suffix)].decode("utf-8", errors="ignore") + suffix.decode("utf-8")
        return text

    def export_events_jsonl(self, out_path: Path) -> int:
        rows = self.query("SELECT seq, at, task, kind, data_json FROM event ORDER BY seq")
        lines = [
            canonical_json({
                "seq": r["seq"], "at": r["at"], "task": r["task"],
                "kind": r["kind"], "data": json.loads(r["data_json"]),
            })
            for r in rows
        ]
        atomic_write_text(out_path, "\n".join(lines) + ("\n" if lines else ""))
        return len(lines)

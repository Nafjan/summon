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

from summon_core.digest import clean_dialogue_text

TASK_STATES = (
    "queued", "running", "held", "failed",
    "unverified", "ready", "done", "cancelled", "unknown",
)
MAX_NOTE_CHARS = 2000
MAX_CHECKPOINT_BYTES = 8000
MAX_MESSAGE_CHARS = 500
WAL_RESET_SAFE_VERSION = (3, 51, 3)
SCHEMA_REV = 5

_CLAIM_STATUS_VIEW_SQL = """CREATE VIEW IF NOT EXISTS claim_status AS
  SELECT c.id, c.receipt, c.sentence, c.scope_json, c.evidence_ref, c.evidence_sha256,
         r.sha AS receipt_sha, r.exit_code, r.log_sha256, r.stage AS receipt_stage,
         r.ruling_rev AS receipt_ruling_rev,
         t.id AS task_id, t.head AS task_head, t.ruling_rev AS task_ruling_rev,
         COALESCE(
           r.stage = 'head_green'
           AND r.exit_code = 0
           AND r.sha = t.head
           AND r.ruling_rev = t.ruling_rev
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
  JOIN task t ON t.id = a.task"""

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
  note TEXT NOT NULL DEFAULT '' CHECK(length(note) <= 2000),
  date_moves INTEGER NOT NULL DEFAULT 0,
  worktree TEXT,
  session_json TEXT,
  dirty_files INTEGER NOT NULL DEFAULT 0,
  ruling_rev INTEGER NOT NULL DEFAULT 0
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
  result_json TEXT,
  phase TEXT NOT NULL DEFAULT 'starting',
  tool TEXT,
  last_event_at INTEGER,
  steer_mode TEXT NOT NULL DEFAULT 'none',
  effort_asked TEXT,
  effort_served TEXT,
  ruling_rev INTEGER NOT NULL DEFAULT 0,
  after_stop TEXT,
  scope_unit TEXT,
  launch_state TEXT NOT NULL DEFAULT 'running',
  cli_version TEXT,
  error_sig TEXT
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
  at INTEGER NOT NULL,
  ruling_rev INTEGER NOT NULL DEFAULT 0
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

CREATE TABLE IF NOT EXISTS control(
  id INTEGER PRIMARY KEY,
  task INTEGER NOT NULL REFERENCES task(id),
  attempt INTEGER REFERENCES attempt(id),
  kind TEXT NOT NULL CHECK(kind IN ('steer','interrupt','cancel')),
  sender TEXT NOT NULL DEFAULT 'operator',
  body TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','joined','next_turn','applied','refused','expired')),
  reason TEXT,
  created INTEGER NOT NULL,
  handled INTEGER
);

CREATE INDEX IF NOT EXISTS idx_control_pending ON control(task, id) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_event_task ON event(task, seq);

CREATE TABLE IF NOT EXISTS dialogue(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task INTEGER NOT NULL REFERENCES task(id),
  attempt INTEGER REFERENCES attempt(id),
  role TEXT NOT NULL,
  text TEXT NOT NULL,
  at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dialogue_task ON dialogue(task, id);

CREATE TRIGGER IF NOT EXISTS trg_event_no_update BEFORE UPDATE ON event
  BEGIN SELECT RAISE(ABORT, 'event table is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_event_no_delete BEFORE DELETE ON event
  BEGIN SELECT RAISE(ABORT, 'event table is append-only'); END;

CREATE VIEW IF NOT EXISTS claim_status AS
  SELECT c.id, c.receipt, c.sentence, c.scope_json, c.evidence_ref, c.evidence_sha256,
         r.sha AS receipt_sha, r.exit_code, r.log_sha256, r.stage AS receipt_stage,
         r.ruling_rev AS receipt_ruling_rev,
         t.id AS task_id, t.head AS task_head, t.ruling_rev AS task_ruling_rev,
         COALESCE(
           r.stage = 'head_green'
           AND r.exit_code = 0
           AND r.sha = t.head
           AND r.ruling_rev = t.ruling_rev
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


def ensure_private_dir(path: Path) -> None:
    """Create directory and restrict to owner-only (0700) on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def open_private_binary(path: Path):
    """Open a binary file for writing with owner-only (0600) permissions on POSIX."""
    ensure_private_dir(path.parent)
    if os.name == "nt":
        return path.open("wb")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return os.fdopen(fd, "wb")


def write_private_bytes(path: Path, data: bytes) -> None:
    with open_private_binary(path) as fh:
        fh.write(data)


def dialogue_capture_enabled() -> bool:
    """Control whether clean dialogue rows are stored (disable with SUMMON_STORE_DIALOGUE=0)."""
    raw = os.environ.get("SUMMON_STORE_DIALOGUE", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _tighten_db_perms(db_path: Path) -> None:
    if os.name == "nt" or str(db_path) == ":memory:":
        return
    try:
        if db_path.parent.exists():
            os.chmod(db_path.parent, 0o700)
    except OSError:
        pass
    for p in (db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")):
        if p.exists():
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
    for sub in ("logs", "w"):
        sd = db_path.parent / sub
        if sd.is_dir():
            try:
                os.chmod(sd, 0o700)
            except OSError:
                pass
    logs_dir = db_path.parent / "logs"
    if logs_dir.is_dir():
        for lp in logs_dir.glob("*.log"):
            try:
                os.chmod(lp, 0o600)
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
                ensure_private_dir(self.path.parent)
                self._conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None, check_same_thread=False)
                _tighten_db_perms(self.path)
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
            # Allowlist journal mode (default WAL on >=3.51.3 or DELETE on older builds)
            raw_mode = os.environ.get("SUMMON_JOURNAL_MODE")
            if raw_mode is not None:
                mode = raw_mode.strip().upper()
                if mode not in ("DELETE", "WAL"):
                    raise ValueError(f"unsupported SUMMON_JOURNAL_MODE: {raw_mode!r} (expected DELETE or WAL)")
                if mode == "WAL" and not self.wal_reset_safe:
                    raise ValueError(f"WAL mode requires SQLite >= 3.51.3 (found {self.sqlite_version})")
            else:
                mode = "WAL" if self.wal_reset_safe else "DELETE"
            current_mode = str(cur.execute("PRAGMA journal_mode").fetchone()[0]).upper()
            if current_mode != mode:
                effective = str(cur.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]).upper()
                if effective != mode:
                    raise RuntimeError(f"failed to enforce journal_mode={mode} (got {effective})")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA recursive_triggers=ON")
        cur.execute("PRAGMA synchronous=FULL")
        cur.execute("PRAGMA busy_timeout=5000")
        self._ensure_schema_and_migrate()
        _tighten_db_perms(self.path)

    def _ensure_schema_and_migrate(self) -> None:
        """Serialized, versioned schema init/migration (zero write tx on steady-state opens)."""
        uv_pre = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        has_task_pre = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task'"
        ).fetchone() is not None
        if has_task_pre and uv_pre >= SCHEMA_REV:
            return
        with self.tx() as conn:
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
            has_task = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task'"
            ).fetchone() is not None
            if has_task and uv >= SCHEMA_REV:
                return
            if not has_task:
                # Split SCHEMA_SQL into individual statements (never executescript inside tx!)
                buf: list[str] = []
                for ln in SCHEMA_SQL.splitlines():
                    buf.append(ln)
                    joined = "\n".join(buf)
                    if ";" in ln and sqlite3.complete_statement(joined):
                        conn.execute(joined)
                        buf = []
                conn.execute(f"PRAGMA user_version = {SCHEMA_REV}")
                return
            alters = [
                ("account", "slots", "ALTER TABLE account ADD COLUMN slots INTEGER NOT NULL DEFAULT 2"),
                ("account", "auth", "ALTER TABLE account ADD COLUMN auth TEXT NOT NULL DEFAULT 'unknown'"),
                ("account", "auth_expires_ms", "ALTER TABLE account ADD COLUMN auth_expires_ms INTEGER"),
                ("account", "quota_json", "ALTER TABLE account ADD COLUMN quota_json TEXT NOT NULL DEFAULT '[]'"),
                ("account", "policy_json", "ALTER TABLE account ADD COLUMN policy_json TEXT NOT NULL DEFAULT '{}'"),
                ("attempt", "asked", "ALTER TABLE attempt ADD COLUMN asked TEXT"),
                ("attempt", "served", "ALTER TABLE attempt ADD COLUMN served TEXT"),
                ("attempt", "vendor", "ALTER TABLE attempt ADD COLUMN vendor TEXT"),
                ("attempt", "proof", "ALTER TABLE attempt ADD COLUMN proof TEXT NOT NULL DEFAULT 'absent'"),
                ("attempt", "base", "ALTER TABLE attempt ADD COLUMN base TEXT"),
                ("attempt", "head", "ALTER TABLE attempt ADD COLUMN head TEXT"),
                ("attempt", "resume_ref", "ALTER TABLE attempt ADD COLUMN resume_ref TEXT"),
                ("attempt", "pid", "ALTER TABLE attempt ADD COLUMN pid INTEGER"),
                ("attempt", "birth", "ALTER TABLE attempt ADD COLUMN birth TEXT"),
                ("attempt", "supervisor", "ALTER TABLE attempt ADD COLUMN supervisor TEXT"),
                ("attempt", "error", "ALTER TABLE attempt ADD COLUMN error TEXT"),
                ("attempt", "result_json", "ALTER TABLE attempt ADD COLUMN result_json TEXT"),
                ("attempt", "phase", "ALTER TABLE attempt ADD COLUMN phase TEXT NOT NULL DEFAULT 'starting'"),
                ("attempt", "tool", "ALTER TABLE attempt ADD COLUMN tool TEXT"),
                ("attempt", "last_event_at", "ALTER TABLE attempt ADD COLUMN last_event_at INTEGER"),
                ("attempt", "steer_mode", "ALTER TABLE attempt ADD COLUMN steer_mode TEXT NOT NULL DEFAULT 'none'"),
                ("attempt", "effort_asked", "ALTER TABLE attempt ADD COLUMN effort_asked TEXT"),
                ("attempt", "effort_served", "ALTER TABLE attempt ADD COLUMN effort_served TEXT"),
                ("attempt", "ruling_rev", "ALTER TABLE attempt ADD COLUMN ruling_rev INTEGER NOT NULL DEFAULT 0"),
                ("attempt", "after_stop", "ALTER TABLE attempt ADD COLUMN after_stop TEXT"),
                ("attempt", "scope_unit", "ALTER TABLE attempt ADD COLUMN scope_unit TEXT"),
                ("attempt", "launch_state", "ALTER TABLE attempt ADD COLUMN launch_state TEXT NOT NULL DEFAULT 'running'"),
                ("attempt", "cli_version", "ALTER TABLE attempt ADD COLUMN cli_version TEXT"),
                ("attempt", "error_sig", "ALTER TABLE attempt ADD COLUMN error_sig TEXT"),
                ("task", "priority", "ALTER TABLE task ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"),
                ("task", "due", "ALTER TABLE task ADD COLUMN due INTEGER"),
                ("task", "head", "ALTER TABLE task ADD COLUMN head TEXT"),
                ("task", "reason", "ALTER TABLE task ADD COLUMN reason TEXT"),
                ("task", "note", "ALTER TABLE task ADD COLUMN note TEXT NOT NULL DEFAULT ''"),
                ("task", "date_moves", "ALTER TABLE task ADD COLUMN date_moves INTEGER NOT NULL DEFAULT 0"),
                ("task", "worktree", "ALTER TABLE task ADD COLUMN worktree TEXT"),
                ("task", "session_json", "ALTER TABLE task ADD COLUMN session_json TEXT"),
                ("task", "dirty_files", "ALTER TABLE task ADD COLUMN dirty_files INTEGER NOT NULL DEFAULT 0"),
                ("task", "ruling_rev", "ALTER TABLE task ADD COLUMN ruling_rev INTEGER NOT NULL DEFAULT 0"),
                ("lease", "indeterminate", "ALTER TABLE lease ADD COLUMN indeterminate INTEGER NOT NULL DEFAULT 0"),
                ("gate_receipt", "ruling_rev", "ALTER TABLE gate_receipt ADD COLUMN ruling_rev INTEGER NOT NULL DEFAULT 0"),
            ]
            for table, col, ddl in alters:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if cols and col not in cols:
                    conn.execute(ddl)
            conn.execute("DROP VIEW IF EXISTS claim_status")
            conn.execute("DROP VIEW IF EXISTS checkpoint")
            buf = []
            for ln in SCHEMA_SQL.splitlines():
                buf.append(ln)
                joined = "\n".join(buf)
                if ";" in ln and sqlite3.complete_statement(joined):
                    conn.execute(joined)
                    buf = []
            conn.execute(f"PRAGMA user_version = {SCHEMA_REV}")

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

    def latest_event_seq(self) -> int:
        row = self.query_one("SELECT MAX(seq) AS m FROM event")
        return int(row["m"] or 0) if row else 0

    def list_events(self, task_id: int | None = None, *, since_seq: int = 0, limit: int = 50) -> list[dict[str, Any]]:
        if task_id is None:
            rows = self.query(
                "SELECT seq, at, task, kind, data_json FROM event WHERE seq > ? ORDER BY seq DESC LIMIT ?",
                (int(since_seq), max(1, int(limit))),
            )
        else:
            rows = self.query(
                "SELECT seq, at, task, kind, data_json FROM event WHERE task = ? AND seq > ? ORDER BY seq DESC LIMIT ?",
                (int(task_id), int(since_seq), max(1, int(limit))),
            )
        return [
            {"seq": int(r["seq"]), "at": int(r["at"]), "task": r["task"],
             "kind": r["kind"], "data": json.loads(r["data_json"])}
            for r in reversed(rows)
        ]

    def list_events_asc(self, task_id: int | None = None, *, since_seq: int = 0, limit: int = 50) -> list[dict[str, Any]]:
        """Replay events strictly ascending from since_seq (never drops bursts during pagination)."""
        if task_id is None:
            rows = self.query(
                "SELECT seq, at, task, kind, data_json FROM event WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(since_seq), max(1, int(limit))),
            )
        else:
            rows = self.query(
                "SELECT seq, at, task, kind, data_json FROM event WHERE task = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (int(task_id), int(since_seq), max(1, int(limit))),
            )
        return [
            {"seq": int(r["seq"]), "at": int(r["at"]), "task": r["task"],
             "kind": r["kind"], "data": json.loads(r["data_json"])}
            for r in rows
        ]

    def queue_control(
        self, task_id: int, kind: str, body: str = "", *,
        sender: str = "operator", attempt_id: int | None = None,
        require_live_attempt: bool = False,
    ) -> int | None:
        if kind not in ("steer", "interrupt", "cancel"):
            raise ValueError(f"invalid control kind: {kind!r}")
        with self.tx() as conn:
            if require_live_attempt:
                if attempt_id is None:
                    return None
                arow = conn.execute("SELECT ended FROM attempt WHERE id = ? AND task = ?", (int(attempt_id), int(task_id))).fetchone()
                if not arow or arow["ended"] is not None:
                    return None
            cur = conn.execute(
                "INSERT INTO control(task, attempt, kind, sender, body, status, created) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (int(task_id), attempt_id, kind, sender.strip() or "operator", str(body), now_ms()),
            )
            cid = int(cur.lastrowid)
            self.append_event("control.queued", {"control_id": cid, "kind": kind, "sender": sender}, task_id=int(task_id), conn=conn)
            return cid

    def expire_attempt_controls(
        self, attempt_id: int, *, forward_steers_to_mail: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        """Expire all pending controls tied to an ended attempt; forward steer bodies to mail."""
        def _do(c: sqlite3.Connection) -> int:
            ts = now_ms()
            rows = c.execute(
                "SELECT id, task, kind, sender, body FROM control WHERE attempt = ? AND status = 'pending'",
                (int(attempt_id),),
            ).fetchall()
            for r in rows:
                c.execute("UPDATE control SET status = 'expired', reason = 'attempt ended', handled = ? WHERE id = ?", (ts, r["id"]))
                if forward_steers_to_mail and r["kind"] == "steer" and str(r["body"] or "").strip():
                    msg_body = str(r["body"]).strip()[:MAX_MESSAGE_CHARS]
                    c.execute(
                        "INSERT INTO message(sender, recipient, body, sent) VALUES (?, ?, ?, ?)",
                        (str(r["sender"] or "operator"), int(r["task"]), msg_body, ts),
                    )
            return len(rows)

        if conn is not None:
            return _do(conn)
        with self.tx() as c:
            return _do(c)

    def set_attempt_after_stop(self, attempt_id: int, disposition: dict[str, Any]) -> bool:
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE attempt SET after_stop = ? WHERE id = ? AND ended IS NULL",
                (canonical_json(disposition), int(attempt_id)),
            )
            return cur.rowcount == 1

    def poll_pending_controls(self, task_id: int, attempt_id: int | None = None) -> list[dict[str, Any]]:
        if attempt_id is None:
            rows = self.query(
                "SELECT * FROM control WHERE task = ? AND status = 'pending' ORDER BY id",
                (int(task_id),),
            )
        else:
            rows = self.query(
                "SELECT * FROM control WHERE task = ? AND (attempt IS NULL OR attempt = ?) AND status = 'pending' ORDER BY id",
                (int(task_id), int(attempt_id)),
            )
        return [dict(r) for r in rows]

    def get_control(self, control_id: int) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM control WHERE id = ?", (int(control_id),))
        return dict(row) if row else None

    def mark_control(self, control_id: int, status: str, reason: str | None = None) -> None:
        if status not in ("pending", "joined", "next_turn", "applied", "refused", "expired"):
            raise ValueError(f"invalid control status: {status!r}")
        with self.tx() as conn:
            conn.execute(
                "UPDATE control SET status = ?, reason = ?, handled = ? WHERE id = ?",
                (status, reason, now_ms(), int(control_id)),
            )

    def update_attempt_live(
        self, attempt_id: int, *, phase: str | None = None, tool: Any = ...,
        last_event_at: int | None = None, resume_ref: str | None = None,
        served: str | None = None, vendor: str | None = None, proof: str | None = None,
        effort_served: str | None = None,
    ) -> None:
        sets: list[str] = []
        vals: list[Any] = []
        for col, val in (
            ("phase", phase), ("last_event_at", last_event_at), ("resume_ref", resume_ref),
            ("served", served), ("vendor", vendor), ("proof", proof), ("effort_served", effort_served),
        ):
            if val is not None:
                sets.append(f"{col} = ?")
                vals.append(val)
        if tool is not ...:
            sets.append("tool = ?")
            vals.append(tool)
        if not sets:
            return
        vals.append(int(attempt_id))
        with self.tx() as conn:
            conn.execute(f"UPDATE attempt SET {', '.join(sets)} WHERE id = ? AND ended IS NULL", tuple(vals))

    def record_task_session(
        self, task_id: int, session_record: dict[str, Any], *,
        worktree: str | None = None, dirty_files: int | None = None,
    ) -> None:
        sets = ["session_json = ?"]
        vals: list[Any] = [canonical_json(session_record)]
        if worktree is not None:
            sets.append("worktree = ?")
            vals.append(str(worktree))
        if dirty_files is not None:
            sets.append("dirty_files = ?")
            vals.append(int(dirty_files))
        vals.append(int(task_id))
        with self.tx() as conn:
            conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE id = ?", tuple(vals))

    def update_task_due(self, task_id: int, due_ms: int, *, actor: str = "operator") -> int:
        with self.tx() as conn:
            row = conn.execute("SELECT due, date_moves FROM task WHERE id = ?", (int(task_id),)).fetchone()
            if not row:
                raise KeyError(f"task {task_id} not found")
            moves = int(row["date_moves"] or 0)
            if row["due"] is not None and int(row["due"]) != int(due_ms):
                moves += 1
            conn.execute("UPDATE task SET due = ?, date_moves = ? WHERE id = ?", (int(due_ms), moves, int(task_id)))
            self.append_event("task.due_moved", {"due": int(due_ms), "date_moves": moves, "actor": actor}, task_id=int(task_id), conn=conn)
            return moves

    def increment_ruling_rev(self, task_id: int, ruling: str, *, sender: str = "operator") -> int:
        with self.tx() as conn:
            mc = conn.execute(
                "SELECT 1 FROM lease WHERE resource = ? AND (indeterminate = 1 OR expires > ?)",
                (f"merge:{int(task_id)}", now_ms()),
            ).fetchone()
            if mc is not None:
                raise RuntimeError(f"merge in progress for t-{int(task_id)}; retry ruling after merge finishes")
            row = conn.execute("SELECT ruling_rev FROM task WHERE id = ?", (int(task_id),)).fetchone()
            if not row:
                raise KeyError(f"task {task_id} not found")
            rev = int(row["ruling_rev"] or 0) + 1
            conn.execute("UPDATE task SET ruling_rev = ? WHERE id = ?", (rev, int(task_id)))
            self.append_event("task.ruling", {"ruling_rev": rev, "sender": sender, "ruling": ruling[:300]}, task_id=int(task_id), conn=conn)
            return rev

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
        conn: sqlite3.Connection | None = None,
    ) -> int:
        if len(note) > MAX_NOTE_CHARS:
            raise ValueError(f"task note exceeds {MAX_NOTE_CHARS} chars")
        deps = [int(d) for d in (after or [])]

        def _do(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "INSERT INTO task(parent, state, spec_json, priority, created, due, note) VALUES (?, 'queued', ?, ?, ?, ?, ?)",
                (parent, canonical_json(spec), int(priority), now_ms(), due, note),
            )
            tid = int(cur.lastrowid)
            if parent is not None and self._has_parent_cycle(c, tid, parent):
                raise ValueError(f"parent cycle detected for task {tid} -> {parent}")
            for pred in deps:
                if pred == tid or self._has_path_after(c, pred, tid):
                    raise ValueError(f"dependency cycle detected: {tid} after {pred}")
                c.execute("INSERT OR IGNORE INTO task_after(task, predecessor) VALUES (?, ?)", (tid, pred))
            self.append_event("task.add", {"id": tid, "after": deps, "parent": parent}, task_id=tid, conn=c)
            return tid

        if conn is not None:
            return _do(conn)
        with self.tx() as c:
            return _do(c)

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
        sess_meta: list[str] = []
        if row["worktree"]:
            sess_meta.append(f"worktree={row['worktree']}")
        if row["dirty_files"]:
            sess_meta.append(f"dirty_files={row['dirty_files']}")
        if row["ruling_rev"]:
            sess_meta.append(f"ruling_rev={row['ruling_rev']}")
        if row["session_json"]:
            try:
                sj = json.loads(row["session_json"])
                if sj.get("session_id"):
                    sess_meta.append(f"session={sj['session_id']}")
                if sj.get("cli"):
                    sess_meta.append(f"cli={sj['cli']}")
            except ValueError:
                pass
        if sess_meta:
            sections.append(f"Session/tree: {', '.join(sess_meta)}")
        if row["note"]:
            sections.append(f"Note: {row['note']}")
        text = "\n".join(sections)
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_CHECKPOINT_BYTES:
            suffix = f"\n...(truncated; full record in store task={task_id})".encode("utf-8")
            text = encoded[: MAX_CHECKPOINT_BYTES - len(suffix)].decode("utf-8", errors="ignore") + suffix.decode("utf-8")
        return text

    def append_dialogue(
        self, task_id: int, role: str, text: str, *,
        attempt_id: int | None = None, conn: sqlite3.Connection | None = None,
    ) -> int | None:
        if role not in ("user", "operator", "assistant"):
            raise ValueError(f"invalid dialogue role: {role!r}")
        if not dialogue_capture_enabled():
            return None
        cleaned = clean_dialogue_text(text)
        if not cleaned:
            return None

        def _do(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "INSERT INTO dialogue(task, attempt, role, text, at) VALUES (?, ?, ?, ?, ?)",
                (int(task_id), int(attempt_id) if attempt_id is not None else None, role, cleaned, now_ms()),
            )
            return int(cur.lastrowid)

        if conn is not None:
            return _do(conn)
        with self.tx() as c:
            return _do(c)

    def upsert_attempt_dialogue(
        self, task_id: int, attempt_id: int, text: str, *, role: str = "assistant",
    ) -> None:
        if role not in ("user", "operator", "assistant"):
            raise ValueError(f"invalid dialogue role: {role!r}")
        if not dialogue_capture_enabled():
            return
        cleaned = clean_dialogue_text(text)
        if not cleaned:
            return
        ts = now_ms()
        with self.tx() as conn:
            row = conn.execute(
                "SELECT id FROM dialogue WHERE task = ? AND attempt = ? AND role = ? ORDER BY id DESC LIMIT 1",
                (int(task_id), int(attempt_id), role),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE dialogue SET text = ?, at = ? WHERE id = ?", (cleaned, ts, int(row["id"])))
            else:
                conn.execute(
                    "INSERT INTO dialogue(task, attempt, role, text, at) VALUES (?, ?, ?, ?, ?)",
                    (int(task_id), int(attempt_id), role, cleaned, ts),
                )

    def list_dialogue(self, task_id: int, *, limit: int = 100) -> list[dict[str, Any]]:
        has_tbl = self.query_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dialogue'")
        if has_tbl is None:
            return []
        rows = self.query(
            "SELECT id, attempt, role, text, at FROM dialogue WHERE task = ? ORDER BY id ASC LIMIT ?",
            (int(task_id), max(1, int(limit))),
        )
        return [
            {"id": int(r["id"]), "attempt": r["attempt"], "role": str(r["role"]),
             "text": str(r["text"]), "at": int(r["at"])}
            for r in rows
        ]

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

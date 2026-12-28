"""Deterministic post-agent verification gate, merge guard, and claim lineage."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from summon_core.proc import run_flags
from summon_core.store import (
    Store,
    canonical_json,
    compute_claim_digest,
    now_ms,
    sha256_bytes,
)
from summon_core.worktree import _git, git_head, is_clean


def run_check(
    store: Store,
    attempt_id: int,
    argv: list[str],
    cwd: Path,
    logs_dir: Path,
    *,
    stage: str = "head_green",
    sha: str | None = None,
    expect_nonzero: bool = False,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
    """Execute check argv (shell=False) on an exact commit SHA and record receipt."""
    if not argv:
        raise ValueError("gate check argv must be non-empty")
    resolved_sha = sha or git_head(cwd)
    logs_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        shell=False,
        **run_flags(),
    )
    output = f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
    log_sha = sha256_bytes(output.encode("utf-8"))
    ts = now_ms()
    log_path = logs_dir / f"gate-{attempt_id}-{stage}-{log_sha[:12]}.log"
    log_path.write_text(output, encoding="utf-8")
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (int(attempt_id), stage, resolved_sha, canonical_json(argv), int(proc.returncode), log_sha, ts),
        )
        rid = int(cur.lastrowid)
        att = conn.execute("SELECT task FROM attempt WHERE id = ?", (int(attempt_id),)).fetchone()
        store.append_event(
            "gate.receipt",
            {"receipt_id": rid, "stage": stage, "sha": resolved_sha, "exit": proc.returncode, "log_sha256": log_sha},
            task_id=int(att["task"]) if att else None,
            conn=conn,
        )
    passed = (proc.returncode != 0) if expect_nonzero else (proc.returncode == 0)
    return {
        "receipt_id": rid,
        "stage": stage,
        "sha": resolved_sha,
        "exit_code": int(proc.returncode),
        "passed": passed,
        "log_sha256": log_sha,
        "log_path": str(log_path),
    }


def verify_independence(
    store: Store,
    maker_task_id: int,
    reader_attempt_id: int,
) -> tuple[bool, str]:
    """Enforce cross-vendor independence by REPORTED served vendor (never CLI name)."""
    maker = store.query_one(
        "SELECT vendor, proof FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1",
        (int(maker_task_id),),
    )
    reader = store.query_one(
        "SELECT vendor, proof FROM attempt WHERE id = ?",
        (int(reader_attempt_id),),
    )
    if not maker or not reader:
        return False, "missing maker or reader attempt"
    if maker["proof"] != "reported":
        return False, f"maker provenance is {maker['proof']!r}, not 'reported'"
    if reader["proof"] != "reported":
        return False, f"reader provenance is {reader['proof']!r}, not 'reported'"
    if not maker["vendor"] or not reader["vendor"]:
        return False, "served vendor unknown"
    if maker["vendor"] == reader["vendor"]:
        return False, f"same served vendor ({reader['vendor']})"
    return True, f"independent ({maker['vendor']} != {reader['vendor']})"


def merge_gate(
    store: Store,
    task_id: int,
    repo_cwd: Path,
    *,
    target_branch: str = "main",
    expected_target_head: str | None = None,
    require_independent_review: bool = False,
) -> dict[str, Any]:
    """Verify exact-head green receipt (+ optional independent review) and fast-forward."""
    task = store.get_task(task_id)
    if not task:
        return {"ok": False, "reason": f"task {task_id} not found"}
    if not task["head"]:
        return {"ok": False, "reason": "task has no recorded head SHA"}
    if not is_clean(repo_cwd):
        return {"ok": False, "reason": "target repo working tree is dirty"}
    receipt = store.query_one(
        """SELECT r.id, r.sha, r.exit_code, r.attempt
           FROM gate_receipt r JOIN attempt a ON a.id = r.attempt
           WHERE a.task = ? AND r.stage = 'head_green'
           ORDER BY r.id DESC LIMIT 1""",
        (int(task_id),),
    )
    if not receipt or receipt["exit_code"] != 0 or receipt["sha"] != task["head"]:
        return {"ok": False, "reason": "missing passing head_green receipt on exact head SHA"}
    if require_independent_review:
        review = store.query_one(
            """SELECT a.id FROM attempt a
               JOIN task t ON t.id = a.task
               JOIN task_after d ON d.task = t.id
               WHERE d.predecessor = ? AND t.state IN ('ready', 'done')
                 AND json_extract(t.spec_json, '$.role') = 'review'
               ORDER BY a.id DESC LIMIT 1""",
            (int(task_id),),
        )
        if not review:
            return {"ok": False, "reason": "no completed independent review task"}
        ok_ind, ind_reason = verify_independence(store, task_id, int(review["id"]))
        if not ok_ind:
            return {"ok": False, "reason": f"independence failed: {ind_reason}"}

    cur_target = _git(["rev-parse", target_branch], repo_cwd).stdout.strip()
    if expected_target_head and cur_target != expected_target_head:
        return {"ok": False, "reason": f"target branch moved ({cur_target[:12]} != {expected_target_head[:12]})"}

    _git(["merge", "--ff-only", task["head"]], repo_cwd)
    new_head = git_head(repo_cwd)
    store.set_task_state(task_id, "done", head=new_head, reason=f"merged into {target_branch}")
    return {"ok": True, "head": new_head, "receipt_id": int(receipt["id"])}


def create_claim(
    store: Store,
    receipt_id: int,
    sentence: str,
    scope: dict[str, Any],
    evidence_ref: Path | str,
) -> int:
    """Bind a claim sentence to an evidence file digest + gate receipt."""
    r = store.query_one("SELECT id, log_sha256 FROM gate_receipt WHERE id = ?", (int(receipt_id),))
    if not r:
        raise ValueError(f"receipt {receipt_id} not found")
    scope_json = canonical_json(scope)
    ev_str = str(Path(evidence_ref).resolve())
    digest = compute_claim_digest(
        ev_str, sentence, scope_json, int(receipt_id), r["log_sha256"], store.evidence_roots
    )
    if digest is None:
        raise ValueError(f"evidence file unavailable or outside allowed roots: {ev_str}")
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO claim(receipt, sentence, scope_json, evidence_ref, evidence_sha256)
               VALUES (?, ?, ?, ?, ?)""",
            (int(receipt_id), sentence, scope_json, ev_str, digest),
        )
        cid = int(cur.lastrowid)
        store.append_event("claim.add", {"claim_id": cid, "receipt_id": int(receipt_id)}, conn=conn)
        return cid


def why_claim(store: Store, claim_id: int) -> dict[str, Any] | None:
    """Resolve claim -> live validity (STALE on any edit!) -> receipt -> log_sha256."""
    row = store.query_one("SELECT * FROM claim_status WHERE id = ?", (int(claim_id),))
    if not row:
        return None
    return {
        "claim_id": int(row["id"]),
        "sentence": row["sentence"],
        "valid": bool(row["valid"]),
        "status": "VALID" if row["valid"] else "STALE",
        "task_id": int(row["task_id"]),
        "receipt_id": int(row["receipt"]),
        "receipt_sha": row["receipt_sha"],
        "task_head": row["task_head"],
        "exit_code": int(row["exit_code"]),
        "log_sha256": row["log_sha256"],
        "evidence_ref": row["evidence_ref"],
        "scope": json.loads(row["scope_json"]),
    }

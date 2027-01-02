"""Deterministic gate, prospective merge (update-ref), fault bisect, and claim lineage."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from summon_core.digest import extract_failure_excerpt
from summon_core.lease import FAR_FUTURE_MS
from summon_core.proc import (
    ContainmentUnavailableError, birth_token_pid, close_job, containment_available,
    is_process_alive, kill_pid_tree, linux_birth_is_prior_boot, make_scope_unit_hint,
    process_birth_token, run_flags, spawn_contained, stop_scope_unit, stop_tree,
    verify_descendants_dead,
)

_GIT_GO_GATE_PY = (
    "import json,subprocess,sys;"
    "go=sys.stdin.buffer.read(1);"
    "sys.exit(125) if go!=b'G' else None;"
    "argv=json.loads(sys.argv[1]);"
    "sys.exit(subprocess.call(argv))"
)
from summon_core.store import (
    Store,
    canonical_json,
    compute_claim_digest,
    ensure_private_dir,
    now_ms,
    sha256_bytes,
    write_private_bytes,
)
from summon_core.worktree import _git, create_worktree, git_head, is_clean, remove_worktree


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
    require_clean: bool = True,
    timeout_s: float = 300.0,
    ruling_rev: int | None = None,
) -> dict[str, Any]:
    """Execute check argv (shell=False) on a verified clean commit SHA and write receipt."""
    if not argv:
        raise ValueError("gate check argv must be non-empty")
    if require_clean and not is_clean(cwd):
        raise ValueError(f"refusing to gate dirty tree: {cwd}")
    actual_sha = git_head(cwd)
    if sha and sha != actual_sha:
        raise ValueError(f"checkout SHA mismatch: expected {sha[:12]}, got {actual_sha[:12]}")

    # Capture ruling_rev BEFORE check (caller can pass admission-time rev so mid-turn rulings invalidate receipt)
    if ruling_rev is not None:
        pre_rev = int(ruling_rev)
    else:
        pre_row = store.query_one(
            "SELECT t.ruling_rev FROM task t JOIN attempt a ON a.task = t.id WHERE a.id = ?",
            (int(attempt_id),),
        )
        pre_rev = int(pre_row["ruling_rev"] or 0) if pre_row else 0

    ensure_private_dir(logs_dir)
    try:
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
        rc = int(proc.returncode)
        output = f"--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}\n"
    except subprocess.TimeoutExpired as exc:
        rc = 124
        out_s = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_s = (exc.stderr or b"").decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        output = f"--- TIMEOUT ({timeout_s}s) ---\n{out_s}\n--- STDERR ---\n{err_s}\n"

    # Write exact UTF-8 LF bytes so log_sha256 matches the file on Windows & POSIX
    raw_bytes = output.replace("\r\n", "\n").encode("utf-8")
    log_sha = sha256_bytes(raw_bytes)
    ts = now_ms()
    log_path = logs_dir / f"gate-{attempt_id}-{stage}-{log_sha[:12]}.log"
    write_private_bytes(log_path, raw_bytes)
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO gate_receipt(attempt, stage, sha, argv_json, exit_code, log_sha256, at, ruling_rev)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (int(attempt_id), stage, actual_sha, canonical_json(argv), rc, log_sha, ts, pre_rev),
        )
        rid = int(cur.lastrowid)
        att = conn.execute("SELECT task FROM attempt WHERE id = ?", (int(attempt_id),)).fetchone()
        store.append_event(
            "gate.receipt",
            {"receipt_id": rid, "stage": stage, "sha": actual_sha, "exit": rc, "log_sha256": log_sha, "ruling_rev": pre_rev},
            task_id=int(att["task"]) if att else None,
            conn=conn,
        )
    passed = (rc != 0) if expect_nonzero else (rc == 0)
    out: dict[str, Any] = {
        "receipt_id": rid,
        "stage": stage,
        "sha": actual_sha,
        "exit_code": rc,
        "passed": passed,
        "log_sha256": log_sha,
        "log_path": str(log_path),
    }
    if not passed:
        ex = extract_failure_excerpt(output)
        if ex:
            out["failure_excerpt"] = ex
    return out


def verify_independence(
    store: Store,
    maker_task_id: int,
    reader_attempt_id: int,
    *,
    expected_sha: str | None = None,
) -> tuple[bool, str]:
    """Enforce cross-vendor independence by REPORTED served vendor bound to exact SHA."""
    maker = store.query_one(
        "SELECT vendor, proof, head FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1",
        (int(maker_task_id),),
    )
    reader = store.query_one(
        "SELECT vendor, proof, base FROM attempt WHERE id = ?",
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
    target_sha = expected_sha or maker["head"]
    if target_sha and (not reader["base"] or reader["base"] != target_sha):
        return False, f"review not bound to maker SHA ({str(reader['base'] or 'missing')[:12]} != {target_sha[:12]})"
    return True, f"independent ({maker['vendor']} != {reader['vendor']})"


def _repo_common_dir(cwd: Path) -> str | None:
    p = _git(["rev-parse", "--git-common-dir"], cwd, check=False)
    if p.returncode != 0 or not p.stdout.strip():
        return None
    raw = Path(p.stdout.strip())
    return str((raw if raw.is_absolute() else (cwd / raw)).resolve())


def _ref_outcome(repo_cwd: Path, ref_name: str, target_sha: str) -> str:
    """Return 'committed', 'absent', or 'unknown' without treating failed Git reads as rollback."""
    rev = _git(["rev-parse", "--verify", "--quiet", ref_name], repo_cwd, check=False)
    if rev.returncode != 0 or not rev.stdout.strip():
        return "unknown"
    cur = rev.stdout.strip()
    if cur == target_sha:
        return "committed"
    anc = _git(["merge-base", "--is-ancestor", target_sha, cur], repo_cwd, check=False)
    if anc.returncode == 0:
        return "committed"
    if anc.returncode == 1:
        obj = _git(["cat-file", "-e", f"{target_sha}^{{commit}}"], repo_cwd, check=False)
        return "absent" if obj.returncode == 0 else "unknown"
    return "unknown"


def _merge_git_child_dead(meta: dict[str, Any]) -> bool:
    if "git_pid" not in meta and "git_scope_unit" not in meta:
        return True
    gpid = meta.get("git_pid")
    gbirth = meta.get("git_birth")
    gscope = meta.get("git_scope_unit")
    gcontained = bool(meta.get("git_contained"))
    sup = meta.get("supervisor")
    if linux_birth_is_prior_boot(gbirth or sup):
        return True
    if gpid and is_process_alive(gpid, gbirth):
        killed = bool(kill_pid_tree(gpid, gbirth, scope_unit=gscope) if gscope else kill_pid_tree(gpid, gbirth))
        return bool(killed and not is_process_alive(gpid, gbirth))
    if gscope and sys.platform == "linux":
        return bool(stop_scope_unit(gscope))
    if os.name == "nt":
        return bool(gcontained)
    if sys.platform == "linux":
        return False
    return bool(verify_descendants_dead(gpid, gbirth, scope_unit=gscope)) if gpid else True


def reconcile_merge_claim(store: Store, task_id: int, repo_cwd: Path) -> str | None:
    """Reconcile a stranded merge:<task_id> claim against the original repo's Git ref once merger and Git child exit."""
    merge_res = f"merge:{int(task_id)}"
    lease_row = store.query_one("SELECT holder, fence FROM lease WHERE resource = ?", (merge_res,))
    if lease_row is None:
        return None
    ev = store.query_one(
        "SELECT data_json FROM event WHERE task = ? AND kind = 'merge.claim' ORDER BY seq DESC LIMIT 1",
        (int(task_id),),
    )
    if not ev:
        return "active"
    try:
        meta = json.loads(ev["data_json"])
    except ValueError:
        return "active"
    sup = meta.get("supervisor")
    spid = birth_token_pid(sup)
    if spid and is_process_alive(spid, sup):
        return "active"
    ref_name = meta.get("ref_name")
    new_sha = meta.get("new_sha")
    target_branch = meta.get("target_branch") or "target"
    if not ref_name or not new_sha:
        return "active"
    expected_gdir = meta.get("git_common_dir")
    caller_gdir = _repo_common_dir(repo_cwd)
    if caller_gdir is None or (expected_gdir and caller_gdir != expected_gdir):
        return "unknown"
    if not _merge_git_child_dead(meta):
        return "active"
    outcome = _ref_outcome(repo_cwd, str(ref_name), str(new_sha))
    if outcome == "unknown":
        return "unknown"
    landed = outcome == "committed"
    with store.tx() as conn:
        if landed:
            conn.execute(
                "UPDATE task SET state = 'done', head = ?, reason = ? WHERE id = ?",
                (str(new_sha), f"merged into {target_branch}", int(task_id)),
            )
            store.append_event(
                "task.state",
                {"state": "done", "head": str(new_sha), "reason": f"merged into {target_branch}"},
                task_id=int(task_id), conn=conn,
            )
            store.append_event("merge.reconciled", {"outcome": "committed", "head": str(new_sha)}, task_id=int(task_id), conn=conn)
        else:
            store.append_event("merge.reconciled", {"outcome": "rolled_back", "head": str(new_sha)}, task_id=int(task_id), conn=conn)
        conn.execute("DELETE FROM lease WHERE resource = ?", (merge_res,))
    return "committed" if landed else "rolled_back"


def merge_gate(
    store: Store,
    task_id: int,
    repo_cwd: Path,
    state_root: Path,
    *,
    target_branch: str = "main",
    expected_target_head: str | None = None,
    require_independent_review: bool = False,
    check_argv: list[str] | None = None,
) -> dict[str, Any]:
    """Prospective merge in detached tree + exact-head/review checks + atomic update-ref."""
    mc_state = reconcile_merge_claim(store, task_id, repo_cwd)
    if mc_state == "active":
        return {"ok": False, "reason": "merge already in progress for this task"}
    if mc_state == "unknown":
        return {"ok": False, "reason": "stranded merge claim cannot be verified in this repository; reconcile in original repo"}
    if mc_state == "committed":
        done_t = store.get_task(task_id)
        return {"ok": True, "head": done_t["head"] if done_t else None, "target": target_branch, "reconciled": True}
    task = store.get_task(task_id)
    if not task:
        return {"ok": False, "reason": f"task {task_id} not found"}
    if task["state"] not in ("ready", "done"):
        return {"ok": False, "reason": f"task state is {task['state']!r}, expected 'ready'"}
    if not task["head"]:
        return {"ok": False, "reason": "task has no recorded head SHA"}

    receipt = store.query_one(
        """SELECT r.id, r.sha, r.exit_code, r.attempt, r.ruling_rev
           FROM gate_receipt r JOIN attempt a ON a.id = r.attempt
           WHERE a.task = ? AND r.stage = 'head_green' AND a.ended IS NOT NULL
           ORDER BY r.id DESC LIMIT 1""",
        (int(task_id),),
    )
    if not receipt or receipt["exit_code"] != 0 or receipt["sha"] != task["head"]:
        return {"ok": False, "reason": "missing passing head_green receipt on exact head SHA"}
    if int(receipt["ruling_rev"] or 0) != int(task.get("ruling_rev") or 0):
        return {"ok": False, "reason": "passing receipt invalidated by newer ruling (re-run gate)"}

    if require_independent_review:
        review = store.query_one(
            """SELECT a.id, a.result_json FROM attempt a
               JOIN task t ON t.id = a.task
               JOIN task_after d ON d.task = t.id
               WHERE d.predecessor = ? AND t.state IN ('ready', 'done')
                 AND json_extract(t.spec_json, '$.role') = 'review'
                 AND a.ended IS NOT NULL AND a.error IS NULL
               ORDER BY a.id DESC LIMIT 1""",
            (int(task_id),),
        )
        if not review:
            return {"ok": False, "reason": "no completed independent review task"}
        rj = json.loads(review["result_json"]) if review["result_json"] else {}
        rev_sum = str(rj.get("summary") or "").strip().upper()
        if rev_sum.startswith(("BLOCK", "FIX", "REJECT", "FAIL")):
            return {"ok": False, "reason": f"independent review requested changes: {rev_sum[:80]}"}
        ok_ind, ind_reason = verify_independence(store, task_id, int(review["id"]), expected_sha=task["head"])
        if not ok_ind:
            return {"ok": False, "reason": f"independence failed: {ind_reason}"}

    ref_name = f"refs/heads/{target_branch}"
    old_target = _git(["rev-parse", ref_name], repo_cwd).stdout.strip()
    if expected_target_head and old_target != expected_target_head:
        return {"ok": False, "reason": f"target branch moved ({old_target[:12]} != {expected_target_head[:12]})"}

    # Refuse bare update-ref if target_branch is currently checked out (keeps index/tree consistent)
    checked = _git(["symbolic-ref", "--short", "-q", "HEAD"], repo_cwd, check=False).stdout.strip()
    if checked == target_branch and not is_clean(repo_cwd):
        return {"ok": False, "reason": f"target branch {target_branch!r} is checked out with dirty tree"}

    if sys.platform == "linux" and not containment_available():
        return {
            "ok": False,
            "reason": "containment_unavailable: Linux user systemd manager (systemd-run --user --scope) required for Git merge updates",
        }

    # Prospective merge inside clean detached temp worktree
    wt_path, _, _ = create_worktree(repo_cwd, state_root, f"merge-t{task_id}", base_ref=old_target, detached=True)
    try:
        m = _git(["merge", "--ff-only", task["head"]], wt_path, check=False)
        if m.returncode != 0:
            return {"ok": False, "reason": f"cannot fast-forward onto {target_branch} ({m.stderr.strip() or m.stdout.strip()})"}
        new_sha = git_head(wt_path)
        if check_argv:
            chk = run_check(store, int(receipt["attempt"]), check_argv, wt_path,
                            state_root / "logs", stage="prospective_merge", sha=new_sha)
            if not chk["passed"]:
                return {"ok": False, "reason": f"prospective merge check failed (exit {chk['exit_code']})"}
        anc = _git(["merge-base", "--is-ancestor", old_target, new_sha], repo_cwd, check=False)
        if anc.returncode != 0:
            return {"ok": False, "reason": "non-fast-forward target update rejected"}
        # Short tx 1: revalidate state, head, latest attempt, receipt & ruling_rev and pin merge:<task_id> until ref outcome is known
        merge_res = f"merge:{int(task_id)}"
        merge_fence: int | None = None
        merge_released = False
        git_stopped = True
        if checked == target_branch:
            if git_head(repo_cwd) != old_target:
                return {"ok": False, "reason": "target branch moved before fast-forward"}
            git_argv = ["git", "merge", "--ff-only", new_sha]
        else:
            git_argv = ["git", "update-ref", ref_name, new_sha, old_target]
        root_tag = hashlib.sha256(str(store.path).encode("utf-8")).hexdigest()[:8]
        git_unit_hint = make_scope_unit_hint(root_tag, int(receipt["attempt"]))
        try:
            git_cp = spawn_contained(
                [sys.executable, "-c", _GIT_GO_GATE_PY, json.dumps(git_argv)],
                cwd=str(repo_cwd), stdin_pipe=True, require_containment=True, unit_hint=git_unit_hint,
            )
        except ContainmentUnavailableError as exc:
            return {"ok": False, "reason": str(exc)}
        try:
            with store.tx() as conn:
                tr = conn.execute("SELECT state, head, ruling_rev FROM task WHERE id = ?", (int(task_id),)).fetchone()
                if not tr or tr["state"] not in ("ready", "done") or tr["head"] != task["head"]:
                    return {"ok": False, "reason": "task state or head changed during prospective merge"}
                if int(tr["ruling_rev"] or 0) != int(receipt["ruling_rev"] or 0):
                    return {"ok": False, "reason": "new ruling arrived during prospective merge"}
                la = conn.execute("SELECT id, ended, error FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (int(task_id),)).fetchone()
                if not la or la["ended"] is None or la["error"] is not None or int(la["id"]) != int(receipt["attempt"]):
                    return {"ok": False, "reason": "attempt changed during prospective merge"}
                cur_rec = conn.execute(
                    "SELECT id, sha, exit_code, ruling_rev FROM gate_receipt WHERE attempt = ? AND stage = 'head_green' ORDER BY id DESC LIMIT 1",
                    (int(la["id"]),),
                ).fetchone()
                if (not cur_rec or int(cur_rec["id"]) != int(receipt["id"])
                        or int(cur_rec["exit_code"]) != 0
                        or cur_rec["sha"] != task["head"]
                        or int(cur_rec["ruling_rev"] or 0) != int(tr["ruling_rev"] or 0)):
                    return {"ok": False, "reason": "latest head_green receipt changed or failed during prospective merge"}
                existing_mc = conn.execute(
                    "SELECT holder FROM lease WHERE resource = ?",
                    (merge_res,),
                ).fetchone()
                if existing_mc is not None:
                    return {"ok": False, "reason": "merge already in progress for this task"}
                merge_sup = process_birth_token(os.getpid())
                merge_fence = store.next_fence(
                    "merge.claim",
                    {
                        "resource": merge_res, "attempt": int(receipt["attempt"]),
                        "ref_name": ref_name, "target_branch": target_branch,
                        "old_target": old_target, "new_sha": new_sha,
                        "receipt_id": int(receipt["id"]), "ruling_rev": int(receipt["ruling_rev"] or 0),
                        "supervisor": merge_sup,
                        "repo_cwd": str(repo_cwd.resolve()),
                        "git_common_dir": _repo_common_dir(repo_cwd),
                        "git_pid": git_cp.pid,
                        "git_birth": git_cp.birth,
                        "git_scope_unit": git_cp.scope_unit,
                        "git_contained": bool(git_cp.contained),
                    },
                    task_id=int(task_id), conn=conn,
                )
                conn.execute(
                    "INSERT INTO lease(resource, holder, fence, expires, indeterminate) VALUES (?, ?, ?, ?, 1)",
                    (merge_res, int(receipt["attempt"]), merge_fence, FAR_FUTURE_MS),
                )
            # Release GO-gate ONLY after merge.claim commits the Git child identity!
            assert git_cp.proc.stdin is not None
            git_cp.proc.stdin.write(b"G")
            git_cp.proc.stdin.flush()
            out_b, err_b = git_cp.proc.communicate(timeout=120)
            rc = int(git_cp.proc.returncode or 0)
            git_contained = bool(git_cp.contained)
            git_stopped = bool(stop_tree(git_cp, grace_s=1.0))
            git_exited = (git_cp.proc.poll() is not None)
            close_job(git_cp)
            git_cp = None
            if not git_stopped and not git_contained and git_exited and rc == 0 and _ref_outcome(repo_cwd, ref_name, new_sha) == "committed":
                git_stopped = True
            if rc != 0:
                msg = (err_b or out_b or b"").decode("utf-8", errors="replace").strip()
                prefix = "fast-forward failed" if checked == target_branch else "atomic update-ref failed (target moved)"
                return {"ok": False, "reason": f"{prefix}: {msg}"}
            if not git_stopped:
                return {"ok": False, "reason": "git ref-update process cleanup unverified; merge claim kept pinned"}
            # Short tx 2: record merged completion and atomically release exact pinned claim
            with store.tx() as conn:
                conn.execute("UPDATE task SET state = 'done', head = ?, reason = ? WHERE id = ?",
                             (new_sha, f"merged into {target_branch}", int(task_id)))
                store.append_event("task.state", {"state": "done", "head": new_sha, "reason": f"merged into {target_branch}"},
                                   task_id=int(task_id), conn=conn)
                conn.execute("DELETE FROM lease WHERE resource = ? AND fence = ?", (merge_res, merge_fence))
                merge_released = True
        finally:
            if git_cp is not None:
                if git_cp.proc.stdin is not None:
                    try:
                        git_cp.proc.stdin.close()
                    except OSError:
                        pass
                stopped_now = bool(stop_tree(git_cp, grace_s=1.0))
                close_job(git_cp)
                git_cp = None
                git_stopped = stopped_now and git_stopped
            if not merge_released and merge_fence is not None and git_stopped:
                outcome = _ref_outcome(repo_cwd, ref_name, new_sha)
                if outcome == "committed":
                    with store.tx() as conn:
                        conn.execute("UPDATE task SET state = 'done', head = ?, reason = ? WHERE id = ?",
                                     (new_sha, f"merged into {target_branch}", int(task_id)))
                        store.append_event("task.state", {"state": "done", "head": new_sha, "reason": f"merged into {target_branch}"},
                                           task_id=int(task_id), conn=conn)
                        conn.execute("DELETE FROM lease WHERE resource = ? AND fence = ?", (merge_res, merge_fence))
                elif outcome == "absent":
                    with store.tx() as conn:
                        conn.execute("DELETE FROM lease WHERE resource = ? AND fence = ?", (merge_res, merge_fence))
    finally:
        remove_worktree(repo_cwd, wt_path, force=True)

    return {"ok": True, "head": new_sha, "target": target_branch, "receipt_id": int(receipt["id"])}


def bisect_fault(
    store: Store,
    repo_cwd: Path,
    state_root: Path,
    bad_sha: str,
    check_argv: list[str],
    *,
    good_sha: str | None = None,
    max_steps: int = 20,
) -> dict[str, Any]:
    """Locate the commit introducing a check failure & attribute passing reviews."""
    bad = _git(["rev-parse", bad_sha], repo_cwd).stdout.strip()
    commits = _git(["rev-list", f"--max-count={max_steps}", bad], repo_cwd).stdout.splitlines()
    if good_sha:
        good = _git(["rev-parse", good_sha], repo_cwd).stdout.strip()
        commits = _git(["rev-list", "--ancestry-path", f"{good}..{bad}"], repo_cwd).stdout.splitlines() or [bad]
    if not commits:
        return {"ok": False, "reason": "no commits to inspect"}

    # Walk binary-search order in one clean detached worktree
    wt_path, _, _ = create_worktree(repo_cwd, state_root, "bisect", base_ref=bad, detached=True)
    introducing: str | None = None
    steps = 0
    try:
        # commits is newest -> oldest
        lo, hi = 0, len(commits) - 1
        while lo <= hi and steps < max_steps:
            mid = (lo + hi) // 2
            sha = commits[mid]
            steps += 1
            _git(["checkout", "--force", "--detach", sha], wt_path)
            p = subprocess.run(check_argv, cwd=str(wt_path), capture_output=True, timeout=120, shell=False, **run_flags())
            if p.returncode != 0:
                introducing = sha
                lo = mid + 1  # look older to find first bad commit
            else:
                hi = mid - 1
    finally:
        remove_worktree(repo_cwd, wt_path, force=True)

    if not introducing:
        return {"ok": False, "reason": "check passed on all inspected commits", "steps": steps}

    # Find every PASS review/gate receipt whose sha contains `introducing`
    affected: list[dict[str, Any]] = []
    rows = store.query(
        """SELECT r.id AS receipt_id, r.sha, r.stage, a.task, a.vendor, a.served, a.proof
           FROM gate_receipt r JOIN attempt a ON a.id = r.attempt
           WHERE r.exit_code = 0 ORDER BY r.id DESC"""
    )
    for r in rows:
        anc = _git(["merge-base", "--is-ancestor", introducing, r["sha"]], repo_cwd, check=False)
        if anc.returncode == 0:
            affected.append({
                "receipt_id": int(r["receipt_id"]),
                "task_id": int(r["task"]),
                "sha": r["sha"],
                "stage": r["stage"],
                "served_vendor": r["vendor"],
                "served_model": r["served"],
                "proof": r["proof"],
            })
    return {"ok": True, "introducing_commit": introducing, "steps": steps, "escaped_receipts": affected}


def create_claim(
    store: Store, receipt_id: int, sentence: str, scope: dict[str, Any], evidence_ref: Path | str,
) -> int:
    r = store.query_one("SELECT id, log_sha256 FROM gate_receipt WHERE id = ?", (int(receipt_id),))
    if not r:
        raise ValueError(f"receipt {receipt_id} not found")
    scope_json = canonical_json(scope)
    ev_str = str(Path(evidence_ref).resolve())
    digest = compute_claim_digest(ev_str, sentence, scope_json, int(receipt_id), r["log_sha256"], store.evidence_roots)
    if digest is None:
        raise ValueError(f"evidence file unavailable or outside allowed roots: {ev_str}")
    with store.tx() as conn:
        cur = conn.execute(
            "INSERT INTO claim(receipt, sentence, scope_json, evidence_ref, evidence_sha256) VALUES (?, ?, ?, ?, ?)",
            (int(receipt_id), sentence, scope_json, ev_str, digest),
        )
        cid = int(cur.lastrowid)
        store.append_event("claim.add", {"claim_id": cid, "receipt_id": int(receipt_id)}, conn=conn)
        return cid


def why_claim(store: Store, claim_id: int) -> dict[str, Any] | None:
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
        "receipt_stage": row["receipt_stage"],
        "receipt_sha": row["receipt_sha"],
        "task_head": row["task_head"],
        "exit_code": int(row["exit_code"]),
        "log_sha256": row["log_sha256"],
        "evidence_ref": row["evidence_ref"],
        "scope": json.loads(row["scope_json"]),
    }

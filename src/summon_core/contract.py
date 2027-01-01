"""Single 6-verb contract (run, task, send, gate, capacity, status) + parallel waves."""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from summon_adapters.base import validate_resume_ref
from summon_core import SCHEMA_VERSION
from summon_core.capacity import (
    DEFAULT_PIN_MAX_AGE_DAYS,
    add_quota_brake,
    add_safety_hold,
    admit_and_reserve,
    check_model_pin_freshness,
    cost_per_verified_outcome,
    count_eligible_accounts,
    forecast_window,
    inspect_account_model_state,
    probe_cli_default_model,
    probe_machine,
    release_hold,
    sync_accounts_from_registry,
    unresolved_task_attempt_reason,
)
from summon_core.gate import bisect_fault, merge_gate, reconcile_merge_claim, run_check, why_claim
from summon_core.lease import pick_next_queued, release_leases, wip_counts
from summon_core.mail import cancel_message, list_unread, pull_unread, send_message
from summon_core.proc import (
    birth_token_pid, containment_available, is_process_alive, kill_pid_tree,
    linux_birth_is_prior_boot, process_birth_token, stop_scope_unit, verify_descendants_dead,
)
from summon_core.runner import reconcile_running_attempts, run_attempt
from summon_core.store import MAX_MESSAGE_CHARS, Store, now_ms
from summon_core.worktree import (
    commit_all, create_worktree, diff_stat, dirty_status_checked, git_head, remove_worktree,
)

SUMMARY_CAP = 300
_RESERVED_KEYS = frozenset({
    "schema", "ok", "verb", "task", "state", "exit_code", "head",
    "served_model", "served_vendor", "proof", "gate_passed", "summary", "log_path", "reason",
})


def default_state_root(cwd: Path | None = None) -> Path:
    return (cwd or Path.cwd()).resolve() / ".summon"


def open_store(
    state_root: Path | None = None, *, evidence_roots: tuple[Path, ...] = (), read_only: bool = False,
) -> Store:
    root = (state_root or default_state_root()).resolve()
    if not read_only:
        root.mkdir(parents=True, exist_ok=True)
        gi = root / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n", encoding="utf-8")
    return Store(root / "summon.db", allowed_evidence_roots=evidence_roots or (root, root.parent), read_only=read_only)


def compact(
    verb: str, *, ok: bool, summary: str, task: int | None = None, state: str | None = None,
    exit_code: int | None = None, head: str | None = None, served_model: str | None = None,
    served_vendor: str | None = None, proof: str | None = None, gate_passed: bool | None = None,
    log_path: str | None = None, reason: str | None = None, extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    s = " ".join(str(summary).split())
    if len(s) > SUMMARY_CAP:
        s = s[: SUMMARY_CAP - 1] + "…"
    out: dict[str, Any] = {
        "schema": SCHEMA_VERSION, "ok": bool(ok), "verb": verb, "task": task, "state": state,
        "exit_code": exit_code, "head": head, "served_model": served_model, "served_vendor": served_vendor,
        "proof": proof, "gate_passed": gate_passed, "summary": s, "log_path": log_path, "reason": reason,
    }
    if extra:
        for k, v in extra.items():
            if k not in _RESERVED_KEYS:
                out[k] = v
    return out


def _split_check(check_cmd: str | list[str] | None) -> list[str] | None:
    if not check_cmd:
        return None
    if isinstance(check_cmd, list):
        return [str(x) for x in check_cmd]
    return [tok.strip('"') if os.name == "nt" and len(tok) >= 2 and tok[0] == tok[-1] == '"' else tok
            for tok in shlex.split(check_cmd, posix=(os.name != "nt"))]


def _resolve_not_vendor(store: Store, spec: dict[str, Any]) -> tuple[str | None, str | None]:
    if spec.get("not_vendor"):
        return str(spec["not_vendor"]).strip().lower(), None
    ref_id = spec.get("not_vendor_of")
    if ref_id is None:
        return None, None
    row = store.query_one("SELECT vendor, proof FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (int(ref_id),))
    if not row or row["proof"] != "reported" or not row["vendor"]:
        return None, f"cannot enforce not_vendor_of t-{ref_id}: predecessor served vendor unverified"
    return str(row["vendor"]).strip().lower(), None


def _recover_prev_session(store: Store, task: dict[str, Any]) -> dict[str, Any]:
    sj: dict[str, Any] = {}
    if task.get("session_json"):
        try:
            raw = json.loads(task["session_json"])
            if isinstance(raw, dict):
                sj = raw
        except ValueError:
            pass
    if sj.get("session_id"):
        return sj
    row = store.query_one(
        "SELECT account, asked, effort_asked, resume_ref FROM attempt WHERE task = ? AND resume_ref IS NOT NULL ORDER BY id DESC LIMIT 1",
        (int(task["id"]),),
    )
    if row:
        spec = task.get("spec") or {}
        return {
            **sj,
            "cli": sj.get("cli") or spec.get("cli"),
            "account": sj.get("account") or row["account"],
            "session_id": row["resume_ref"],
            "model": sj.get("model") or row["asked"],
            "effort": sj.get("effort") or row["effort_asked"],
        }
    return sj


def _set_state_if_not_cancelled(
    store: Store, task_id: int, new_state: str, *, head: str | None = None, reason: str | None = None,
) -> str:
    with store.tx() as conn:
        row = conn.execute("SELECT state FROM task WHERE id = ?", (int(task_id),)).fetchone()
        if not row:
            return new_state
        if row["state"] == "cancelled" and new_state != "cancelled":
            return "cancelled"
        sets = ["state = ?"]
        vals: list[Any] = [new_state]
        if head is not None:
            sets.append("head = ?")
            vals.append(head)
        if reason is not None:
            sets.append("reason = ?")
            vals.append(reason)
        vals.append(int(task_id))
        conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE id = ?", tuple(vals))
        store.append_event("task.state", {"state": new_state, "head": head, "reason": reason}, task_id=int(task_id), conn=conn)
        return new_state


def _has_active_merge_claim(conn: Any, tid: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM lease WHERE resource = ? AND (indeterminate = 1 OR expires > ?)",
        (f"merge:{int(tid)}", now_ms()),
    ).fetchone() is not None


def _unresolved_task_reason(conn: Any, tid: int) -> str | None:
    return unresolved_task_attempt_reason(conn, int(tid))


def _cancel_task(store: Store, tid: int, reason: str = "cancelled by operator") -> dict[str, Any]:
    with store.tx() as conn:
        if _has_active_merge_claim(conn, tid):
            raise RuntimeError(f"merge in progress for t-{tid}; cannot cancel mid-merge")
    att = store.query_one("SELECT id FROM attempt WHERE task = ? AND ended IS NULL ORDER BY id DESC LIMIT 1", (tid,))
    if att:
        store.set_attempt_after_stop(int(att["id"]), {"mode": "cancel", "reason": reason})
        store.queue_control(tid, "cancel", "", attempt_id=int(att["id"]), require_live_attempt=True)
    cancelled_msgs = sum(1 for m in list_unread(store, tid) if cancel_message(store, int(m["id"])))
    store.set_task_state(tid, "cancelled", reason=reason)
    deps = store.query("SELECT task FROM task_after WHERE predecessor = ?", (tid,))
    blocked: list[int] = []
    for d in deps:
        dt = store.get_task(int(d["task"]))
        if dt and dt["state"] in ("queued", "held"):
            store.set_task_state(int(d["task"]), "held", reason=f"blocked: parent t-{tid} cancelled")
            blocked.append(int(d["task"]))
    return {"cancelled_mail": cancelled_msgs, "blocked_dependents": blocked}


def _update_task_spec(store: Store, tid: int, mutate: Any, *, conn: Any = None) -> dict[str, Any]:
    def _do(c: Any) -> dict[str, Any]:
        row = c.execute("SELECT spec_json FROM task WHERE id = ?", (int(tid),)).fetchone()
        sp = json.loads(row["spec_json"]) if (row and row["spec_json"]) else {}
        mutate(sp)
        c.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(sp), int(tid)))
        return sp

    if conn is not None:
        return _do(conn)
    with store.tx() as c:
        return _do(c)


def _finalize_owned_task_state(
    store: Store, task_id: int, attempt_id: int, new_state: str, *, head: str | None = None, reason: str | None = None,
) -> str:
    with store.tx() as conn:
        tr = conn.execute("SELECT state FROM task WHERE id = ?", (int(task_id),)).fetchone()
        if not tr:
            return new_state
        la = conn.execute("SELECT max(id) AS m FROM attempt WHERE task = ?", (int(task_id),)).fetchone()
        ar = conn.execute("SELECT after_stop FROM attempt WHERE id = ?", (int(attempt_id),)).fetchone()
        if tr["state"] != "running" or int((la["m"] if la else 0) or 0) != int(attempt_id) or (ar and ar["after_stop"]):
            return str(tr["state"])
        sets = ["state = ?"]
        vals: list[Any] = [new_state]
        if head is not None:
            sets.append("head = ?")
            vals.append(head)
        if reason is not None:
            sets.append("reason = ?")
            vals.append(reason)
        vals.append(int(task_id))
        conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE id = ? AND state = 'running'", tuple(vals))
        store.append_event("task.state", {"state": new_state, "head": head, "reason": reason}, task_id=int(task_id), conn=conn)
        return new_state


def _finish_attempt_state(
    store: Store, task_id: int, attempt_id: int, fallback_state: str, reason: str, *, head: str | None = None,
) -> str:
    arow = store.query_one("SELECT after_stop FROM attempt WHERE id = ?", (int(attempt_id),))
    if arow and arow["after_stop"]:
        return _apply_after_stop(store, task_id, attempt_id, fallback_state, reason)
    return _finalize_owned_task_state(store, task_id, attempt_id, fallback_state, head=head, reason=reason)


def _apply_after_stop(store: Store, task_id: int, attempt_id: int, fallback_state: str, reason: str) -> str:
    with store.tx() as conn:
        arow = conn.execute("SELECT after_stop FROM attempt WHERE id = ?", (int(attempt_id),)).fetchone()
        conn.execute("UPDATE attempt SET after_stop = NULL WHERE id = ?", (int(attempt_id),))
    disp: dict[str, Any] = {}
    if arow and arow["after_stop"]:
        try:
            disp = json.loads(arow["after_stop"])
        except ValueError:
            disp = {}
    mode = str(disp.get("mode") or "")
    note = str(disp.get("note") or "").strip()
    if mode == "cancel":
        _cancel_task(store, task_id, str(disp.get("reason") or reason))
        return "cancelled"
    if mode == "resume":
        _update_task_spec(store, task_id, lambda sp: sp.__setitem__("resume", True))
        if note:
            send_message(store, "operator", task_id, note[:MAX_MESSAGE_CHARS])
        return _set_state_if_not_cancelled(store, task_id, "queued", reason="stopped and requeued resume")
    if mode == "fresh":
        def _clear_res(sp: dict[str, Any]) -> None:
            sp.pop("resume", None)
            sp.pop("resume_ref", None)
        _update_task_spec(store, task_id, _clear_res)
        if note:
            send_message(store, "operator", task_id, note[:MAX_MESSAGE_CHARS])
        return _set_state_if_not_cancelled(store, task_id, "queued", reason="stopped and requeued fresh")
    if mode == "hold":
        return _set_state_if_not_cancelled(store, task_id, "held", reason="stopped by operator")
    return _set_state_if_not_cancelled(store, task_id, fallback_state, reason=reason)


def execute_task(
    store: Store, task_id: int, state_root: Path, *, repo_cwd: Path | None = None, full: bool = False,
) -> dict[str, Any]:
    task = store.get_task(task_id)
    if not task:
        return compact("run", ok=False, task=task_id, summary=f"task {task_id} not found")

    spec = dict(task["spec"])
    # Validate explicit resume_ref (even empty string "") and full session route BEFORE admission!
    prev_sess = _recover_prev_session(store, task)
    resume_ref: str | None = None
    if "resume_ref" in spec and spec["resume_ref"] is not None:
        try:
            resume_ref = validate_resume_ref(str(spec["resume_ref"]))
        except ValueError as exc:
            msg = str(exc)
            store.set_task_state(task_id, "held", reason=msg)
            return compact("run", ok=False, task=task_id, state="held", summary=msg, reason=msg)
    elif spec.get("resume"):
        resume_ref = prev_sess.get("session_id")
        if not resume_ref:
            msg = "resume requested but task has no recorded session_id"
            store.set_task_state(task_id, "held", reason=msg)
            return compact("run", ok=False, task=task_id, state="held", summary=msg, reason=msg)
        try:
            resume_ref = validate_resume_ref(str(resume_ref))
        except ValueError as exc:
            msg = str(exc)
            store.set_task_state(task_id, "held", reason=msg)
            return compact("run", ok=False, task=task_id, state="held", summary=msg, reason=msg)

    if resume_ref:
        # Strict route for EVERY resume (even without prior task metadata) — never cross-vendor fallback!
        route_updates: dict[str, Any] = {"strict_route": True}
        if prev_sess:
            prev_cli = prev_sess.get("cli")
            if prev_cli and spec.get("cli") and spec["cli"] != prev_cli:
                msg = f"incompatible resume cli: asked={spec['cli']!r} session={prev_cli!r}"
                store.set_task_state(task_id, "held", reason=msg)
                return compact("run", ok=False, task=task_id, state="held", summary=msg, reason=msg)
            if prev_sess.get("account") and spec.get("account") and spec["account"] != prev_sess["account"]:
                msg = f"incompatible resume account: asked={spec['account']!r} session={prev_sess['account']!r}"
                store.set_task_state(task_id, "held", reason=msg)
                return compact("run", ok=False, task=task_id, state="held", summary=msg, reason=msg)
            if prev_cli and not spec.get("cli"):
                spec["cli"] = route_updates["cli"] = prev_cli
            if prev_sess.get("account") and not spec.get("account"):
                spec["account"] = route_updates["account"] = prev_sess["account"]
            if prev_sess.get("model") and not spec.get("model"):
                spec["model"] = route_updates["model"] = prev_sess["model"]
            if prev_sess.get("effort") and not spec.get("effort"):
                spec["effort"] = route_updates["effort"] = prev_sess["effort"]
            if prev_sess.get("cwd") and not spec.get("cwd"):
                spec["cwd"] = route_updates["cwd"] = prev_sess["cwd"]
        spec["strict_route"] = True
        with store.tx() as conn:
            cur_raw = conn.execute("SELECT spec_json FROM task WHERE id = ?", (int(task_id),)).fetchone()
            cur_sp = json.loads(cur_raw["spec_json"]) if cur_raw else {}
            cur_sp.update(route_updates)
            conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(cur_sp), int(task_id)))

    excl_vendor, excl_err = _resolve_not_vendor(store, spec)
    if excl_err:
        store.set_task_state(task_id, "held", reason=excl_err)
        return compact("run", ok=False, task=task_id, state="held", summary=excl_err, reason=excl_err)
    if excl_vendor:
        spec["not_vendor"] = excl_vendor
        with store.tx() as conn:
            cur_raw = conn.execute("SELECT spec_json FROM task WHERE id = ?", (int(task_id),)).fetchone()
            cur_sp = json.loads(cur_raw["spec_json"]) if cur_raw else {}
            cur_sp["not_vendor"] = excl_vendor
            conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(cur_sp), int(task_id)))

    if spec.get("exact_model") and not spec.get("model"):
        msg = "exact_model=True requires an explicit model"
        store.set_task_state(task_id, "held", reason=msg)
        return compact("run", ok=False, task=task_id, state="held", summary=msg, reason=msg)

    sup = process_birth_token(os.getpid()) or f"pid:{os.getpid()}"
    decision, attempt_id, _fence = admit_and_reserve(store, task_id, sup)
    if decision.action != "admit" or attempt_id is None:
        return compact(
            "run", ok=False, task=task_id,
            state=task["state"] if decision.action == "wait" else "held",
            summary=f"{decision.action}: {decision.reason}", reason=decision.reason,
        )

    model_extra: dict[str, Any] = {}
    review_wt: Path | None = None
    review_base_repo: Path | None = None
    wt_lease_held = False
    try:
        account = next((a for a in store.list_accounts() if a["alias"] == decision.account), None)
        if not account:
            raise RuntimeError("admitted account disappeared")

        acct_home = account["profile"] if (account["profile"] and not str(account["profile"]).startswith("default")) else None
        mism_err: str | None = None
        mism_msg = ""
        if resume_ref:
            exp_cli = prev_sess.get("cli") or spec.get("cli") or decision.cli
            exp_acct = prev_sess.get("account") or spec.get("account") or decision.account
            if exp_cli and account["cli"] != exp_cli:
                mism_err, mism_msg = "incompatible_resume_cli", f"incompatible resume cli: expected={exp_cli!r} got={account['cli']!r}"
            elif exp_acct and account["alias"] != exp_acct:
                mism_err, mism_msg = "incompatible_resume_account", f"incompatible resume account: expected={exp_acct!r} got={account['alias']!r}"
            elif prev_sess and "home" in prev_sess and (prev_sess.get("home") or None) != (acct_home or None):
                mism_err, mism_msg = "incompatible_resume_home", f"incompatible resume account home: expected={prev_sess.get('home')!r} got={acct_home!r}"
        elif decision.cli and account["cli"] != decision.cli:
            mism_err, mism_msg = "account_cli_changed", f"reserved account cli changed: expected={decision.cli!r} got={account['cli']!r}"
        if mism_err is not None:
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET ended = ?, error = ?, phase = 'failed' WHERE id = ?", (now_ms(), mism_err, attempt_id))
                store.expire_attempt_controls(attempt_id, forward_steers_to_mail=True, conn=conn)
                store.append_event(
                    "attempt.end",
                    {"attempt_id": attempt_id, "ok": False, "error": mism_err, "phase": "failed",
                     "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False},
                    task_id=task_id, conn=conn,
                )
            release_leases(store, attempt_id)
            final_st = _finish_attempt_state(store, task_id, attempt_id, "held", mism_msg)
            return compact("run", ok=False, task=task_id, state=final_st, summary=mism_msg, reason=mism_err)
        dm = probe_cli_default_model(account["cli"], acct_home)
        cli_default = dm["model"]
        policy = account.get("policy") or {}
        asked_model = spec.get("model") or policy.get("pinned_model") or None
        used_policy_pin = (not spec.get("model")) and bool(policy.get("pinned_model"))
        pinned_at = policy.get("pinned_at") if used_policy_pin else spec.get("pinned_at")
        require_date = used_policy_pin or (spec.get("model_source") == "preset") or ("pinned_at" in spec)
        max_age = int((policy.get("pin_max_age_days") if used_policy_pin else spec.get("pin_max_age_days")) or DEFAULT_PIN_MAX_AGE_DAYS)
        model_warnings = check_model_pin_freshness(
            asked_model, pinned_at, cli=account["cli"], cli_default=cli_default,
            max_age_days=max_age, require_date=require_date,
        )
        if model_warnings:
            store.append_event(
                "model.pin_warning",
                {"asked": asked_model, "cli_default": cli_default, "warnings": model_warnings, "account": account["alias"]},
                task_id=task_id,
            )
        if asked_model:
            model_extra["asked_model"] = asked_model
        if cli_default:
            model_extra["cli_default_model"] = cli_default
        if model_warnings:
            model_extra["warnings"] = model_warnings

        write_mode = bool(spec.get("write"))
        role = str(spec.get("role") or "maker")
        base_cwd = Path(repo_cwd or spec.get("cwd") or Path.cwd()).resolve()
        run_cwd = base_cwd
        base_sha: str | None = None

        pred_sha: str | None = None
        if not write_mode and role == "review" and task.get("after"):
            for pred_id in task["after"]:
                pr = store.query_one("SELECT head FROM task WHERE id = ?", (int(pred_id),))
                if pr and pr["head"]:
                    pred_sha = str(pr["head"])
                    break
        will_create_review_wt = bool(pred_sha and (base_cwd / ".git").exists())
        needs_containment = bool(
            write_mode or will_create_review_wt or resume_ref or spec.get("resumable") or spec.get("live_steer")
            or str(spec.get("permission") or "") not in ("", "read-only")
        )
        if sys.platform == "linux" and needs_containment and not containment_available():
            msg = "Linux user systemd manager unavailable (systemd-run --user --scope required for write, review worktree, resumable, live-steer, or session tasks)"
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET ended = ?, error = 'containment_unavailable', phase = 'failed' WHERE id = ?", (now_ms(), attempt_id))
                store.expire_attempt_controls(attempt_id, forward_steers_to_mail=True, conn=conn)
                store.append_event(
                    "attempt.end",
                    {"attempt_id": attempt_id, "ok": False, "error": "containment_unavailable", "phase": "failed",
                     "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False},
                    task_id=task_id, conn=conn,
                )
            release_leases(store, attempt_id)
            final_st = _finish_attempt_state(store, task_id, attempt_id, "held", msg)
            return compact("run", ok=False, task=task_id, state=final_st, summary=msg, reason="containment_unavailable")

        if write_mode:
            saved_wt = Path(task["worktree"]).resolve() if task.get("worktree") else None
            if saved_wt and saved_wt.exists():
                run_cwd = saved_wt
                try:
                    base_sha = git_head(run_cwd)
                except Exception:
                    base_sha = None
            else:
                run_cwd, _branch, base_sha = create_worktree(base_cwd, state_root, f"t{task_id}-a{attempt_id}")
            wt_lease_held = True
        elif role == "review" and task.get("after"):
            # Independent review: bind cleanly to detached predecessor commit (Seat 3 High #12)
            if pred_sha and (base_cwd / ".git").exists():
                review_wt, _, base_sha = create_worktree(base_cwd, state_root, f"rev-t{task_id}-a{attempt_id}", base_ref=pred_sha, detached=True)
                review_base_repo = base_cwd
                run_cwd = review_wt
            elif (base_cwd / ".git").exists():
                try:
                    base_sha = git_head(base_cwd)
                except Exception:
                    base_sha = None
        elif (base_cwd / ".git").exists():
            try:
                base_sha = git_head(base_cwd)
            except Exception:
                base_sha = None

        logs_dir = state_root / "logs"
        check_argv = _split_check(spec.get("check"))
        msgs = pull_unread(store, task_id)
        prompt = str(spec.get("prompt") or "")
        if resume_ref or task.get("dirty_files"):
            facts = f"head={str(task.get('head') or base_sha or 'none')[:12]}, dirty_files={task.get('dirty_files') or 0}"
            if write_mode:
                facts += f", worktree={run_cwd}"
            prompt = f"<store_facts>Previous attempt context: {facts}. Verify disk state before trusting memory.</store_facts>\n\n{prompt}"
        if msgs:
            inbox_block = "\n".join(f"[m{m['id']} from {m['sender']}]: {m['body']}" for m in msgs)
            prompt = f"<inbox>\n{inbox_block}\n</inbox>\n\n{prompt}"

        # Inject predecessor summaries ONLY for synthesis tasks — never maker prose to reviewers!
        if role == "synth" and task.get("after"):
            blocks = []
            for pred_id in task["after"]:
                pa = store.query_one("SELECT result_json, head, vendor, proof FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (int(pred_id),))
                if pa:
                    rj = json.loads(pa["result_json"]) if pa["result_json"] else {}
                    blocks.append(f"[t-{pred_id} head={str(pa['head'] or '')[:12]} vendor={pa['vendor'] or 'unknown'}({pa['proof']})]: {rj.get('summary','')}")
            if blocks:
                prompt = "<predecessors>\n" + "\n".join(blocks) + "\n</predecessors>\n\n" + prompt

        permission = str(spec.get("permission") or ("write" if write_mode else "read-only"))
        resumable = bool(spec.get("resumable") or spec.get("live_steer") or resume_ref)
        live_steer = bool(spec.get("live_steer"))
        ruling_rev = int(task.get("ruling_rev") or 0)
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET ruling_rev = ? WHERE id = ?", (ruling_rev, attempt_id))
        if write_mode:
            known_d, lines_d = dirty_status_checked(run_cwd)
            store.record_task_session(task_id, prev_sess or {"cli": account["cli"], "account": account["alias"], "cwd": str(run_cwd)},
                                      worktree=str(run_cwd), dirty_files=len(lines_d) if known_d else task.get("dirty_files"))

        if str(spec.get("prompt") or "").strip():
            try:
                if store.query_one("SELECT 1 FROM dialogue WHERE task = ? AND role = 'user'", (int(task_id),)) is None:
                    store.append_dialogue(task_id, "user", str(spec["prompt"]), attempt_id=attempt_id)
            except Exception:
                pass

        res = run_attempt(
            store, task_id, account, prompt, run_cwd, logs_dir,
            permission=permission, model=asked_model, effort=spec.get("effort"),
            wall_timeout_s=float(spec.get("timeout_s") or 1800.0), base_sha=base_sha,
            attempt_id=attempt_id, resume_ref=resume_ref, resumable=resumable,
            live_steer=live_steer, exact_model=bool(spec.get("exact_model")),
            verify_model_on_first_event=bool(resume_ref and asked_model),
            release_worktree_lease=not write_mode,
            require_containment=needs_containment,
        )

        # Preserve prior valid session_id if this failed attempt captured none!
        final_sid = res.get("session_id") or resume_ref or prev_sess.get("session_id")
        if final_sid:
            sess_rec = {
                "cli": account["cli"], "account": account["alias"], "home": acct_home,
                "cwd": str(run_cwd), "session_id": final_sid,
                "model": asked_model or res.get("served_model") or prev_sess.get("model"),
                "effort": spec.get("effort") or res.get("effort_served") or prev_sess.get("effort"),
                "permission": permission,
            }
        else:
            sess_rec = prev_sess
        known_d, lines_d = dirty_status_checked(run_cwd) if write_mode else (True, [])
        d_files = len(lines_d) if known_d else int(task.get("dirty_files") or 0)
        if sess_rec or write_mode:
            store.record_task_session(task_id, sess_rec, worktree=str(run_cwd) if write_mode else None, dirty_files=d_files)
        if final_sid:
            model_extra["resume_ref"] = final_sid
        if res.get("uncontained_fallback"):
            model_extra["cleanup_verified"] = False
            model_extra["contained"] = bool(res.get("contained", False))
            model_extra["uncontained_fallback"] = True

        if res.get("cleanup_verified") is False and not res.get("uncontained_fallback"):
            orig_err = res.get("error_kind") or "cleanup_unverified"
            unk_reason = f"cleanup_unverified: {orig_err}" if orig_err != "cleanup_unverified" else "cleanup_unverified"
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET after_stop = NULL WHERE id = ?", (int(attempt_id),))
                la = conn.execute("SELECT max(id) AS m FROM attempt WHERE task = ?", (int(task_id),)).fetchone()
                if int((la["m"] if la else 0) or 0) == int(attempt_id):
                    conn.execute("UPDATE task SET state = 'unknown', reason = ? WHERE id = ?", (unk_reason, int(task_id)))
                    store.append_event("task.state", {"state": "unknown", "reason": unk_reason}, task_id=int(task_id), conn=conn)
                    final_st = "unknown"
                else:
                    tr_cur = conn.execute("SELECT state FROM task WHERE id = ?", (int(task_id),)).fetchone()
                    final_st = str(tr_cur["state"]) if tr_cur else "unknown"
            return compact(
                "run", ok=False, task=task_id, state=final_st, exit_code=res.get("exit_code"),
                served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof"), summary=res.get("summary") or unk_reason,
                log_path=res.get("log_path"), reason=orig_err,
                extra={
                    **model_extra,
                    "cleanup_verified": False,
                    "contained": bool(res.get("contained", False)),
                    "uncontained_fallback": False,
                },
            )

        arow = store.query_one("SELECT after_stop FROM attempt WHERE id = ?", (int(attempt_id),))
        if arow and arow["after_stop"]:
            ek = res.get("error_kind") or "stopped_by_operator"
            fb = "cancelled" if ek == "cancelled_by_operator" else "held"
            final_st = _apply_after_stop(store, task_id, attempt_id, fb, ek)
            return compact("run", ok=False, task=task_id, state=final_st, exit_code=res.get("exit_code"),
                           summary=res.get("summary") or "stopped by operator", log_path=res.get("log_path"),
                           reason=ek, extra={**model_extra, "dirty_files": d_files, **({"worktree": str(run_cwd)} if write_mode else {})})

        if not res["ok"]:
            if res.get("failure_excerpt") and res["failure_excerpt"] != (res.get("summary") or ""):
                model_extra["excerpt"] = res["failure_excerpt"]
            ek = res.get("error_kind") or "attempt failed"
            if ek == "cancelled_by_operator":
                final_st = _apply_after_stop(store, task_id, attempt_id, "cancelled", "cancelled by operator")
                return compact("run", ok=False, task=task_id, state=final_st, exit_code=res.get("exit_code"),
                               summary=res.get("summary") or "cancelled", log_path=res.get("log_path"),
                               reason=ek, extra={**model_extra, "dirty_files": d_files, **({"worktree": str(run_cwd)} if write_mode else {})})
            if ek == "interrupted_by_operator":
                final_st = _apply_after_stop(store, task_id, attempt_id, "held", "interrupted by operator")
                return compact("run", ok=False, task=task_id, state=final_st, exit_code=res.get("exit_code"),
                               summary=res.get("summary") or "interrupted", log_path=res.get("log_path"),
                               reason=ek, extra={**model_extra, "dirty_files": d_files, **({"worktree": str(run_cwd)} if write_mode else {})})
            if ek == "cleanup_unverified":
                final_st = _finalize_owned_task_state(store, task_id, attempt_id, "unknown", reason=ek)
                return compact(
                    "run", ok=False, task=task_id, state=final_st, exit_code=res.get("exit_code"),
                    served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                    proof=res.get("proof"), summary=res.get("summary") or ek,
                    log_path=res.get("log_path"), reason=ek, extra=model_extra or None,
                )
            if ek == "containment_unavailable":
                final_st = _finalize_owned_task_state(store, task_id, attempt_id, "held", reason=ek)
                return compact(
                    "run", ok=False, task=task_id, state=final_st,
                    summary=res.get("summary") or ek, reason=ek, extra=model_extra or None,
                )
            final_st = _finalize_owned_task_state(store, task_id, attempt_id, "failed", reason=ek)
            return compact(
                "run", ok=False, task=task_id, state=final_st, exit_code=res.get("exit_code"),
                served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof"), summary=res.get("summary") or "attempt failed",
                log_path=res.get("log_path"), reason=ek, extra=model_extra or None,
            )

        if spec.get("exact_model") and spec.get("model"):
            if res.get("proof") != "reported" or res.get("served_model") != spec["model"]:
                msg = f"exact_model mismatch: asked={spec['model']!r} served={res.get('served_model')!r} proof={res.get('proof')!r}"
                final_st = _finalize_owned_task_state(store, task_id, attempt_id, "failed", reason=msg)
                return compact("run", ok=False, task=task_id, state=final_st,
                               served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                               proof=res.get("proof"), summary=msg, reason=msg, log_path=res.get("log_path"),
                               extra=model_extra or None)

        if excl_vendor:
            if res.get("proof") != "reported" or not res.get("served_vendor"):
                msg = f"independence unverified (served vendor proof={res.get('proof')!r})"
                final_st = _finalize_owned_task_state(store, task_id, attempt_id, "unverified", reason=msg)
                return compact("run", ok=False, task=task_id, state=final_st,
                               served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                               proof=res.get("proof"), summary=msg, reason=msg, log_path=res.get("log_path"),
                               extra=model_extra or None)
            if str(res["served_vendor"]).lower() == excl_vendor:
                msg = f"independence violated: served vendor {res['served_vendor']!r} matches excluded {excl_vendor!r}"
                final_st = _finalize_owned_task_state(store, task_id, attempt_id, "failed", reason=msg)
                return compact("run", ok=False, task=task_id, state=final_st,
                               served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                               proof=res.get("proof"), summary=msg, reason=msg, log_path=res.get("log_path"),
                               extra=model_extra or None)

        head_sha = base_sha
        if write_mode:
            head_sha = commit_all(run_cwd, f"summon: task t-{task_id}")
            if base_sha and head_sha and base_sha != head_sha:
                ds = diff_stat(run_cwd, base_sha, head_sha)
                if ds:
                    model_extra["diff"] = ds
            known_after, lines_after = dirty_status_checked(run_cwd)
            if known_after:
                d_files = len(lines_after)
                store.record_task_session(task_id, sess_rec, worktree=str(run_cwd), dirty_files=d_files)
        if head_sha:
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET head = ? WHERE id = ?", (head_sha, attempt_id))

        if check_argv:
            if spec.get("red_first") and base_sha and write_mode:
                red_wt, _, _ = create_worktree(base_cwd, state_root, f"t{task_id}-red", base_ref=base_sha, detached=True)
                try:
                    red = run_check(store, attempt_id, check_argv, red_wt, logs_dir,
                                    stage="base_red", sha=base_sha, expect_nonzero=True, ruling_rev=ruling_rev)
                finally:
                    remove_worktree(base_cwd, red_wt, force=True)
                if not red["passed"] or red["exit_code"] == 124:
                    msg = f"red_first failed: base check exit={red['exit_code']} on {base_sha[:12]}"
                    final_st = _finish_attempt_state(store, task_id, attempt_id, "failed", msg, head=head_sha)
                    r_extra = dict(model_extra)
                    if red.get("failure_excerpt"):
                        r_extra["excerpt"] = red["failure_excerpt"]
                    return compact("run", ok=False, task=task_id, state=final_st, exit_code=red["exit_code"],
                                   head=head_sha, gate_passed=False, summary=msg, log_path=red["log_path"],
                                   reason=msg, extra=r_extra or None)

            chk = run_check(store, attempt_id, check_argv, run_cwd, logs_dir, stage="head_green", sha=head_sha, ruling_rev=ruling_rev)
            gate_passed = bool(chk["passed"])
            target_st = "ready" if gate_passed else "failed"
            final_st = _finish_attempt_state(store, task_id, attempt_id, target_st,
                                             None if gate_passed else f"check failed (exit {chk['exit_code']})", head=head_sha)
            extra = dict(model_extra)
            if not gate_passed and chk.get("failure_excerpt"):
                extra["excerpt"] = chk["failure_excerpt"]
            if full:
                extra["output"] = res.get("full_text")
            return compact(
                "run", ok=gate_passed and final_st == target_st, task=task_id, state=final_st, exit_code=chk["exit_code"],
                head=head_sha, served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof"), gate_passed=gate_passed,
                summary=res.get("summary") or ("gate passed" if gate_passed else "gate failed"),
                log_path=chk["log_path"], extra=extra or None,
            )

        target_st = "done" if not write_mode else "unverified"
        final_st = _finish_attempt_state(store, task_id, attempt_id, target_st,
                                         None if not write_mode else "no --check defined", head=head_sha)
        extra = dict(model_extra)
        if full:
            extra["output"] = res.get("full_text")
        return compact(
            "run", ok=final_st == target_st, task=task_id, state=final_st, exit_code=res.get("exit_code"),
            head=head_sha, served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
            proof=res.get("proof"), gate_passed=None,
            summary=res.get("summary") or f"completed ({final_st})",
            log_path=res.get("log_path"), extra=extra or None,
        )
    except Exception as exc:
        err = f"execution_error: {str(exc)[:180]}"
        ar_exc = store.query_one("SELECT phase FROM attempt WHERE id = ?", (int(attempt_id),))
        with store.tx() as conn:
            cur_exc = conn.execute("UPDATE attempt SET ended = ?, error = ?, phase = 'failed' WHERE id = ? AND ended IS NULL", (now_ms(), err, attempt_id))
            store.expire_attempt_controls(attempt_id, forward_steers_to_mail=True, conn=conn)
            if cur_exc.rowcount == 1:
                store.append_event(
                    "attempt.end",
                    {"attempt_id": attempt_id, "ok": False, "error": err, "phase": "failed",
                     "spawned": False, "cleanup_verified": None, "contained": False, "uncontained_fallback": False},
                    task_id=task_id, conn=conn,
                )
        if ar_exc and ar_exc["phase"] == "cleanup_unverified":
            unk_reason = f"cleanup_unverified: {err}"
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET after_stop = NULL WHERE id = ?", (int(attempt_id),))
                la = conn.execute("SELECT max(id) AS m FROM attempt WHERE task = ?", (int(task_id),)).fetchone()
                if int((la["m"] if la else 0) or 0) == int(attempt_id):
                    conn.execute("UPDATE task SET state = 'unknown', reason = ? WHERE id = ?", (unk_reason, int(task_id)))
                    store.append_event("task.state", {"state": "unknown", "reason": unk_reason}, task_id=int(task_id), conn=conn)
                    final_st = "unknown"
                else:
                    tr_cur = conn.execute("SELECT state FROM task WHERE id = ?", (int(task_id),)).fetchone()
                    final_st = str(tr_cur["state"]) if tr_cur else "unknown"
            return compact("run", ok=False, task=task_id, state=final_st, summary=err, reason=err,
                           extra={"cleanup_verified": False})
        final_st = _finish_attempt_state(store, task_id, attempt_id, "failed", err)
        return compact("run", ok=False, task=task_id, state=final_st, summary=err, reason=err)
    finally:
        if wt_lease_held:
            release_leases(store, attempt_id)
        if review_wt is not None and review_base_repo is not None:
            remove_worktree(review_base_repo, review_wt, force=True)


def _run_wave_parallel(state_root: Path, max_workers: int, *, full: bool = False) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    max_w = max(1, int(max_workers))
    inflight: dict[Any, int] = {}
    skip_ids: set[int] = set()
    queued_retries: dict[int, int] = {}
    max_dispatches = max(1000, max_w * 64)

    def _worker(tid: int) -> dict[str, Any]:
        with open_store(state_root) as wst:
            return execute_task(wst, tid, state_root, full=full)

    with open_store(state_root) as main_st, ThreadPoolExecutor(max_workers=max_w) as pool:
        idx = 0
        while True:
            while len(inflight) < max_w and idx < max_dispatches:
                busy_ids = set(inflight.values())
                queue = [
                    q for q in pick_next_queued(main_st, dispatch_index=idx)
                    if int(q["id"]) not in busy_ids and int(q["id"]) not in skip_ids
                ]
                if not queue:
                    break
                tid = int(queue[0]["id"])
                inflight[pool.submit(_worker, tid)] = tid
                idx += 1
            if not inflight:
                break
            done_futs, _ = wait(inflight.keys(), return_when=FIRST_COMPLETED)
            for fut in done_futs:
                tid = inflight.pop(fut)
                res = fut.result()
                results.append(res)
                if res["state"] == "held":
                    skip_ids.add(tid)
                elif res["state"] == "queued":
                    queued_retries[tid] = queued_retries.get(tid, 0) + 1
                    skip_ids.add(tid)
                else:
                    skip_ids = {t for t in skip_ids if queued_retries.get(t, 99) >= 2}
    return results


_IMPORT_BOOL_KEYS = (
    "write", "resumable", "live_steer", "exact_model", "side_effects", "requires_paid", "red_first",
)


def import_wave_jsonl(store: Store, jsonl_path: Path, default_cwd: Path) -> list[int]:
    rows: list[tuple[int, dict[str, Any]]] = []
    for line_no, ln in enumerate(jsonl_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not ln.strip():
            continue
        try:
            item = json.loads(ln)
        except json.JSONDecodeError as exc:
            raise _ArgTypeError(f"row {line_no}: invalid JSON: {exc.msg}") from exc
        if not isinstance(item, dict):
            raise _ArgTypeError(f"row {line_no}: expected JSON object, got {type(item).__name__}")
        for bk in _IMPORT_BOOL_KEYS:
            val = item.get(bk)
            if val is not None and not isinstance(val, bool):
                raise _ArgTypeError(
                    f"row {line_no}: invalid boolean for {bk!r}: expected true or false, got {type(val).__name__}"
                )
        for ik in ("priority", "due"):
            val = item.get(ik)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int)):
                raise _ArgTypeError(
                    f"row {line_no}: invalid integer for {ik!r}: expected int, got {type(val).__name__}"
                )
        raw_after = item.get("after")
        if raw_after is not None and not isinstance(raw_after, list):
            raise _ArgTypeError(f"row {line_no}: invalid 'after': expected list, got {type(raw_after).__name__}")
        rows.append((line_no, item))

    key_to_id: dict[str, int] = {}
    created: list[int] = []
    with store.tx() as conn:
        existing_ids = {int(r["id"]) for r in conn.execute("SELECT id FROM task").fetchall()}
        seen_keys: set[str] = set()

        def _check_ref(val: Any, field: str, line_no: int) -> None:
            if isinstance(val, bool):
                raise _ArgTypeError(f"row {line_no}: invalid {field} reference {val!r}")
            if isinstance(val, int):
                if val not in existing_ids:
                    raise _ArgTypeError(f"row {line_no}: unknown {field} reference {val!r}")
                return
            if isinstance(val, str):
                if val in seen_keys or (val.isdigit() and int(val) in existing_ids):
                    return
                raise _ArgTypeError(f"row {line_no}: unknown {field} reference {val!r}")
            raise _ArgTypeError(f"row {line_no}: invalid {field} reference {val!r}")

        for line_no, item in rows:
            for dep in (item.get("after") or []):
                _check_ref(dep, "after", line_no)
            if item.get("parent") is not None:
                _check_ref(item["parent"], "parent", line_no)
            if item.get("not_vendor_of") is not None:
                _check_ref(item["not_vendor_of"], "not_vendor_of", line_no)
            if item.get("id"):
                seen_keys.add(str(item["id"]))

        for _line_no, item in rows:
            raw_after = item.get("after") or []
            resolved_after = [key_to_id[a] if isinstance(a, str) and a in key_to_id else int(a) for a in raw_after]
            parent_raw = item.get("parent")
            parent_id = (
                key_to_id[parent_raw] if isinstance(parent_raw, str) and parent_raw in key_to_id
                else (int(parent_raw) if parent_raw is not None else None)
            )
            nv_raw = item.get("not_vendor_of")
            nv_id = (
                key_to_id[nv_raw] if isinstance(nv_raw, str) and nv_raw in key_to_id
                else (int(nv_raw) if nv_raw is not None else None)
            )
            spec: dict[str, Any] = {
                "title": item.get("title") or item.get("id"),
                "prompt": item.get("prompt", ""),
                "cwd": str(Path(item.get("cwd") or default_cwd).resolve()),
                "write": bool(item.get("write") is True),
                "check": item.get("check"),
                "cli": item.get("cli"),
                "account": item.get("account"),
                "model": item.get("model"),
                "role": item.get("role") or "maker",
                "not_vendor": item.get("not_vendor"),
                "not_vendor_of": nv_id,
            }
            for opt_key in ("pinned_at", "pin_max_age_days", "model_source", "resumable", "live_steer", "effort",
                            "resume_ref", "exact_model", "side_effects", "requires_paid", "red_first"):
                if item.get(opt_key) is not None:
                    spec[opt_key] = item[opt_key]
            tid = store.add_task(
                spec, after=resolved_after, parent=parent_id,
                priority=int(item.get("priority") or 0), due=item.get("due"), conn=conn,
            )
            if item.get("id"):
                key_to_id[str(item["id"])] = tid
            created.append(tid)
    return created


def compute_next_actions(store: Store, task: dict[str, Any], att: dict[str, Any] | None, eligible: int) -> list[str]:
    tid = int(task["id"])
    state = str(task.get("state") or "")
    steer_mode = str((att or {}).get("steer_mode") or "none")
    if state == "running":
        acts = ["wait"]
        if steer_mode in ("live", "next_turn"):
            acts.append(f"send {tid} --now")
        acts.extend([f"task stop {tid}", f"task cancel {tid}"])
        return acts
    if state == "queued":
        return [f"run --all", f"task assign {tid}", f"task cancel {tid}"] if eligible > 0 else [f"task assign {tid}", f"task hold {tid}", f"task cancel {tid}"]
    if state == "held":
        return [f'task reply {tid} --prompt "<ruling>"', f"task requeue {tid}", f"task assign {tid}", f"task cancel {tid}"]
    if state == "unknown":
        return [f"task reconcile {tid}", f"task cancel {tid}"]
    if state == "failed":
        return [f"task requeue {tid}", f"task assign {tid}", f"task stop {tid} --fresh", f"task cancel {tid}"]
    if state == "ready":
        rec = store.query_one(
            "SELECT r.ruling_rev FROM gate_receipt r JOIN attempt a ON a.id = r.attempt WHERE a.task = ? AND r.stage='head_green' AND r.exit_code=0 ORDER BY r.id DESC LIMIT 1",
            (tid,),
        )
        fresh_ok = bool(rec and int(rec["ruling_rev"] or 0) == int(task.get("ruling_rev") or 0))
        return ([f"task accept {tid}", f"gate {tid} --merge", f'send {tid} "<msg>"'] if fresh_ok else [f"gate {tid}", f'send {tid} "<msg>"'])
    if state == "unverified":
        return [f"gate {tid}", f'send {tid} "<msg>"']
    return []


def task_status_record(store: Store, row: Any) -> dict[str, Any]:
    tid = int(row["id"])
    spec = json.loads(row["spec_json"])
    att = store.query_one("SELECT * FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
    att_d = dict(att) if att else None
    ts = now_ms()
    unread = store.query_one("SELECT COUNT(*) AS c FROM message WHERE recipient = ? AND ack IS NULL AND cancelled IS NULL", (tid,))
    after = [int(r["predecessor"]) for r in store.query("SELECT predecessor FROM task_after WHERE task = ? ORDER BY predecessor", (tid,))]
    sess = json.loads(row["session_json"]) if row["session_json"] else {}
    task_info = {"id": tid, "state": row["state"], "spec": spec, "due": row["due"], "after": after, "ruling_rev": row["ruling_rev"]}
    elig = count_eligible_accounts(store, task_info) if row["state"] in ("queued", "held") else None
    rec: dict[str, Any] = {
        "id": f"t-{tid}",
        "goal": str(spec.get("title") or spec.get("prompt") or "")[:64],
        "state": row["state"],
        "phase": (att_d["phase"] if (att_d and row["state"] == "running") else row["state"]),
    }
    if att_d and att_d.get("last_event_at"):
        rec["age_s"] = max(0, (ts - int(att_d["last_event_at"])) // 1000)
    if att_d and att_d.get("tool"):
        rec["tool"] = att_d["tool"]
    if att_d and row["state"] == "running":
        rec["child_alive"] = is_process_alive(att_d.get("pid"), att_d.get("birth"))
    if att_d:
        rec["account"] = att_d["account"]
        rec["steer_mode"] = att_d.get("steer_mode") or "none"
        if att_d.get("asked"):
            rec["model"] = att_d["asked"]
        if att_d.get("served") and att_d["served"] != att_d.get("asked"):
            rec["served"] = att_d["served"]
        if att_d.get("effort_asked") or sess.get("effort"):
            rec["effort"] = att_d.get("effort_asked") or sess.get("effort")
    cli_val = sess.get("cli") or spec.get("cli")
    if cli_val:
        rec["cli"] = cli_val
    live_ref = sess.get("session_id") or (att_d.get("resume_ref") if att_d else None)
    if live_ref:
        rec["resume_ref"] = live_ref
    if row["worktree"]:
        rec["worktree"] = row["worktree"]
    if row["head"]:
        rec["head"] = str(row["head"])[:12]
    if row["dirty_files"]:
        rec["dirty_files"] = int(row["dirty_files"])
    if unread and int(unread["c"]) > 0:
        rec["unread_mail"] = int(unread["c"])
    if row["due"]:
        rec["due"] = int(row["due"])
    if row["date_moves"]:
        rec["date_moves"] = int(row["date_moves"])
    if elig is not None:
        rec["eligible_accounts"] = elig
    if row["reason"]:
        rec["why"] = str(row["reason"])[:100]
    acts = compute_next_actions(store, task_info, att_d, elig if elig is not None else 1)
    if acts:
        rec["next_actions"] = acts
    return rec


def _group_fleet_failures(store: Store) -> list[dict[str, Any]]:
    rows = store.query("SELECT id, state, reason FROM task WHERE state IN ('failed','held') ORDER BY id DESC")
    buckets: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        key = (str(r["state"]), str(r["reason"] or "unknown")[:80])
        buckets.setdefault(key, []).append(f"t-{int(r['id'])}")
    groups = [
        {"state": st_k, "reason": rsn_k, "count": len(ids), "sample_tasks": ids[:3]}
        for (st_k, rsn_k), ids in buckets.items()
        if len(ids) >= 2
    ]
    groups.sort(key=lambda g: (-g["count"], g["state"], g["reason"]))
    return groups[:10]


def cockpit_lines(store: Store, *, include_details: bool = True) -> list[str]:
    ts = now_ms()
    seq = store.latest_event_seq()
    running = store.query("SELECT id FROM task WHERE state = 'running'")
    decisions = store.query("SELECT id, reason FROM task WHERE state IN ('held', 'unknown') ORDER BY id")
    overdue = store.query("SELECT id, due FROM task WHERE due IS NOT NULL AND due < ? AND state NOT IN ('done','cancelled')", (ts,))
    at_risk = store.query("SELECT id, reason, date_moves FROM task WHERE state = 'failed' OR date_moves >= 1 ORDER BY id")
    queued = store.query("SELECT id, spec_json, due, state FROM task WHERE state = 'queued'")
    zero_elig = 0
    for q in queued:
        deps = [int(r["predecessor"]) for r in store.query("SELECT predecessor FROM task_after WHERE task = ?", (int(q["id"]),))]
        if count_eligible_accounts(store, {"state": q["state"], "spec": json.loads(q["spec_json"]), "due": q["due"], "after": deps}) == 0:
            zero_elig += 1
    wc = wip_counts(store)
    claims = store.query("SELECT id, valid FROM claim_status")
    stale_n = sum(1 for c in claims if not c["valid"])
    ok_n = sum(1 for c in claims if c["valid"])
    cap_parts = []
    for a in store.list_accounts():
        if a["auth"] in ("expired", "invalid"):
            cap_parts.append(f"{a['alias']}:AUTH_{a['auth'].upper()}")
        for w in a["quota"]:
            fc = forecast_window(w, reserve_pct=float(a["policy"].get("reserve_percent", 20)))
            if fc["status"] not in ("ok", "unknown"):
                cap_parts.append(f"{a['alias']}:{fc['kind']}:{fc['status']}")
        if any(w.startswith(("pin_stale:", "pin_undated:")) for w in inspect_account_model_state(a)["model_warnings"]):
            cap_parts.append(f"{a['alias']}:PIN_STALE")
    mem = probe_machine()["memory"]
    ram_txt = f"RAM {mem['free_mb']}MB free" if mem["free_mb"] is not None else "RAM unknown"
    head_line = f"running {len(running)} | needs you {len(decisions)} | overdue {len(overdue)} | oldest unread {wc['oldest_unread_min']} min | store event {seq}"
    risk_detail = (f" (first: t-{at_risk[0]['id']} {at_risk[0]['reason'] or 'date_moved'})" if include_details else "") if at_risk else ""
    if zero_elig:
        risk_detail += f" · eligible=0:{zero_elig}"
    dec_detail = (f" (first: t-{decisions[0]['id']} {decisions[0]['reason']})" if include_details else "") if decisions else ""
    return [
        head_line,
        f"DECISIONS  {len(decisions)} required{dec_detail}",
        f"AT RISK    {len(at_risk)} failed/moved{risk_detail}",
        f"UNREAD     {wc['unread_and_reserved']}/10 · oldest {wc['oldest_unread_min']} min",
        f"CLAIMS     {stale_n} STALE · {ok_n} valid",
        f"CAPACITY   {ram_txt}" + (f" · alerts: {', '.join(cap_parts[:3])}" if cap_parts else " · nominal"),
    ]


class _ArgTypeError(ValueError):
    pass


def _strict_bool(args: dict[str, Any], key: str) -> bool:
    """Accept literal True/False (or omitted/None -> False); reject string 'false', ints, etc."""
    val = args.get(key)
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    raise _ArgTypeError(f"invalid boolean for {key!r}: expected true or false, got {type(val).__name__}")


def dispatch_verb(verb: str, args: dict[str, Any], *, state_root: Path | None = None) -> dict[str, Any]:
    try:
        return _dispatch_verb_inner(verb, args, state_root=state_root)
    except _ArgTypeError as exc:
        return compact(verb, ok=False, summary=str(exc), reason="invalid_argument_type")


_DISPATCH_BOOL_KEYS = (
    "all", "full", "write", "exact_model", "red_first", "resumable", "live_steer",
    "requeue", "fresh", "quota_brake", "cancel", "approve_once", "now", "merge", "require_review",
)


def _dispatch_verb_inner(verb: str, args: dict[str, Any], *, state_root: Path | None = None) -> dict[str, Any]:
    for _bk in _DISPATCH_BOOL_KEYS:
        _strict_bool(args, _bk)
    root = (state_root or default_state_root(Path(args.get("cwd") or Path.cwd()))).resolve()
    with open_store(root) as store:
        sync_accounts_from_registry(store)
        reconcile_running_attempts(store)

        if verb == "run":
            want_all = _strict_bool(args, "all")
            want_full = _strict_bool(args, "full")
            if want_all:
                results = _run_wave_parallel(root, int(args.get("max") or 4), full=want_full)
                return compact("run", ok=bool(results) and all(r["ok"] for r in results),
                               summary=f"executed {len(results)} task(s)", extra={"results": results})
            spec: dict[str, Any] = {
                "prompt": args.get("prompt", ""),
                "cwd": str(Path(args.get("cwd") or Path.cwd()).resolve()),
                "write": _strict_bool(args, "write"),
                "check": args.get("check"),
                "cli": args.get("cli"),
                "account": args.get("account"),
                "model": args.get("model"),
                "effort": args.get("effort"),
                "role": args.get("role") or "maker",
                "exact_model": _strict_bool(args, "exact_model"),
                "red_first": _strict_bool(args, "red_first"),
                "not_vendor": args.get("not_vendor"),
                "not_vendor_of": args.get("not_vendor_of"),
                "resumable": _strict_bool(args, "resumable"),
                "live_steer": _strict_bool(args, "live_steer"),
            }
            if "resume_ref" in args and args["resume_ref"] is not None:
                spec["resume_ref"] = args["resume_ref"]
            due_ms = (now_ms() + int(float(args["due_min"]) * 60000)) if args.get("due_min") is not None else None
            tid = store.add_task(spec, after=args.get("after"), parent=args.get("parent"), due=due_ms)
            return execute_task(store, tid, root, full=want_full)

        if verb == "task":
            action = args.get("action") or "list"
            if action == "add":
                spec = {
                    "title": args.get("title"), "prompt": args.get("prompt", ""),
                    "cwd": str(Path(args.get("cwd") or Path.cwd()).resolve()),
                    "write": _strict_bool(args, "write"), "check": args.get("check"),
                    "cli": args.get("cli"), "account": args.get("account"),
                    "model": args.get("model"), "effort": args.get("effort"),
                    "role": args.get("role") or "maker", "not_vendor": args.get("not_vendor"),
                    "not_vendor_of": args.get("not_vendor_of"),
                    "resumable": _strict_bool(args, "resumable"), "live_steer": _strict_bool(args, "live_steer"),
                }
                due_ms = (now_ms() + int(float(args["due_min"]) * 60000)) if args.get("due_min") is not None else None
                tid = store.add_task(spec, after=args.get("after"), parent=args.get("parent"),
                                     priority=int(args.get("priority") or 0), due=due_ms)
                return compact("task", ok=True, task=tid, state="queued", summary=f"added task t-{tid}")
            if action == "import":
                fp = Path(str(args.get("title") or args.get("file") or ""))
                if not fp.is_file():
                    return compact("task", ok=False, summary=f"wave file not found: {fp}")
                ids = import_wave_jsonl(store, fp, Path(args.get("cwd") or Path.cwd()).resolve())
                return compact("task", ok=True, summary=f"imported {len(ids)} task(s)", extra={"task_ids": ids})
            if action == "requeue":
                tid = int(args["title"])
                trow = store.get_task(tid)
                if not trow:
                    return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                if trow["state"] == "running":
                    return compact("task", ok=False, task=tid, state="running", summary=f"refused: t-{tid} is running")
                if trow["state"] == "unknown" and bool((trow["spec"] or {}).get("side_effects")):
                    return compact("task", ok=False, task=tid, state="unknown", summary=f"refused: t-{tid} has indeterminate side effects (reconcile first)")
                with store.tx() as conn:
                    unres = _unresolved_task_reason(conn, tid)
                    if unres:
                        return compact("task", ok=False, task=tid, state=trow["state"], summary=f"refused: {unres}")
                store.set_task_state(tid, "queued", reason="requeued by operator")
                return compact("task", ok=True, task=tid, state="queued", summary=f"requeued t-{tid}")
            if action == "reconcile":
                want_requeue = _strict_bool(args, "requeue")
                tid = int(args["title"])
                trow = store.get_task(tid)
                if not trow:
                    return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                has_merge_claim = store.query_one(
                    "SELECT 1 FROM lease WHERE resource = ? AND (indeterminate = 1 OR expires > ?)",
                    (f"merge:{tid}", now_ms()),
                ) is not None
                if trow["state"] != "unknown" and not has_merge_claim:
                    return compact("task", ok=False, task=tid, state=trow["state"], summary=f"t-{tid} is {trow['state']}, not unknown")
                repo_cwd = Path(args.get("cwd") or Path.cwd()).resolve()
                mc_st = reconcile_merge_claim(store, tid, repo_cwd)
                if mc_st == "active":
                    return compact("task", ok=False, task=tid, state=trow["state"], summary=f"refused: merge in progress or unverified Git child for t-{tid}")
                if mc_st == "unknown":
                    return compact("task", ok=False, task=tid, state=trow["state"],
                                   summary=f"refused: stranded merge claim for t-{tid} cannot be verified in this repository")
                if mc_st == "committed":
                    return compact("task", ok=True, task=tid, state="done", summary=f"reconciled committed merge for t-{tid}")
                if mc_st == "rolled_back" and trow["state"] != "unknown":
                    return compact("task", ok=True, task=tid, state=trow["state"], summary=f"reconciled rolled-back merge claim for t-{tid}")
                atts = store.query(
                    """SELECT id, pid, birth, supervisor, scope_unit, launch_state, ended, phase, error
                       FROM attempt
                       WHERE task = ?
                         AND (ended IS NULL
                              OR (pid IS NULL AND launch_state IN ('spawning', 'aborted'))
                              OR phase IN ('cleanup_unverified', 'uncertain')
                              OR (error IN ('cleanup_unverified', 'supervisor_crashed', 'orphaned_process')
                                  AND COALESCE(phase, '') <> 'reconciled')
                              OR id IN (SELECT holder FROM lease WHERE indeterminate = 1)
                              OR id = (SELECT max(id) FROM attempt WHERE task = ?))
                       ORDER BY id DESC""",
                    (tid, tid),
                )
                for a in atts:
                    spid = birth_token_pid(a["supervisor"])
                    if spid and is_process_alive(spid, a["supervisor"]):
                        return compact("task", ok=False, task=tid, state="unknown", summary=f"refused: supervisor for t-{tid} is still alive")
                    prior_boot = linux_birth_is_prior_boot(a["birth"]) if a["birth"] else linux_birth_is_prior_boot(a["supervisor"])
                    if a["scope_unit"] and not a["pid"] and not prior_boot:
                        return compact(
                            "task", ok=False, task=tid, state="unknown",
                            summary=f"refused: launch for t-{tid} ({a['scope_unit']}) never settled (no PID recorded); lease kept indeterminate",
                        )
                    if a["pid"] and is_process_alive(a["pid"], a["birth"]):
                        kill_pid_tree(a["pid"], a["birth"], scope_unit=a["scope_unit"])
                        if is_process_alive(a["pid"], a["birth"]):
                            return compact("task", ok=False, task=tid, state="unknown", summary=f"refused: child process for t-{tid} is still alive")
                    if a["scope_unit"] and sys.platform == "linux":
                        if not prior_boot:
                            scope_dead = stop_scope_unit(a["scope_unit"]) or verify_descendants_dead(
                                a["pid"], a["birth"], scope_unit=a["scope_unit"]
                            )
                            if not scope_dead:
                                return compact(
                                    "task", ok=False, task=tid, state="unknown",
                                    summary=f"refused: scope {a['scope_unit']} termination unverified; lease kept indeterminate",
                                )
                    elif a["scope_unit"]:
                        stop_scope_unit(a["scope_unit"])
                    elif sys.platform == "linux" and a["pid"] and not prior_boot:
                        if not verify_descendants_dead(a["pid"], a["birth"]):
                            return compact(
                                "task", ok=False, task=tid, state="unknown",
                                summary=f"refused: uncontained Linux attempt#{a['id']} for t-{tid} cannot prove escaped descendants dead without a systemd scope (wait for reboot)",
                            )
                att = atts[0] if atts else None
                new_st = "queued" if want_requeue else "held"
                with store.tx() as conn:
                    tr_cur = conn.execute("SELECT state FROM task WHERE id = ?", (tid,)).fetchone()
                    if not tr_cur or tr_cur["state"] != "unknown":
                        return compact("task", ok=False, task=tid, state=str(tr_cur["state"]) if tr_cur else None,
                                       summary=f"t-{tid} is no longer unknown")
                    for a in atts:
                        mark_reconciled = int(
                            a["phase"] in ("cleanup_unverified", "uncertain")
                            or (a["error"] in ("cleanup_unverified", "supervisor_crashed", "orphaned_process")
                                and (a["phase"] or "") != "reconciled")
                        )
                        if (a["ended"] is None
                                or a["launch_state"] in ("spawning", "aborted")
                                or mark_reconciled):
                            conn.execute(
                                "UPDATE attempt SET ended = COALESCE(ended, ?), "
                                "launch_state = CASE WHEN pid IS NULL AND launch_state IN ('spawning', 'aborted') THEN 'reconciled' "
                                "WHEN launch_state = 'spawning' THEN 'aborted' ELSE launch_state END, "
                                "phase = CASE WHEN ? THEN 'reconciled' ELSE phase END "
                                "WHERE id = ?",
                                (now_ms(), mark_reconciled, int(a["id"])),
                            )
                    conn.execute(
                        "DELETE FROM lease WHERE holder IN (SELECT id FROM attempt WHERE task = ?)", (tid,)
                    )
                    conn.execute("UPDATE task SET state = ?, reason = 'reconciled by operator' WHERE id = ?", (new_st, tid))
                    store.append_event(
                        "task.reconciled",
                        {
                            "requeue": want_requeue,
                            "attempt_id": int(att["id"]) if att else None,
                            "attempt_ids": [int(a["id"]) for a in atts],
                            "launch_state": att["launch_state"] if att else None,
                            "birth": att["birth"] if att else None,
                            "scope_unit": att["scope_unit"] if att else None,
                        },
                        task_id=tid, conn=conn,
                    )
                    store.append_event("task.state", {"state": new_st, "reason": "reconciled by operator"}, task_id=tid, conn=conn)
                return compact("task", ok=True, task=tid, state=new_st, summary=f"reconciled t-{tid} -> {new_st}")
            if action == "ack":
                tid = int(args["title"])
                delegate_write = False
                with store.tx() as conn:
                    tr = conn.execute("SELECT state, spec_json FROM task WHERE id = ?", (tid,)).fetchone()
                    if not tr:
                        return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                    st_cur = str(tr["state"])
                    if st_cur in ("cancelled", "running", "held"):
                        return compact("task", ok=False, task=tid, state=st_cur, summary=f"refused: cannot ack t-{tid} in state {st_cur}")
                    sp = json.loads(tr["spec_json"]) if tr["spec_json"] else {}
                    if bool(sp.get("write")):
                        if st_cur != "ready":
                            return compact("task", ok=False, task=tid, state=st_cur, summary=f"refused: cannot ack unchecked write task t-{tid} (run gate)")
                        delegate_write = True
                    else:
                        conn.execute(
                            "UPDATE task SET state = 'done', reason = 'acknowledged by operator' WHERE id = ? AND state NOT IN ('cancelled','running','held')",
                            (tid,),
                        )
                        store.append_event("task.state", {"state": "done", "reason": "acknowledged by operator"}, task_id=tid, conn=conn)
                if delegate_write:
                    return dispatch_verb("task", {"action": "accept", "title": str(tid), "cwd": args.get("cwd")}, state_root=root)
                return compact("task", ok=True, task=tid, state="done", summary=f"acknowledged t-{tid}")
            if action == "stop":
                tid = int(args["title"])
                trow = store.get_task(tid)
                if not trow:
                    return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                note_txt = str(args.get("resume") or args.get("prompt") or "").strip()
                want_resume = args.get("resume") is not None
                want_fresh = _strict_bool(args, "fresh")
                if want_resume and not _recover_prev_session(store, trow).get("session_id"):
                    return compact("task", ok=False, task=tid, state=trow["state"], summary=f"refused: t-{tid} has no recorded session_id to resume")
                mode = "resume" if want_resume else ("fresh" if want_fresh else "hold")
                # Atomically persist disposition + enqueue interrupt ONLY on a live attempt
                aid: int | None = None
                with store.tx() as conn:
                    att = conn.execute("SELECT id FROM attempt WHERE task = ? AND ended IS NULL ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                    if att:
                        aid = int(att["id"])
                        conn.execute("UPDATE attempt SET after_stop = ? WHERE id = ? AND ended IS NULL",
                                     (json.dumps({"mode": mode, "note": note_txt}), aid))
                        cur = conn.execute(
                            "INSERT INTO control(task, attempt, kind, sender, body, status, created) VALUES (?, ?, 'interrupt', 'operator', ?, 'pending', ?)",
                            (tid, aid, note_txt, now_ms()),
                        )
                        store.append_event("control.queued", {"control_id": int(cur.lastrowid), "kind": "interrupt"}, task_id=tid, conn=conn)
                    else:
                        tr_cur = conn.execute("SELECT state FROM task WHERE id = ?", (tid,)).fetchone()
                        if tr_cur and tr_cur["state"] == "running":
                            return compact("task", ok=False, task=tid, state="running", summary=f"refused: t-{tid} is finishing commit/gate; wait briefly and retry stop")
                if aid is not None:
                    deadline = time.monotonic() + 3.0
                    chk_a = None
                    cur_t = None
                    while time.monotonic() < deadline:
                        chk_a = store.query_one("SELECT ended, after_stop FROM attempt WHERE id = ?", (aid,))
                        cur_t = store.get_task(tid)
                        if chk_a and chk_a["ended"] is not None and chk_a["after_stop"] is None and (cur_t is None or cur_t["state"] != "running"):
                            break
                        time.sleep(0.05)
                    chk_a = store.query_one("SELECT ended, after_stop FROM attempt WHERE id = ?", (aid,))
                    cur_t = store.get_task(tid)
                    if not chk_a or chk_a["ended"] is None or chk_a["after_stop"] is not None or (cur_t and cur_t["state"] == "running"):
                        return compact("task", ok=False, task=tid, state="running", summary=f"stop requested for t-{tid}; worker still shutting down")
                wt = Path(trow["worktree"]) if trow.get("worktree") else None
                known_d, lines_d = dirty_status_checked(wt) if (wt and wt.exists()) else (True, [])
                d_files = len(lines_d) if known_d else int(trow.get("dirty_files") or 0)
                if aid is None:
                    if want_fresh or want_resume:
                        with store.tx() as conn:
                            unres = _unresolved_task_reason(conn, tid)
                            if unres:
                                return compact("task", ok=False, task=tid, state=trow["state"], summary=f"refused: {unres}")
                    if want_fresh:
                        def _clear_f(sp: dict[str, Any]) -> None:
                            sp.pop("resume", None)
                            sp.pop("resume_ref", None)
                        with store.tx() as conn:
                            _update_task_spec(store, tid, _clear_f, conn=conn)
                            conn.execute("UPDATE task SET dirty_files = ? WHERE id = ?", (d_files, tid))
                        msg = note_txt or (f"Fresh attempt; inspect {d_files} unverified dirty file(s) on disk." if d_files else "")
                        if msg:
                            send_message(store, "operator", tid, msg[:MAX_MESSAGE_CHARS])
                        store.set_task_state(tid, "queued", reason="stopped and requeued fresh")
                        return compact("task", ok=True, task=tid, state="queued", summary=f"stopped t-{tid} -> fresh queued (dirty={d_files})", extra={"dirty_files": d_files})
                    if want_resume:
                        with store.tx() as conn:
                            _update_task_spec(store, tid, lambda sp: sp.__setitem__("resume", True), conn=conn)
                            conn.execute("UPDATE task SET dirty_files = ? WHERE id = ?", (d_files, tid))
                        if note_txt:
                            send_message(store, "operator", tid, note_txt[:MAX_MESSAGE_CHARS])
                        store.set_task_state(tid, "queued", reason="stopped and requeued resume")
                        return compact("task", ok=True, task=tid, state="queued", summary=f"stopped t-{tid} -> resume queued (dirty={d_files})", extra={"dirty_files": d_files})
                    store.set_task_state(tid, "held", reason="stopped by operator")
                    return compact("task", ok=True, task=tid, state="held", summary=f"stopped t-{tid} (dirty={d_files})", extra={"dirty_files": d_files})
                cur_t = store.get_task(tid)
                cur_st = cur_t["state"] if cur_t else mode
                return compact("task", ok=True, task=tid, state=cur_st, summary=f"stopped t-{tid} -> {cur_st} (dirty={d_files})", extra={"dirty_files": d_files})
            if action == "cancel":
                tid = int(args["title"])
                try:
                    info = _cancel_task(store, tid, str(args.get("reason") or "cancelled by operator"))
                except RuntimeError as exc:
                    return compact("task", ok=False, task=tid, summary=str(exc))
                return compact("task", ok=True, task=tid, state="cancelled",
                               summary=f"cancelled t-{tid} (mail={info['cancelled_mail']}, blocked={len(info['blocked_dependents'])})", extra=info)
            if action == "assign":
                tid = int(args["title"])
                updates = {k: args[k] for k in ("cli", "account", "model", "effort") if args.get(k) is not None}
                if not updates:
                    return compact("task", ok=False, task=tid, summary="assign requires at least one of --cli, --account, --model, --effort")
                with store.tx() as conn:
                    tr = conn.execute("SELECT state, spec_json FROM task WHERE id = ?", (tid,)).fetchone()
                    if not tr:
                        return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                    if tr["state"] == "running":
                        return compact("task", ok=False, task=tid, state="running", summary=f"refused: t-{tid} is running (stop it before reassign)")
                    if _has_active_merge_claim(conn, tid):
                        return compact("task", ok=False, task=tid, summary=f"refused: merge in progress for t-{tid}")
                    spec = json.loads(tr["spec_json"]) if tr["spec_json"] else {}
                    if ("cli" in updates and updates["cli"] != spec.get("cli")) or ("account" in updates and updates["account"] != spec.get("account")):
                        spec.pop("resume", None)
                        spec.pop("resume_ref", None)
                    spec.update(updates)
                    conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(spec), tid))
                    store.append_event("task.reassigned", updates, task_id=tid, conn=conn)
                    st_val = str(tr["state"])
                return compact("task", ok=True, task=tid, state=st_val, summary=f"reassigned t-{tid} -> {spec.get('account') or spec.get('cli') or 'auto'}")
            if action == "hold":
                want_qb = _strict_bool(args, "quota_brake")
                target = str(args["title"])
                reason = str(args.get("reason") or "operator hold")
                # Numeric existing task ID holds THAT task (unless --quota-brake explicitly targets an account)
                if not want_qb and target.isdigit():
                    tid = int(target)
                    with store.tx() as conn:
                        tr = conn.execute("SELECT state FROM task WHERE id = ?", (tid,)).fetchone()
                        if tr:
                            if tr["state"] == "running":
                                return compact("task", ok=False, task=tid, state="running", summary=f"refused: t-{tid} is running (use task stop {tid})")
                            if _has_active_merge_claim(conn, tid):
                                return compact("task", ok=False, task=tid, summary=f"refused: merge in progress for t-{tid}")
                            conn.execute("UPDATE task SET state = 'held', reason = ? WHERE id = ?", (f"MANUAL_REQUIRED: {reason}", tid))
                            store.append_event("task.state", {"state": "held", "reason": f"MANUAL_REQUIRED: {reason}"}, task_id=tid, conn=conn)
                            return compact("task", ok=True, task=tid, state="held", summary=f"held task t-{tid}: {reason}")
                if want_qb:
                    until_min = 60.0 if args.get("until_min") is None else float(args["until_min"])
                    until_ms = now_ms() + int(until_min * 60000)
                    hid = add_quota_brake(store, target, reason, until_ms, args.get("substitute"))
                    return compact("task", ok=True, summary=f"hold#{hid} quota_brake on {target} -> {args.get('substitute')}", extra={"hold_id": hid})
                until_min = 240.0 if args.get("until_min") is None else float(args["until_min"])
                review_at = now_ms() + int(until_min * 60000)
                hid = add_safety_hold(store, target, reason, str(args.get("owner") or "operator"), review_at)
                return compact("task", ok=True, summary=f"hold#{hid} safety_hold on {target}", extra={"hold_id": hid})
            if action == "release":
                hid = int(args["title"])
                ok_rel = release_hold(store, hid)
                return compact("task", ok=ok_rel, summary=f"released hold#{hid}" if ok_rel else f"hold#{hid} not active")
            if action == "reply":
                want_cancel = _strict_bool(args, "cancel")
                want_approve = _strict_bool(args, "approve_once")
                want_requeue = _strict_bool(args, "requeue")
                tid = int(args["title"])
                trow = store.get_task(tid)
                if not trow:
                    return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                body = str(args.get("prompt") or args.get("body") or args.get("reason") or "").strip()
                if not body:
                    return compact("task", ok=False, task=tid, summary="reply text required")
                try:
                    rev = store.increment_ruling_rev(tid, body)
                    if want_cancel:
                        info = _cancel_task(store, tid, f"ruling#{rev}: cancelled")
                        return compact("task", ok=True, task=tid, state="cancelled", summary=f"reply ruling#{rev} cancelled t-{tid}", extra={**info, "ruling_rev": rev})
                except RuntimeError as exc:
                    return compact("task", ok=False, task=tid, summary=str(exc))
                send_message(store, "operator", tid, body[:MAX_MESSAGE_CHARS])
                try:
                    store.append_dialogue(tid, "operator", body)
                except Exception:
                    pass
                if want_approve:
                    with store.tx() as conn:
                        raw_sp = conn.execute("SELECT spec_json FROM task WHERE id = ?", (tid,)).fetchone()
                        sp = json.loads(raw_sp["spec_json"]) if raw_sp else {}
                        sp["paid_consent"] = True
                        sp["paid_consent_once"] = True
                        conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(sp), tid))
                if want_requeue or want_approve:
                    with store.tx() as conn:
                        unres = _unresolved_task_reason(conn, tid)
                        if unres:
                            return compact("task", ok=False, task=tid, state=trow["state"], summary=f"refused requeue: {unres}")
                    new_st = _set_state_if_not_cancelled(store, tid, "queued", reason=f"ruling#{rev}")
                else:
                    with store.tx() as conn:
                        conn.execute("UPDATE task SET reason = ? WHERE id = ?", (f"ruling#{rev}", tid))
                        tr_now = conn.execute("SELECT state FROM task WHERE id = ?", (tid,)).fetchone()
                        new_st = str(tr_now["state"]) if tr_now else trow["state"]
                return compact("task", ok=True, task=tid, state=new_st, summary=f"reply ruling#{rev} -> t-{tid} ({new_st})", extra={"ruling_rev": rev})
            if action == "accept":
                tid = int(args["title"])
                with store.tx() as conn:
                    tr = conn.execute("SELECT state, head, ruling_rev, spec_json FROM task WHERE id = ?", (tid,)).fetchone()
                    if not tr:
                        return compact("task", ok=False, task=tid, summary=f"task {tid} not found")
                    sp = json.loads(tr["spec_json"])
                    if tr["state"] == "done" and not bool(sp.get("write")):
                        return compact("task", ok=True, task=tid, state="done", summary=f"accepted read-only t-{tid}")
                    if tr["state"] != "ready":
                        return compact("task", ok=False, task=tid, state=tr["state"], summary=f"refused: t-{tid} is {tr['state']}, expected ready")
                    att = conn.execute("SELECT id, head, ended, error FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                    if not att or att["ended"] is None or att["error"] is not None or not att["head"] or att["head"] != tr["head"]:
                        return compact("task", ok=False, task=tid, state=tr["state"], summary=f"refused: t-{tid} lacks clean completed attempt on head")
                    rec = conn.execute(
                        "SELECT id, exit_code, ruling_rev FROM gate_receipt WHERE attempt = ? AND stage = 'head_green' AND sha = ? ORDER BY id DESC LIMIT 1",
                        (int(att["id"]), att["head"]),
                    ).fetchone()
                    if not rec or int(rec["exit_code"]) != 0:
                        return compact("task", ok=False, task=tid, state=tr["state"], summary=f"refused: t-{tid} lacks verified exit-0 gate receipt")
                    if int(rec["ruling_rev"] or 0) != int(tr["ruling_rev"] or 0):
                        return compact("task", ok=False, task=tid, state=tr["state"], summary=f"refused: t-{tid} invalidated by newer ruling (re-run gate)")
                    conn.execute("UPDATE task SET state = 'done', reason = ? WHERE id = ?", (f"accepted receipt#{rec['id']}", tid))
                    store.append_event("task.state", {"state": "done", "reason": f"accepted receipt#{rec['id']}"}, task_id=tid, conn=conn)
                    return compact("task", ok=True, task=tid, state="done", head=att["head"], gate_passed=True, summary=f"accepted t-{tid} (receipt#{rec['id']})")
            if action == "due":
                tid = int(args["title"])
                due_min = 60.0 if args.get("due_min") is None else float(args["due_min"])
                due_ms = now_ms() + int(due_min * 60000)
                moves = store.update_task_due(tid, due_ms)
                return compact("task", ok=True, task=tid, summary=f"updated due for t-{tid} (date_moves={moves})", extra={"date_moves": moves})
            if action != "list":
                return compact("task", ok=False, summary=f"unknown task action: {action!r}")
            rows = store.query("SELECT id, state, priority, head, reason FROM task ORDER BY id DESC LIMIT 50")
            return compact("task", ok=True, summary=f"{len(rows)} task(s)", extra={"tasks": [dict(r) for r in rows]})

        if verb == "send":
            tid = int(args["recipient"])
            body = str(args["body"]).strip()
            if not body:
                return compact("send", ok=False, task=tid, summary="message body must be non-empty")
            if len(body) > MAX_MESSAGE_CHARS:
                return compact("send", ok=False, task=tid, summary=f"message body exceeds {MAX_MESSAGE_CHARS} chars")
            sender = str(args.get("sender") or "operator")
            if _strict_bool(args, "now"):
                att = store.query_one("SELECT id, steer_mode FROM attempt WHERE task = ? AND ended IS NULL ORDER BY id DESC LIMIT 1", (tid,))
                if att:
                    sm = str(att["steer_mode"] or "none")
                    if sm not in ("live", "next_turn"):
                        return compact("send", ok=False, task=tid,
                                       summary=f"refused: active attempt steer_mode={sm} (use task stop --resume)",
                                       extra={"delivery": f"refused: steer_mode={sm}"})
                    cid = store.queue_control(tid, "steer", body, sender=sender, attempt_id=int(att["id"]), require_live_attempt=True)
                    if cid is None:
                        mid = send_message(store, sender, tid, body, due=args.get("due"))
                        return compact("send", ok=True, task=tid, summary=f"m{mid} -> t-{tid}: waits for next turn", extra={"delivery": "waits for next turn"})
                    deadline = time.monotonic() + 2.0
                    c_row = None
                    while time.monotonic() < deadline:
                        c_row = store.get_control(cid)
                        if c_row and c_row["status"] != "pending":
                            break
                        time.sleep(0.05)
                    st_val = c_row["status"] if c_row else "pending"
                    if st_val == "joined":
                        deliv, ok_s = "joined this turn", True
                    elif st_val == "next_turn":
                        deliv, ok_s = "waits for next turn", True
                    elif st_val == "refused":
                        deliv, ok_s = f"refused: {c_row.get('reason') or 'rejected'}", False
                    else:
                        deliv, ok_s = "queued (pending pickup)", False
                    if ok_s:
                        try:
                            store.append_dialogue(tid, "operator", body, attempt_id=int(att["id"]))
                        except Exception:
                            pass
                    return compact("send", ok=ok_s, task=tid, summary=f"c{cid} -> t-{tid}: {deliv}", extra={"delivery": deliv, "control_id": cid})
            mid = send_message(store, sender, tid, body, due=args.get("due"))
            try:
                store.append_dialogue(tid, "operator", body)
            except Exception:
                pass
            return compact("send", ok=True, task=tid, summary=f"m{mid} -> t-{tid}: waits for next turn", extra={"delivery": "waits for next turn"})

        if verb == "gate":
            if args.get("claim_id") is not None:
                info = why_claim(store, int(args["claim_id"]))
                if not info:
                    return compact("gate", ok=False, summary=f"claim {args['claim_id']} not found")
                return compact("gate", ok=info["valid"], task=info["task_id"],
                               summary=f"claim-{info['claim_id']} is {info['status']}", extra={"claim": info})
            if args.get("fault"):
                argv = _split_check(args.get("check"))
                if not argv:
                    return compact("gate", ok=False, summary="--check required for --fault")
                res = bisect_fault(store, Path(args.get("cwd") or Path.cwd()).resolve(), root,
                                   str(args["fault"]), argv, good_sha=args.get("good"))
                return compact("gate", ok=res["ok"], head=res.get("introducing_commit"),
                               summary=f"introducing={str(res.get('introducing_commit') or 'none')[:12]} escapes={len(res.get('escaped_receipts', []))}",
                               extra=res)
            if _strict_bool(args, "merge"):
                res = merge_gate(store, int(args["task"]), Path(args.get("cwd") or Path.cwd()).resolve(), root,
                                 target_branch=str(args.get("target") or "main"),
                                 require_independent_review=_strict_bool(args, "require_review"),
                                 check_argv=_split_check(args.get("check")))
                return compact("gate", ok=res["ok"], task=int(args["task"]), head=res.get("head"),
                               gate_passed=res["ok"], summary=res.get("reason") or f"merged into {res.get('target')}")
            tid = int(args["task"])
            trow = store.get_task(tid)
            att = store.query_one("SELECT id, head FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
            if not att or not att["head"]:
                return compact("gate", ok=False, task=tid, summary=f"no committed attempt for t-{tid}")
            argv = _split_check(args.get("check") or ((trow["spec"] or {}).get("check") if trow else None))
            if not argv:
                return compact("gate", ok=False, task=tid, summary="--check required")
            repo = Path(args.get("cwd") or Path.cwd()).resolve()
            wt, _, _ = create_worktree(repo, root, f"gate-t{tid}", base_ref=att["head"], detached=True)
            try:
                chk = run_check(store, int(att["id"]), argv, wt, root / "logs", sha=att["head"])
            finally:
                remove_worktree(repo, wt, force=True)
            # Passing standalone gate on exact task head promotes 'unverified' -> 'ready' atomically
            if chk["passed"]:
                with store.tx() as conn:
                    tr = conn.execute("SELECT state, head, ruling_rev FROM task WHERE id = ?", (tid,)).fetchone()
                    la = conn.execute("SELECT id FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                    rr = conn.execute("SELECT ruling_rev FROM gate_receipt WHERE id = ?", (int(chk["receipt_id"]),)).fetchone()
                    if (tr and tr["state"] == "unverified" and tr["head"] == chk["sha"]
                            and la and int(la["id"]) == int(att["id"])
                            and rr and int(rr["ruling_rev"] or 0) == int(tr["ruling_rev"] or 0)):
                        conn.execute("UPDATE task SET state = 'ready', reason = ? WHERE id = ? AND state = 'unverified'",
                                     (f"gate receipt#{chk['receipt_id']}", tid))
                        store.append_event("task.state", {"state": "ready", "head": chk["sha"], "reason": f"gate receipt#{chk['receipt_id']}"}, task_id=tid, conn=conn)
            return compact("gate", ok=chk["passed"], task=tid, exit_code=chk["exit_code"],
                           head=chk["sha"], gate_passed=chk["passed"],
                           summary=f"check exit={chk['exit_code']}", log_path=chk["log_path"])

        if verb == "capacity":
            mach = probe_machine(root)
            accts = store.list_accounts()
            model_warnings: list[str] = []
            for a in accts:
                mstate = inspect_account_model_state(a)
                a["cli_default_model"] = mstate["cli_default_model"]
                a["model_warnings"] = mstate["model_warnings"]
                model_warnings.extend(f"{a['alias']}: {w}" for w in mstate["model_warnings"])
            wc = wip_counts(store)
            cpv = cost_per_verified_outcome(store)
            cap_extra: dict[str, Any] = {
                "machine": mach, "accounts": accts, "wip": wc, "cost_per_verified": cpv,
                "sqlite_version": store.sqlite_version, "wal_reset_safe": store.wal_reset_safe,
            }
            if model_warnings:
                cap_extra["model_warnings"] = model_warnings
            return compact("capacity", ok=True,
                           summary=f"ram_free={mach['memory']['free_mb']}MB accounts={len(accts)} unread={wc['unread_and_reserved']}",
                           extra=cap_extra)

        if verb == "status":
            if args.get("show") is not None:
                tid = int(args["show"])
                cp_text = store.render_checkpoint(tid)
                extra = {"checkpoint": cp_text} if _strict_bool(args, "full") else {"checkpoint_bytes": len(cp_text.encode("utf-8"))}
                if args.get("events"):
                    extra["events"] = store.list_events(tid, limit=int(args["events"]))
                return compact("status", ok=True, task=tid,
                               summary=f"checkpoint t-{tid} ({len(cp_text.encode('utf-8'))}B)",
                               extra=extra)
            seq = store.latest_event_seq()
            lines = cockpit_lines(store)
            unread = list_unread(store)
            since = args.get("since")
            if since is not None:
                ev_tasks = {int(r["task"]) for r in store.query("SELECT DISTINCT task FROM event WHERE seq > ? AND task IS NOT NULL", (int(since),))}
                active_rows = store.query("SELECT * FROM task WHERE state IN ('running','held','unknown') OR (due IS NOT NULL AND due < ? AND state NOT IN ('done','cancelled')) ORDER BY id DESC", (now_ms(),))
                all_ids = ev_tasks | {int(r["id"]) for r in active_rows}
                rows = [store.query_one("SELECT * FROM task WHERE id = ?", (i,)) for i in sorted(all_ids, reverse=True)]
                t_recs = [task_status_record(store, r) for r in rows if r is not None]
            else:
                rows = store.query(
                    """SELECT * FROM task WHERE state IN ('running','held','unknown','failed','ready','unverified','queued')
                       ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'held' THEN 1 WHEN 'unknown' THEN 2 WHEN 'failed' THEN 3 WHEN 'queued' THEN 4 ELSE 5 END, id DESC LIMIT 100"""
                )
                raw_recs = [
                    r_rec for r_rec in (task_status_record(store, r) for r in rows)
                    if r_rec["state"] != "queued" or r_rec.get("eligible_accounts") == 0
                ]
                failure_groups = _group_fleet_failures(store)
                grouped_keys = {(g["state"], g["reason"]) for g in failure_groups}
                if len(raw_recs) > 15 and grouped_keys:
                    seen_g: dict[tuple[str, str], int] = {}
                    t_recs = []
                    for r_rec in raw_recs:
                        gk = (str(r_rec.get("state") or ""), str(r_rec.get("why") or "unknown")[:80])
                        if gk in grouped_keys:
                            c = seen_g.get(gk, 0)
                            if c >= 3:
                                continue
                            seen_g[gk] = c + 1
                        t_recs.append(r_rec)
                        if len(t_recs) >= 25:
                            break
                else:
                    t_recs = raw_recs[:25]
                st_extra: dict[str, Any] = {"lines": lines, "unread_mail": len(unread), "store_event_seq": seq, "tasks": t_recs}
                if failure_groups:
                    st_extra["failure_groups"] = failure_groups
                return compact("status", ok=True, summary="\n".join(lines), extra=st_extra)
            return compact("status", ok=True, summary="\n".join(lines),
                           extra={"lines": lines, "unread_mail": len(unread), "store_event_seq": seq, "tasks": t_recs})

        return compact(verb, ok=False, summary=f"unknown verb: {verb}")

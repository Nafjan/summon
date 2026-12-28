"""Single 6-verb contract (run, task, send, gate, capacity, status) + parallel waves."""

from __future__ import annotations

import json
import os
import shlex
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from summon_core import SCHEMA_VERSION
from summon_core.capacity import (
    DEFAULT_PIN_MAX_AGE_DAYS,
    admit_and_reserve,
    check_model_pin_freshness,
    cost_per_verified_outcome,
    forecast_window,
    inspect_account_model_state,
    probe_cli_default_model,
    probe_machine,
    sync_accounts_from_registry,
)
from summon_core.gate import bisect_fault, merge_gate, run_check, why_claim
from summon_core.lease import pick_next_queued, release_leases, wip_counts
from summon_core.mail import list_unread, pull_unread, send_message
from summon_core.proc import process_birth_token
from summon_core.runner import reconcile_running_attempts, run_attempt
from summon_core.store import Store, now_ms
from summon_core.worktree import commit_all, create_worktree, git_head, remove_worktree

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
    roots = evidence_roots or (root, root.parent)
    return Store(root / "summon.db", allowed_evidence_roots=roots, read_only=read_only)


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
    # Strip surrounding quotes cleanly on Windows as well as POSIX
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


def execute_task(
    store: Store, task_id: int, state_root: Path, *, repo_cwd: Path | None = None, full: bool = False,
) -> dict[str, Any]:
    task = store.get_task(task_id)
    if not task:
        return compact("run", ok=False, task=task_id, summary=f"task {task_id} not found")

    spec = dict(task["spec"])
    excl_vendor, excl_err = _resolve_not_vendor(store, spec)
    if excl_err:
        store.set_task_state(task_id, "held", reason=excl_err)
        return compact("run", ok=False, task=task_id, state="held", summary=excl_err, reason=excl_err)
    if excl_vendor:
        spec["not_vendor"] = excl_vendor
        with store.tx() as conn:
            conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(spec), int(task_id)))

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
    try:
        account = next((a for a in store.list_accounts() if a["alias"] == decision.account), None)
        if not account:
            raise RuntimeError("admitted account disappeared")

        acct_home = account["profile"] if (account["profile"] and not str(account["profile"]).startswith("default")) else None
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
        base_cwd = Path(repo_cwd or spec.get("cwd") or Path.cwd()).resolve()
        run_cwd = base_cwd
        base_sha: str | None = None
        if write_mode:
            run_cwd, _branch, base_sha = create_worktree(base_cwd, state_root, f"t{task_id}-a{attempt_id}")
        elif (base_cwd / ".git").exists():
            try:
                base_sha = git_head(base_cwd)
            except Exception:
                base_sha = None

        logs_dir = state_root / "logs"
        check_argv = _split_check(spec.get("check"))
        msgs = pull_unread(store, task_id)
        prompt = str(spec.get("prompt") or "")
        if msgs:
            inbox_block = "\n".join(f"[m{m['id']} from {m['sender']}]: {m['body']}" for m in msgs)
            prompt = f"<inbox>\n{inbox_block}\n</inbox>\n\n{prompt}"

        # Inject predecessor summaries cleanly for advisory synthesis / review tasks
        if spec.get("role") in ("synth", "review") and task.get("after"):
            blocks = []
            for pred_id in task["after"]:
                pa = store.query_one("SELECT result_json, head, vendor, proof FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (int(pred_id),))
                if pa:
                    rj = json.loads(pa["result_json"]) if pa["result_json"] else {}
                    blocks.append(f"[t-{pred_id} head={str(pa['head'] or '')[:12]} vendor={pa['vendor'] or 'unknown'}({pa['proof']})]: {rj.get('summary','')}")
            if blocks:
                prompt = "<predecessors>\n" + "\n".join(blocks) + "\n</predecessors>\n\n" + prompt

        permission = str(spec.get("permission") or ("write" if write_mode else "read-only"))
        res = run_attempt(
            store, task_id, account, prompt, run_cwd, logs_dir,
            permission=permission, model=asked_model, effort=spec.get("effort"),
            wall_timeout_s=float(spec.get("timeout_s") or 600.0), base_sha=base_sha,
            attempt_id=attempt_id,
        )

        if not res["ok"]:
            store.set_task_state(task_id, "failed", reason=res.get("error_kind") or "attempt failed")
            return compact(
                "run", ok=False, task=task_id, state="failed", exit_code=res.get("exit_code"),
                served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof"), summary=res.get("summary") or "attempt failed",
                log_path=res.get("log_path"), reason=res.get("error_kind"), extra=model_extra or None,
            )

        # Exact-model verification (fail closed on mismatch or unverified proof)
        if spec.get("exact_model") and spec.get("model"):
            if res.get("proof") != "reported" or res.get("served_model") != spec["model"]:
                msg = f"exact_model mismatch: asked={spec['model']!r} served={res.get('served_model')!r} proof={res.get('proof')!r}"
                store.set_task_state(task_id, "failed", reason=msg)
                return compact("run", ok=False, task=task_id, state="failed",
                               served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                               proof=res.get("proof"), summary=msg, reason=msg, log_path=res.get("log_path"),
                               extra=model_extra or None)

        # Post-run served-vendor independence enforcement (kills silent proxy fallback!)
        if excl_vendor:
            if res.get("proof") != "reported" or not res.get("served_vendor"):
                msg = f"independence unverified (served vendor proof={res.get('proof')!r})"
                store.set_task_state(task_id, "unverified", reason=msg)
                return compact("run", ok=False, task=task_id, state="unverified",
                               served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                               proof=res.get("proof"), summary=msg, reason=msg, log_path=res.get("log_path"),
                               extra=model_extra or None)
            if str(res["served_vendor"]).lower() == excl_vendor:
                msg = f"independence violated: served vendor {res['served_vendor']!r} matches excluded {excl_vendor!r}"
                store.set_task_state(task_id, "failed", reason=msg)
                return compact("run", ok=False, task=task_id, state="failed",
                               served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                               proof=res.get("proof"), summary=msg, reason=msg, log_path=res.get("log_path"),
                               extra=model_extra or None)

        head_sha = base_sha
        if write_mode:
            head_sha = commit_all(run_cwd, f"summon: task t-{task_id}")
        if head_sha:
            with store.tx() as conn:
                conn.execute("UPDATE attempt SET head = ? WHERE id = ?", (head_sha, attempt_id))

        if check_argv:
            if spec.get("red_first") and base_sha and write_mode:
                red_wt, _, _ = create_worktree(base_cwd, state_root, f"t{task_id}-red", base_ref=base_sha, detached=True)
                try:
                    red = run_check(store, attempt_id, check_argv, red_wt, logs_dir,
                                    stage="base_red", sha=base_sha, expect_nonzero=True)
                finally:
                    remove_worktree(base_cwd, red_wt, force=True)
                if not red["passed"] or red["exit_code"] == 124:
                    msg = f"red_first failed: base check exit={red['exit_code']} on {base_sha[:12]}"
                    store.set_task_state(task_id, "failed", head=head_sha, reason=msg)
                    return compact("run", ok=False, task=task_id, state="failed", exit_code=red["exit_code"],
                                   head=head_sha, gate_passed=False, summary=msg, log_path=red["log_path"],
                                   reason=msg, extra=model_extra or None)

            chk = run_check(store, attempt_id, check_argv, run_cwd, logs_dir, stage="head_green", sha=head_sha)
            gate_passed = bool(chk["passed"])
            new_state = "ready" if gate_passed else "failed"
            store.set_task_state(task_id, new_state, head=head_sha,
                                 reason=None if gate_passed else f"check failed (exit {chk['exit_code']})")
            extra = dict(model_extra)
            if full:
                extra["output"] = res.get("full_text")
            return compact(
                "run", ok=gate_passed, task=task_id, state=new_state, exit_code=chk["exit_code"],
                head=head_sha, served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
                proof=res.get("proof"), gate_passed=gate_passed,
                summary=res.get("summary") or ("gate passed" if gate_passed else "gate failed"),
                log_path=chk["log_path"], extra=extra or None,
            )

        # Read-only Q&A ends as 'done' (prevents 10-question WIP lockup!); write without --check stays 'unverified'
        final_state = "done" if not write_mode else "unverified"
        store.set_task_state(task_id, final_state, head=head_sha,
                             reason=None if not write_mode else "no --check defined")
        extra = dict(model_extra)
        if full:
            extra["output"] = res.get("full_text")
        return compact(
            "run", ok=True, task=task_id, state=final_state, exit_code=res.get("exit_code"),
            head=head_sha, served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
            proof=res.get("proof"), gate_passed=None,
            summary=res.get("summary") or f"completed ({final_state})",
            log_path=res.get("log_path"), extra=extra or None,
        )
    except Exception as exc:
        err = f"execution_error: {str(exc)[:180]}"
        with store.tx() as conn:
            conn.execute(
                "UPDATE attempt SET ended = ?, error = ? WHERE id = ? AND ended IS NULL",
                (now_ms(), err, attempt_id),
            )
            store.append_event("attempt.end", {"attempt_id": attempt_id, "error": err}, task_id=task_id, conn=conn)
        release_leases(store, attempt_id)
        store.set_task_state(task_id, "failed", reason=err)
        return compact("run", ok=False, task=task_id, state="failed", summary=err, reason=err)


def _run_wave_parallel(state_root: Path, max_workers: int, *, full: bool = False) -> list[dict[str, Any]]:
    """Run eligible tasks concurrently using per-thread SQLite connections."""
    results: list[dict[str, Any]] = []
    dispatched: set[int] = set()
    max_w = max(1, int(max_workers))

    def _worker(tid: int) -> dict[str, Any]:
        with open_store(state_root) as wst:
            return execute_task(wst, tid, state_root, full=full)

    with open_store(state_root) as main_st, ThreadPoolExecutor(max_workers=max_w) as pool:
        idx = 0
        while idx < max_w * 4:
            queue = [q for q in pick_next_queued(main_st, dispatch_index=idx) if int(q["id"]) not in dispatched]
            if not queue:
                break
            batch = queue[:max_w]
            for item in batch:
                dispatched.add(int(item["id"]))
                idx += 1
            futs = [pool.submit(_worker, int(item["id"])) for item in batch]
            for fut in as_completed(futs):
                results.append(fut.result())
            if all(r["state"] in ("queued", "held") for r in results[-len(batch):]):
                break
    return results


def import_wave_jsonl(store: Store, jsonl_path: Path, default_cwd: Path) -> list[int]:
    """Batch-import tasks from JSONL with DAG cycle validation."""
    items = [json.loads(ln) for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    key_to_id: dict[str, int] = {}
    created: list[int] = []
    for item in items:
        raw_after = item.get("after") or []
        resolved_after = [key_to_id[a] if isinstance(a, str) and a in key_to_id else int(a) for a in raw_after]
        spec = {
            "title": item.get("title") or item.get("id"),
            "prompt": item.get("prompt", ""),
            "cwd": str(Path(item.get("cwd") or default_cwd).resolve()),
            "write": bool(item.get("write")),
            "check": item.get("check"),
            "cli": item.get("cli"),
            "account": item.get("account"),
            "model": item.get("model"),
            "role": item.get("role") or "maker",
            "not_vendor": item.get("not_vendor"),
            "not_vendor_of": key_to_id.get(item.get("not_vendor_of")) if isinstance(item.get("not_vendor_of"), str) else item.get("not_vendor_of"),
        }
        for opt_key in ("pinned_at", "pin_max_age_days", "model_source"):
            if item.get(opt_key) is not None:
                spec[opt_key] = item[opt_key]
        tid = store.add_task(spec, after=resolved_after, priority=int(item.get("priority") or 0))
        if item.get("id"):
            key_to_id[str(item["id"])] = tid
        created.append(tid)
    return created


def cockpit_lines(store: Store) -> list[str]:
    decisions = store.query("SELECT id, reason FROM task WHERE state IN ('held', 'unknown') ORDER BY id")
    at_risk = store.query("SELECT id, reason FROM task WHERE state = 'failed' ORDER BY id")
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
    return [
        f"DECISIONS  {len(decisions)} required" + (f" (first: t-{decisions[0]['id']} {decisions[0]['reason']})" if decisions else ""),
        f"AT RISK    {len(at_risk)} failed" + (f" (first: t-{at_risk[0]['id']} {at_risk[0]['reason']})" if at_risk else ""),
        f"UNREAD     {wc['unread_and_reserved']}/10 · oldest {wc['oldest_unread_min']} min",
        f"CLAIMS     {stale_n} STALE · {ok_n} valid",
        f"CAPACITY   {ram_txt}" + (f" · alerts: {', '.join(cap_parts[:3])}" if cap_parts else " · nominal"),
    ]


def dispatch_verb(verb: str, args: dict[str, Any], *, state_root: Path | None = None) -> dict[str, Any]:
    root = (state_root or default_state_root(Path(args.get("cwd") or Path.cwd()))).resolve()
    with open_store(root) as store:
        sync_accounts_from_registry(store)
        reconcile_running_attempts(store)

        if verb == "run":
            if args.get("all"):
                results = _run_wave_parallel(root, int(args.get("max") or 4), full=bool(args.get("full")))
                return compact("run", ok=bool(results) and all(r["ok"] for r in results),
                               summary=f"executed {len(results)} task(s)", extra={"results": results})
            spec = {
                "prompt": args.get("prompt", ""),
                "cwd": str(Path(args.get("cwd") or Path.cwd()).resolve()),
                "write": bool(args.get("write")),
                "check": args.get("check"),
                "cli": args.get("cli"),
                "account": args.get("account"),
                "model": args.get("model"),
                "effort": args.get("effort"),
                "role": args.get("role") or "maker",
                "exact_model": bool(args.get("exact_model")),
                "red_first": bool(args.get("red_first")),
                "not_vendor": args.get("not_vendor"),
                "not_vendor_of": args.get("not_vendor_of"),
            }
            tid = store.add_task(spec, after=args.get("after"), parent=args.get("parent"))
            return execute_task(store, tid, root, full=bool(args.get("full")))

        if verb == "task":
            action = args.get("action") or "list"
            if action == "add":
                spec = {
                    "title": args.get("title"),
                    "prompt": args.get("prompt", ""),
                    "cwd": str(Path(args.get("cwd") or Path.cwd()).resolve()),
                    "write": bool(args.get("write")),
                    "check": args.get("check"),
                    "cli": args.get("cli"),
                    "account": args.get("account"),
                    "model": args.get("model"),
                    "effort": args.get("effort"),
                    "role": args.get("role") or "maker",
                    "not_vendor": args.get("not_vendor"),
                    "not_vendor_of": args.get("not_vendor_of"),
                }
                tid = store.add_task(spec, after=args.get("after"), parent=args.get("parent"),
                                     priority=int(args.get("priority") or 0))
                return compact("task", ok=True, task=tid, state="queued", summary=f"added task t-{tid}")
            if action == "import":
                fp = Path(str(args.get("title") or args.get("file") or ""))
                if not fp.is_file():
                    return compact("task", ok=False, summary=f"wave file not found: {fp}")
                ids = import_wave_jsonl(store, fp, Path(args.get("cwd") or Path.cwd()).resolve())
                return compact("task", ok=True, summary=f"imported {len(ids)} task(s)", extra={"task_ids": ids})
            if action == "requeue":
                tid = int(args["title"])
                store.set_task_state(tid, "queued", reason="requeued by operator")
                return compact("task", ok=True, task=tid, state="queued", summary=f"requeued t-{tid}")
            if action == "ack":
                tid = int(args["title"])
                store.set_task_state(tid, "done", reason="acknowledged by operator")
                return compact("task", ok=True, task=tid, state="done", summary=f"acknowledged t-{tid}")
            rows = store.query("SELECT id, state, priority, head, reason FROM task ORDER BY id DESC LIMIT 50")
            return compact("task", ok=True, summary=f"{len(rows)} task(s)", extra={"tasks": [dict(r) for r in rows]})

        if verb == "send":
            mid = send_message(store, str(args.get("sender") or "operator"),
                               int(args["recipient"]), str(args["body"]), due=args.get("due"))
            return compact("send", ok=True, task=int(args["recipient"]), summary=f"sent m{mid} to t-{args['recipient']}")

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
            if args.get("merge"):
                res = merge_gate(store, int(args["task"]), Path(args.get("cwd") or Path.cwd()).resolve(), root,
                                 target_branch=str(args.get("target") or "main"),
                                 require_independent_review=bool(args.get("require_review")),
                                 check_argv=_split_check(args.get("check")))
                return compact("gate", ok=res["ok"], task=int(args["task"]), head=res.get("head"),
                               gate_passed=res["ok"], summary=res.get("reason") or f"merged into {res.get('target')}")
            tid = int(args["task"])
            att = store.query_one("SELECT id, head FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
            if not att or not att["head"]:
                return compact("gate", ok=False, task=tid, summary=f"no committed attempt for t-{tid}")
            argv = _split_check(args.get("check"))
            if not argv:
                return compact("gate", ok=False, task=tid, summary="--check required")
            # Run manual gate inside a clean detached checkout of the exact recorded SHA!
            repo = Path(args.get("cwd") or Path.cwd()).resolve()
            wt, _, _ = create_worktree(repo, root, f"gate-t{tid}", base_ref=att["head"], detached=True)
            try:
                chk = run_check(store, int(att["id"]), argv, wt, root / "logs", sha=att["head"])
            finally:
                remove_worktree(repo, wt, force=True)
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
                return compact("status", ok=True, task=tid,
                               summary=f"checkpoint t-{tid} ({len(cp_text.encode('utf-8'))}B)",
                               extra={"checkpoint": cp_text} if args.get("full") else {"checkpoint_bytes": len(cp_text.encode("utf-8"))})
            lines = cockpit_lines(store)
            unread = list_unread(store)
            return compact("status", ok=True, summary="\n".join(lines),
                           extra={"lines": lines, "unread_mail": len(unread)})

        return compact(verb, ok=False, summary=f"unknown verb: {verb}")

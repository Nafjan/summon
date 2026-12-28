"""Single 6-verb contract (run, task, send, gate, capacity, status) + compact output."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from summon_core import SCHEMA_VERSION
from summon_core.capacity import admit, forecast_window, probe_machine
from summon_core.gate import merge_gate, run_check, why_claim
from summon_core.lease import pick_next_queued, wip_counts
from summon_core.mail import list_unread, pull_unread, send_message
from summon_core.runner import reconcile_running_attempts, run_attempt
from summon_core.store import Store, now_ms
from summon_core.worktree import commit_all, create_worktree, git_head

SUMMARY_CAP = 300


def default_state_root(cwd: Path | None = None) -> Path:
    base = (cwd or Path.cwd()).resolve()
    return base / ".summon"


def open_store(state_root: Path | None = None, *, evidence_roots: tuple[Path, ...] = ()) -> Store:
    root = (state_root or default_state_root()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    roots = evidence_roots or (root, root.parent)
    return Store(root / "summon.db", allowed_evidence_roots=roots)


def compact(
    verb: str,
    *,
    ok: bool,
    summary: str,
    task: int | None = None,
    state: str | None = None,
    exit_code: int | None = None,
    head: str | None = None,
    served_model: str | None = None,
    served_vendor: str | None = None,
    proof: str | None = None,
    gate_passed: bool | None = None,
    log_path: str | None = None,
    reason: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    s = " ".join(str(summary).split())
    if len(s) > SUMMARY_CAP:
        s = s[: SUMMARY_CAP - 1] + "…"
    out: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": bool(ok),
        "verb": verb,
        "task": task,
        "state": state,
        "exit_code": exit_code,
        "head": head,
        "served_model": served_model,
        "served_vendor": served_vendor,
        "proof": proof,
        "gate_passed": gate_passed,
        "summary": s,
        "log_path": log_path,
        "reason": reason,
    }
    if extra:
        out.update(extra)
    return out


def _split_check(check_cmd: str | list[str] | None) -> list[str] | None:
    if not check_cmd:
        return None
    if isinstance(check_cmd, list):
        return [str(x) for x in check_cmd]
    return shlex.split(check_cmd, posix=(__import__("os").name != "nt"))


def execute_task(
    store: Store,
    task_id: int,
    state_root: Path,
    *,
    repo_cwd: Path | None = None,
    full: bool = False,
) -> dict[str, Any]:
    """Admit, optionally isolate worktree, run headless turn, and run real gate check."""
    task = store.get_task(task_id)
    if not task:
        return compact("run", ok=False, task=task_id, summary=f"task {task_id} not found")

    decision = admit(store, task)
    if decision.action != "admit":
        if decision.action == "hold":
            store.set_task_state(task_id, "held", reason=decision.reason)
        return compact(
            "run", ok=False, task=task_id, state=task["state"] if decision.action == "wait" else "held",
            summary=f"{decision.action}: {decision.reason}", reason=decision.reason,
        )

    account = next((a for a in store.list_accounts() if a["alias"] == decision.account), None)
    if not account:
        return compact("run", ok=False, task=task_id, summary="admitted account disappeared")

    spec = task["spec"]
    write_mode = bool(spec.get("write"))
    base_cwd = Path(repo_cwd or spec.get("cwd") or Path.cwd()).resolve()
    run_cwd = base_cwd
    base_sha: str | None = None
    if write_mode:
        run_cwd, _branch, base_sha = create_worktree(base_cwd, state_root, f"t{task_id}")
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

    permission = str(spec.get("permission") or ("write" if write_mode else "read-only"))
    res = run_attempt(
        store,
        task_id,
        account,
        prompt,
        run_cwd,
        logs_dir,
        permission=permission,
        model=spec.get("model"),
        effort=spec.get("effort"),
        wall_timeout_s=float(spec.get("timeout_s") or 600.0),
        base_sha=base_sha,
    )

    if not res["ok"]:
        store.set_task_state(task_id, "failed", reason=res.get("error_kind") or "attempt failed")
        return compact(
            "run", ok=False, task=task_id, state="failed",
            exit_code=res.get("exit_code"), served_model=res.get("served_model"),
            served_vendor=res.get("served_vendor"), proof=res.get("proof"),
            summary=res.get("summary") or "attempt failed",
            log_path=res.get("log_path"), reason=res.get("error_kind"),
        )

    head_sha = base_sha
    if write_mode:
        head_sha = commit_all(run_cwd, f"summon: task t-{task_id}")
    if head_sha and res.get("attempt_id"):
        with store.tx() as conn:
            conn.execute("UPDATE attempt SET head = ? WHERE id = ?", (head_sha, int(res["attempt_id"])))
    gate_passed: bool | None = None
    if check_argv:
        # Optional red-first proof on base commit when requested
        if spec.get("red_first") and base_sha and write_mode:
            red_wt, _rb, _ = create_worktree(base_cwd, state_root, f"t{task_id}-red", base_ref=base_sha)
            run_check(store, int(res["attempt_id"]), check_argv, red_wt, logs_dir,
                      stage="base_red", sha=base_sha, expect_nonzero=True)
        chk = run_check(store, int(res["attempt_id"]), check_argv, run_cwd, logs_dir,
                        stage="head_green", sha=head_sha)
        gate_passed = bool(chk["passed"])
        new_state = "ready" if gate_passed else "failed"
        store.set_task_state(task_id, new_state, head=head_sha,
                             reason=None if gate_passed else f"check failed (exit {chk['exit_code']})")
        extra = {"output": res.get("full_text")} if full else None
        return compact(
            "run", ok=gate_passed, task=task_id, state=new_state,
            exit_code=chk["exit_code"], head=head_sha,
            served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
            proof=res.get("proof"), gate_passed=gate_passed,
            summary=res.get("summary") or ("gate passed" if gate_passed else "gate failed"),
            log_path=chk["log_path"], extra=extra,
        )

    store.set_task_state(task_id, "unverified", head=head_sha, reason="no --check defined")
    extra = {"output": res.get("full_text")} if full else None
    return compact(
        "run", ok=True, task=task_id, state="unverified",
        exit_code=res.get("exit_code"), head=head_sha,
        served_model=res.get("served_model"), served_vendor=res.get("served_vendor"),
        proof=res.get("proof"), gate_passed=None,
        summary=res.get("summary") or "completed (unverified)",
        log_path=res.get("log_path"), extra=extra,
    )


def cockpit_lines(store: Store) -> list[str]:
    """5-line exception-first Chief Adviser cockpit rendered straight from SQLite."""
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
            if fc["status"] != "ok":
                cap_parts.append(f"{a['alias']}:{fc['kind']}:{fc['status']}")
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
    """Unified entry point for CLI, MCP, and thin surfaces."""
    root = (state_root or default_state_root(Path(args.get("cwd") or Path.cwd()))).resolve()
    with open_store(root) as store:
        reconcile_running_attempts(store)

        if verb == "run":
            if args.get("all"):
                limit = int(args.get("max") or 4)
                results = []
                for idx in range(limit):
                    queue = pick_next_queued(store, dispatch_index=idx)
                    if not queue:
                        break
                    nxt = queue[0]
                    results.append(execute_task(store, int(nxt["id"]), root, full=bool(args.get("full"))))
                return compact("run", ok=all(r["ok"] for r in results),
                               summary=f"executed {len(results)} task(s)",
                               extra={"results": results})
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
                    "role": args.get("role") or "maker",
                    "not_vendor": args.get("not_vendor"),
                }
                tid = store.add_task(spec, after=args.get("after"), parent=args.get("parent"),
                                     priority=int(args.get("priority") or 0))
                return compact("task", ok=True, task=tid, state="queued", summary=f"added task t-{tid}")
            rows = store.query("SELECT id, state, priority, head, reason FROM task ORDER BY id DESC LIMIT 50")
            return compact("task", ok=True, summary=f"{len(rows)} task(s)",
                           extra={"tasks": [dict(r) for r in rows]})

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
            if args.get("merge"):
                res = merge_gate(store, int(args["task"]), Path(args.get("cwd") or Path.cwd()).resolve(),
                                 target_branch=str(args.get("target") or "main"),
                                 require_independent_review=bool(args.get("require_review")))
                return compact("gate", ok=res["ok"], task=int(args["task"]), head=res.get("head"),
                               gate_passed=res["ok"], summary=res.get("reason") or "merged")
            tid = int(args["task"])
            att = store.query_one("SELECT id, head FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (tid,))
            if not att:
                return compact("gate", ok=False, task=tid, summary=f"no attempts for t-{tid}")
            argv = _split_check(args.get("check"))
            if not argv:
                return compact("gate", ok=False, task=tid, summary="--check required")
            chk = run_check(store, int(att["id"]), argv, Path(args.get("cwd") or Path.cwd()).resolve(),
                            root / "logs", sha=att["head"])
            return compact("gate", ok=chk["passed"], task=tid, exit_code=chk["exit_code"],
                           head=chk["sha"], gate_passed=chk["passed"],
                           summary=f"check exit={chk['exit_code']}", log_path=chk["log_path"])

        if verb == "capacity":
            mach = probe_machine(root)
            accts = store.list_accounts()
            wc = wip_counts(store)
            return compact("capacity", ok=True,
                           summary=f"ram_free={mach['memory']['free_mb']}MB accounts={len(accts)} unread={wc['unread_and_reserved']}",
                           extra={"machine": mach, "accounts": accts, "wip": wc,
                                  "sqlite_version": store.sqlite_version, "wal_reset_safe": store.wal_reset_safe})

        if verb == "status":
            if args.get("show") is not None:
                tid = int(args["show"])
                cp_text = store.render_checkpoint(tid)
                return compact("status", ok=True, task=tid,
                               summary=f"checkpoint t-{tid} ({len(cp_text)}B)",
                               extra={"checkpoint": cp_text} if args.get("full") else {"checkpoint_bytes": len(cp_text)})
            lines = cockpit_lines(store)
            unread = list_unread(store)
            return compact("status", ok=True, summary="\n".join(lines),
                           extra={"lines": lines, "unread_mail": len(unread)})

        return compact(verb, ok=False, summary=f"unknown verb: {verb}")

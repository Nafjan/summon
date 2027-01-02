"""OS probes, account sync, dual-window forecast, holds, atomic admit_and_reserve."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
try:
    import tomllib
except ImportError:  # Python 3.10 stdlib compatibility
    tomllib = None  # type: ignore[assignment]
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_core.lease import (
    DEFAULT_MAX_UNREAD, _attempt_reconciled_in_events, acquire_lease,
    max_unread_wip, unreconciled_resource_blocker, wip_counts,
)
from summon_core.store import Store, now_ms

QUOTA_STALE_MS = 6 * 3600 * 1000
DEFAULT_PIN_MAX_AGE_DAYS = 30
INFRA_BREAKER_KINDS = frozenset({"provider_error", "spawn_failed", "stdout_drain_incomplete"})
BREAKER_WINDOW_MS = 15 * 60 * 1000
BREAKER_COOLDOWN_S = 300.0
_SIG_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_SIG_SHA_RE = re.compile(r"\b[0-9a-f]{12,64}\b", re.I)
_SIG_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_SIG_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/)[\w./\\-]+")
_SIG_DUR_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|min|m)\b", re.I)
_DEFAULT_CLI_VENDORS = {
    "claude": "anthropic",
    "codex": "openai",
    "agy": "google",
    "kimi": "moonshot",
}


def _probe_linux_cgroup_limits(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
) -> dict[str, int | None]:
    """Read tightest ancestor cgroup v2 memory and PID headroom."""
    rel = ""
    if proc_cgroup.is_file():
        try:
            for ln in proc_cgroup.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln.startswith("0::"):
                    rel = ln[3:].strip()
                    break
        except OSError:
            pass
    root_res = cgroup_root.resolve()
    cur = (root_res / rel.lstrip("/")).resolve() if rel else root_res
    try:
        cur.relative_to(root_res)
    except ValueError:
        cur = root_res
    dirs: list[Path] = []
    node = cur
    while True:
        dirs.append(node)
        if node == root_res or node.parent == node:
            break
        node = node.parent

    total_mb: int | None = None
    free_mb: int | None = None
    pids_headroom: int | None = None
    for d in dirs:
        try:
            mm_p, mc_p = d / "memory.max", d / "memory.current"
            if mm_p.is_file() and mc_p.is_file():
                mm_s = mm_p.read_text(encoding="utf-8").strip()
                mc_s = mc_p.read_text(encoding="utf-8").strip()
                if mm_s.isdigit() and mc_s.isdigit():
                    mm, mc = int(mm_s), int(mc_s)
                    t_mb = mm // 1048576
                    f_mb = max(0, (mm - mc) // 1048576)
                    total_mb = t_mb if total_mb is None else min(total_mb, t_mb)
                    free_mb = f_mb if free_mb is None else min(free_mb, f_mb)
        except OSError:
            pass
        try:
            pm_p, pc_p = d / "pids.max", d / "pids.current"
            if pm_p.is_file() and pc_p.is_file():
                pm_s = pm_p.read_text(encoding="utf-8").strip()
                pc_s = pc_p.read_text(encoding="utf-8").strip()
                if pm_s.isdigit() and pc_s.isdigit():
                    head = max(0, int(pm_s) - int(pc_s))
                    pids_headroom = head if pids_headroom is None else min(pids_headroom, head)
        except OSError:
            pass
    return {"total_mb": total_mb, "free_mb": free_mb, "pids_headroom": pids_headroom}


def probe_memory_mb() -> dict[str, Any]:
    if os.name == "nt":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MemStatus()
            st.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return {
                    "total_mb": int(st.ullTotalPhys // (1024 * 1024)),
                    "free_mb": int(st.ullAvailPhys // (1024 * 1024)),
                    "source": "GlobalMemoryStatusEx",
                }
        except Exception:
            pass
    elif os.path.exists("/proc/meminfo"):
        try:
            vals: dict[str, int] = {}
            for line in open("/proc/meminfo", "r", encoding="utf-8"):
                k, _, rest = line.partition(":")
                tok = rest.strip().split()
                if tok and tok[0].isdigit():
                    vals[k] = int(tok[0]) // 1024
            if "MemTotal" in vals:
                host_total = vals["MemTotal"]
                host_free = vals.get("MemAvailable", vals.get("MemFree", 0))
                cg = _probe_linux_cgroup_limits()
                if cg["free_mb"] is not None:
                    eff_free = min(host_free, cg["free_mb"])
                    eff_total = min(host_total, cg["total_mb"]) if cg["total_mb"] is not None else host_total
                    return {
                        "total_mb": eff_total, "free_mb": eff_free,
                        "host_free_mb": host_free, "cgroup_free_mb": cg["free_mb"],
                        "pids_headroom": cg["pids_headroom"], "source": "/proc/meminfo+cgroupv2",
                    }
                return {"total_mb": host_total, "free_mb": host_free,
                        "pids_headroom": cg["pids_headroom"], "source": "/proc/meminfo"}
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            tot_raw = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=3).strip()
            total_mb = int(tot_raw) // (1024 * 1024)
            vm_out = subprocess.check_output(["vm_stat"], text=True, timeout=3)
            pm = re.search(r"page size of (\d+) bytes", vm_out)
            if not pm:
                return {"total_mb": total_mb, "free_mb": None, "source": "sysctl"}
            page_sz = int(pm.group(1))
            pages = 0
            for key in ("Pages free", "Pages speculative", "Pages purgeable"):
                km = re.search(rf"^{re.escape(key)}:\s+(\d+)", vm_out, re.M)
                if km:
                    pages += int(km.group(1))
            return {"total_mb": total_mb, "free_mb": (pages * page_sz) // (1024 * 1024), "source": "vm_stat"}
        except Exception:
            pass
    return {"total_mb": None, "free_mb": None, "source": "unknown"}


def probe_machine(disk_path: Path | None = None) -> dict[str, Any]:
    target = disk_path or Path.home()
    try:
        disk_free_gb = round(shutil.disk_usage(str(target)).free / (1024 ** 3), 1)
    except OSError:
        disk_free_gb = None
    return {
        "os": platform.system(), "arch": platform.machine(), "cpus": os.cpu_count(),
        "memory": probe_memory_mb(), "disk_free_gb": disk_free_gb, "observed_at": now_ms(),
    }


def sync_accounts_from_registry(store: Store, registry_path: Path | None = None) -> int:
    """Import private ~/.agents/summon-accounts.json into SQLite; zero-ceremony fallback."""
    raw_path = registry_path or Path(os.environ.get("SUMMON_ACCOUNTS_FILE") or (Path.home() / ".agents" / "summon-accounts.json"))
    synced = 0
    if raw_path.exists():
        try:
            data = json.loads(raw_path.read_text(encoding="utf-8"))
            accounts = data.get("accounts") if isinstance(data, dict) else {}
            if isinstance(accounts, dict):
                for alias, info in accounts.items():
                    if not isinstance(info, dict) or not info.get("cli"):
                        continue
                    cli = str(info["cli"])
                    profile = str(info.get("home") or f"default:{cli}")
                    new_slots = max(1, int(info.get("slots") or 2))
                    new_policy_json = json.dumps(info.get("policy") or {})
                    # Read-only pre-check skips write tx & duplicate account.upsert event when unchanged
                    ro_prev = store.query_one(
                        "SELECT cli, profile, slots, auth, auth_expires_ms, quota_json, policy_json FROM account WHERE alias = ?",
                        (alias,),
                    )
                    def _merge_acct(prev_row: Any) -> tuple[str, int | None, str]:
                        prev_q = json.loads(prev_row["quota_json"]) if (prev_row and prev_row["quota_json"]) else []
                        merged_q: dict[str, dict[str, Any]] = {}
                        for src_list in (prev_q, info.get("quota") or []):
                            for w in src_list:
                                if not isinstance(w, dict):
                                    continue
                                k = str(w.get("kind") or "unknown")
                                old_w = merged_q.get(k)
                                if old_w is None or int(w.get("observed_at_ms") or 0) >= int(old_w.get("observed_at_ms") or 0):
                                    merged_q[k] = w
                        reg_auth = str(info.get("auth_status") or "")
                        av = reg_auth if reg_auth not in ("", "unknown") else (prev_row["auth"] if prev_row else "unknown")
                        reg_exp = info.get("auth_expires_ms")
                        prev_exp = prev_row["auth_expires_ms"] if prev_row else None
                        ev = max(int(x) for x in (reg_exp, prev_exp) if x is not None) if (reg_exp is not None or prev_exp is not None) else None
                        return av, ev, json.dumps(list(merged_q.values()))

                    ro_auth, ro_exp, ro_qjson = _merge_acct(ro_prev)
                    if (ro_prev and ro_prev["cli"] == cli and ro_prev["profile"] == profile
                            and int(ro_prev["slots"]) == new_slots and ro_prev["auth"] == ro_auth
                            and ro_prev["auth_expires_ms"] == ro_exp
                            and ro_prev["quota_json"] == ro_qjson and ro_prev["policy_json"] == new_policy_json):
                        continue
                    # Read, timestamp-merge, and upsert atomically inside one BEGIN IMMEDIATE tx
                    with store.tx() as conn:
                        prev = conn.execute(
                            "SELECT cli, profile, slots, auth, auth_expires_ms, quota_json, policy_json FROM account WHERE alias = ?",
                            (alias,),
                        ).fetchone()
                        auth_val, exp_val, qjson = _merge_acct(prev)
                        if (prev and prev["cli"] == cli and prev["profile"] == profile
                                and int(prev["slots"]) == new_slots and prev["auth"] == auth_val
                                and prev["auth_expires_ms"] == exp_val
                                and prev["quota_json"] == qjson and prev["policy_json"] == new_policy_json):
                            continue
                        conn.execute(
                            """INSERT INTO account(alias, cli, profile, slots, auth, auth_expires_ms, quota_json, policy_json)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                               ON CONFLICT(alias) DO UPDATE SET
                                 cli=excluded.cli, profile=excluded.profile, slots=excluded.slots,
                                 auth=excluded.auth, auth_expires_ms=excluded.auth_expires_ms,
                                 quota_json=excluded.quota_json, policy_json=excluded.policy_json""",
                            (alias, cli, profile, new_slots, auth_val, exp_val, qjson, new_policy_json),
                        )
                        store.append_event("account.upsert", {"alias": alias, "cli": cli}, conn=conn)
                    synced += 1
        except Exception:
            pass
    # Zero-ceremony Level 1: if store still has zero accounts, register available local CLIs
    if not store.list_accounts():
        for cli in ("claude", "codex", "opencode", "agy"):
            if shutil.which(cli):
                store.upsert_account(cli, cli, f"default:{cli}", slots=2, auth="unknown")
                synced += 1
    return synced


def forecast_window(
    window: dict[str, Any], *, reserve_pct: float = 20.0,
    needed_until_ms: int | None = None, now: int | None = None,
) -> dict[str, Any]:
    """Forecast exhaustion across a quota window; expired/stale readings stay 'unknown'."""
    ts = now_ms() if now is None else now
    remaining = window.get("remaining_pct")
    if remaining is None:
        return {"kind": window.get("kind", "unknown"), "status": "unknown", "exhausts_at_ms": None}
    obs = window.get("observed_at_ms")
    reset_at = window.get("reset_at_ms")
    if obs is not None and (ts - int(obs)) > QUOTA_STALE_MS:
        return {"kind": window.get("kind", "unknown"), "status": "unknown", "exhausts_at_ms": None}
    if reset_at is not None and int(reset_at) <= ts:
        return {"kind": window.get("kind", "unknown"), "status": "unknown", "exhausts_at_ms": None}
    usable = float(remaining) - float(reserve_pct)
    if usable <= 0:
        return {"kind": window.get("kind", "unknown"), "status": "below_reserve",
                "remaining_pct": remaining, "exhausts_at_ms": ts, "reset_at_ms": reset_at}
    burn = window.get("burn_pct_per_hour")
    exhausts_at = None
    if burn is not None and float(burn) > 0:
        exhausts_at = ts + int((usable / float(burn)) * 3600 * 1000)
    shortfall = bool(
        exhausts_at is not None and needed_until_ms is not None
        and exhausts_at < needed_until_ms and (reset_at is None or int(reset_at) > exhausts_at)
    )
    return {"kind": window.get("kind", "unknown"), "status": "shortfall" if shortfall else "ok",
            "remaining_pct": remaining, "exhausts_at_ms": exhausts_at, "reset_at_ms": reset_at}


def add_quota_brake(store: Store, account: str, reason: str, until_ms: int, substitute_route: str | None) -> int:
    sub = (substitute_route or "").strip()
    if not sub:
        raise ValueError("quota_brake requires a valid substitute_route (no silent stranding)")
    if sub == account:
        raise ValueError("quota_brake substitute_route must differ from target account")
    accts = {a["alias"] for a in store.list_accounts()}
    if accts and sub not in accts:
        raise ValueError(f"quota_brake substitute_route {sub!r} is not a registered account")
    with store.tx() as conn:
        cur = conn.execute(
            "INSERT INTO hold(kind, target, reason, until_ms, substitute_route, created) VALUES ('quota_brake', ?, ?, ?, ?, ?)",
            (account, reason, int(until_ms), sub, now_ms()),
        )
        hid = int(cur.lastrowid)
        store.append_event("hold.quota_brake", {"hold_id": hid, "target": account, "substitute": sub}, conn=conn)
        return hid


def add_safety_hold(store: Store, target: str, reason: str, owner: str, review_at_ms: int) -> int:
    with store.tx() as conn:
        cur = conn.execute(
            "INSERT INTO hold(kind, target, reason, owner, review_at, created) VALUES ('safety_hold', ?, ?, ?, ?, ?)",
            (target, f"MANUAL_REQUIRED: {reason}", owner, int(review_at_ms), now_ms()),
        )
        hid = int(cur.lastrowid)
        store.append_event("hold.safety", {"hold_id": hid, "target": target, "owner": owner}, conn=conn)
        return hid


def add_cooldown(store: Store, account: str, reason: str, duration_s: float = 60.0) -> int:
    until = now_ms() + int(max(5.0, duration_s) * 1000)
    with store.tx() as conn:
        cur = conn.execute(
            "INSERT INTO hold(kind, target, reason, until_ms, created) VALUES ('cooldown', ?, ?, ?, ?)",
            (account, reason, until, now_ms()),
        )
        hid = int(cur.lastrowid)
        store.append_event("hold.cooldown", {"hold_id": hid, "target": account, "until_ms": until}, conn=conn)
        return hid


@dataclass
class AdmissionDecision:
    action: str  # "admit" | "wait" | "hold"
    account: str | None = None
    cli: str | None = None
    reason: str = ""
    fallback_used: bool = False


def _active_holds(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    ts = now_ms()
    rows = conn.execute("SELECT * FROM hold WHERE active = 1 AND (until_ms IS NULL OR until_ms > ?)", (ts,)).fetchall()
    by_target: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_target.setdefault(str(r["target"]), []).append(dict(r))
    return by_target


_attempt_event_reconciled = _attempt_reconciled_in_events


def unresolved_task_attempt_reason(conn: sqlite3.Connection, task_id: int) -> str | None:
    """Return refusal reason if any attempt of task_id is unresolved (even with no lease)."""
    tid = int(task_id)
    mc = conn.execute(
        "SELECT 1 FROM lease WHERE resource = ? AND (indeterminate = 1 OR expires > ?)",
        (f"merge:{tid}", now_ms()),
    ).fetchone()
    if mc is not None:
        return f"merge in progress for t-{tid}"
    pin = conn.execute(
        "SELECT l.resource, a.id FROM lease l JOIN attempt a ON a.id = l.holder "
        "WHERE a.task = ? AND l.indeterminate = 1 LIMIT 1",
        (tid,),
    ).fetchone()
    if pin is not None:
        return f"t-{tid} has pinned indeterminate lease {pin['resource']} on attempt#{pin['id']} (reconcile first)"
    open_att = conn.execute(
        "SELECT id FROM attempt WHERE task = ? AND ended IS NULL LIMIT 1",
        (tid,),
    ).fetchone()
    if open_att is not None:
        return f"t-{tid} has open attempt#{open_att['id']}"
    unsettled_rows = conn.execute(
        "SELECT id FROM attempt "
        "WHERE task = ? AND pid IS NULL AND launch_state IN ('spawning', 'aborted') "
        "ORDER BY id DESC",
        (tid,),
    ).fetchall()
    for u in unsettled_rows:
        if not _attempt_event_reconciled(conn, tid, int(u["id"])):
            return f"t-{tid} has unsettled pre-PID launch on attempt#{u['id']} (reconcile first)"
    unrec_rows = conn.execute(
        "SELECT id, phase, error FROM attempt "
        "WHERE task = ? AND ("
        "  phase IN ('cleanup_unverified', 'uncertain') "
        "  OR (error IN ('cleanup_unverified', 'supervisor_crashed', 'orphaned_process') AND COALESCE(phase, '') <> 'reconciled')"
        ") ORDER BY id DESC",
        (tid,),
    ).fetchall()
    for ur in unrec_rows:
        if not _attempt_event_reconciled(conn, tid, int(ur["id"])):
            lbl = "cleanup_unverified" if ur["phase"] == "cleanup_unverified" else (ur["error"] or ur["phase"])
            return f"t-{tid} has unreconciled {lbl} on attempt#{ur['id']} (reconcile first)"
    return None


def _task_block_reason(
    conn: sqlite3.Connection, task: dict[str, Any], *,
    ram_floor_mb: int = 2048, max_unread_results: int = DEFAULT_MAX_UNREAD,
    free_ram_mb: int | None = None,
) -> tuple[str, str] | None:
    spec = task.get("spec") or {}
    role = str(spec.get("role") or "maker")
    if task.get("state") == "cancelled":
        return ("hold", "task cancelled")
    for pred in task.get("after") or []:
        row = conn.execute("SELECT state FROM task WHERE id = ?", (int(pred),)).fetchone()
        ok_states = ("ready", "done", "unverified") if role in ("synth", "review") else ("ready", "done")
        if not row or row["state"] not in ok_states:
            return ("wait", f"blocked_on t-{pred}")
    if spec.get("safety_stopped"):
        return ("hold", "MANUAL_REQUIRED: provider safety stop")
    if task.get("state") == "unknown":
        return ("hold", "MANUAL_REQUIRED: uncertain remote execution state")
    tid = task.get("id")
    if tid is not None:
        unres = unresolved_task_attempt_reason(conn, int(tid))
        if unres is not None:
            if unres.startswith(f"t-{int(tid)} has open attempt"):
                return ("wait", unres)
            return ("hold", f"MANUAL_REQUIRED: {unres}")
    if spec.get("requires_paid") and not spec.get("paid_consent"):
        return ("hold", "MANUAL_REQUIRED: first paid spend requires explicit consent")
    if role not in ("review", "merge", "synth"):
        wip_cap = max_unread_wip() if max_unread_results == DEFAULT_MAX_UNREAD else max_unread_results
        unread_n = conn.execute("SELECT COUNT(*) FROM task WHERE state IN ('ready', 'unverified')").fetchone()[0]
        running_m = conn.execute(
            """SELECT COUNT(*) FROM task WHERE state = 'running'
               AND COALESCE(json_extract(spec_json, '$.role'), 'maker') NOT IN ('review','merge','synth')"""
        ).fetchone()[0]
        if int(unread_n) + int(running_m) >= wip_cap:
            return ("wait", f"backpressure: unread+reserved={int(unread_n)+int(running_m)}>={wip_cap}")
    mem = probe_memory_mb() if free_ram_mb is None else {"free_mb": free_ram_mb}
    free = mem.get("free_mb")
    if free is not None and free < ram_floor_mb:
        return ("wait", f"ram below floor ({free}MB < {ram_floor_mb}MB)")
    if mem.get("pids_headroom") is not None and int(mem["pids_headroom"]) < 32:
        return ("wait", f"cgroup pids headroom below floor ({mem['pids_headroom']} < 32)")
    if spec.get("write") and spec.get("cwd"):
        raw_df = os.environ.get("SUMMON_DISK_FLOOR_MB")
        disk_floor_mb = int(raw_df.strip()) if (raw_df and raw_df.strip().isdigit()) else 2048
        try:
            disk_free_mb = shutil.disk_usage(str(spec["cwd"])).free // (1024 * 1024)
            if disk_free_mb < disk_floor_mb:
                return ("wait", f"disk below floor ({disk_free_mb}MB < {disk_floor_mb}MB)")
        except OSError:
            pass
    return None


def _account_ineligible_reason(
    conn: sqlite3.Connection, acct: dict[str, Any], task: dict[str, Any], holds: dict[str, list[dict[str, Any]]],
) -> str | None:
    spec = task.get("spec") or {}
    alias, cli = acct["alias"], acct["cli"]
    not_vendor = (spec.get("not_vendor") or "").strip().lower() or None
    permission = str(spec.get("permission") or ("write" if spec.get("write") else "read-only"))
    try:
        ad = get_adapter(cli)
        if permission == "read-only" and not ad.supports_read_only:
            return f"{alias}: no_readonly"
    except KeyError:
        return f"{alias}: unknown_adapter"
    if not_vendor and _DEFAULT_CLI_VENDORS.get(cli) == not_vendor:
        return f"{alias}: excluded_vendor({not_vendor})"
    acct_holds = holds.get(alias, []) + holds.get(cli, [])
    if any(h["kind"] == "safety_hold" for h in acct_holds):
        return f"{alias}: MANUAL_REQUIRED safety_hold"
    brakes = [h for h in acct_holds if h["kind"] == "quota_brake"]
    if brakes:
        return f"{alias}: quota_brake -> {brakes[0]['substitute_route']}"
    if any(h["kind"] == "cooldown" for h in acct_holds):
        return f"{alias}: cooldown"
    if acct["auth"] in ("expired", "invalid", "unauthenticated"):
        return f"{alias}: auth_{acct['auth']}"
    if acct.get("auth_expires_ms") and int(acct["auth_expires_ms"]) <= now_ms():
        return f"{alias}: auth_expired"
    live_n = conn.execute("SELECT COUNT(*) FROM attempt WHERE account = ? AND ended IS NULL", (alias,)).fetchone()[0]
    if int(live_n) >= int(acct["slots"]):
        return f"{alias}: slots full"
    reserve_pct = float((acct.get("policy") or {}).get("reserve_percent", 20.0))
    for win in acct.get("quota") or []:
        fc = forecast_window(win, reserve_pct=reserve_pct, needed_until_ms=task.get("due"))
        if fc["status"] in ("below_reserve", "shortfall"):
            return f"{alias}: {fc['kind']}:{fc['status']}"
    return None


def _evaluate_admit(
    store: Store,
    conn: sqlite3.Connection,
    task: dict[str, Any],
    *,
    ram_floor_mb: int = 2048,
    max_unread_results: int = DEFAULT_MAX_UNREAD,
    free_ram_mb: int | None = None,
) -> AdmissionDecision:
    blocked = _task_block_reason(conn, task, ram_floor_mb=ram_floor_mb, max_unread_results=max_unread_results, free_ram_mb=free_ram_mb)
    if blocked is not None:
        return AdmissionDecision(blocked[0], reason=blocked[1])

    spec = task.get("spec") or {}
    acct_rows = conn.execute("SELECT * FROM account ORDER BY alias").fetchall()
    if not acct_rows:
        return AdmissionDecision("hold", reason="no configured accounts (run summon setup or accounts add)")
    accounts = [{
        "alias": r["alias"], "cli": r["cli"], "profile": r["profile"], "slots": r["slots"],
        "auth": r["auth"], "auth_expires_ms": r["auth_expires_ms"],
        "quota": json.loads(r["quota_json"]), "policy": json.loads(r["policy_json"]),
    } for r in acct_rows]

    holds = _active_holds(conn)
    exact_model = bool(spec.get("exact_model"))
    side_effects = bool(spec.get("side_effects"))
    preferred_cli = spec.get("cli")
    preferred_acct = spec.get("account")
    not_vendor = (spec.get("not_vendor") or "").strip().lower() or None
    strict_route = bool(spec.get("strict_route"))
    fallback_allowed = (not exact_model) and (not side_effects) and (not not_vendor) and (not strict_route)

    # Honor explicit quota_brake substitute_route ahead of generic fallback!
    substitute_alias: str | None = None
    if preferred_acct:
        pbrakes = [h for h in holds.get(preferred_acct, []) if h["kind"] == "quota_brake" and h.get("substitute_route")]
        if pbrakes:
            substitute_alias = str(pbrakes[0]["substitute_route"])

    ordered = sorted(
        accounts,
        key=lambda a: (
            0 if (preferred_acct and a["alias"] == preferred_acct) else (1 if (substitute_alias and a["alias"] == substitute_alias) else 2),
            0 if (preferred_cli and a["cli"] == preferred_cli) else 1,
            a["alias"],
        ),
    )

    reasons: list[str] = []
    for acct in ordered:
        alias, cli = acct["alias"], acct["cli"]
        is_primary = (not preferred_acct or alias == preferred_acct) and (not preferred_cli or cli == preferred_cli)
        is_sub = bool(substitute_alias and alias == substitute_alias)
        if not is_primary and not fallback_allowed and not not_vendor and not (is_sub and not strict_route and not exact_model and not side_effects):
            continue
        if preferred_acct and alias != preferred_acct and not fallback_allowed and not (is_sub and not strict_route and not exact_model and not side_effects):
            continue
        if preferred_cli and cli != preferred_cli and not fallback_allowed and not (is_sub and not strict_route and not exact_model and not side_effects):
            continue
        inel = _account_ineligible_reason(conn, acct, task, holds)
        if inel is not None:
            reasons.append(inel)
            continue
        return AdmissionDecision(
            action="admit", account=alias, cli=cli,
            reason="admitted" if is_primary else (f"quota_brake substitute for {preferred_acct}" if is_sub else f"auto_fallback from {preferred_acct or preferred_cli}"),
            fallback_used=not is_primary,
        )

    if exact_model or side_effects or not_vendor or strict_route:
        return AdmissionDecision("hold", reason=f"strict constraint unsatisfied ({'; '.join(reasons[:3]) or 'no matching route'})")
    if reasons and all(("slots full" in r or "cooldown" in r) for r in reasons):
        return AdmissionDecision("wait", reason="; ".join(reasons[:3]))
    return AdmissionDecision("hold", reason="; ".join(reasons[:3]) or "no eligible account")


def admit(
    store: Store, task: dict[str, Any], *, ram_floor_mb: int = 2048,
    max_unread_results: int = DEFAULT_MAX_UNREAD, free_ram_mb: int | None = None,
) -> AdmissionDecision:
    return _evaluate_admit(
        store, store._conn, task, ram_floor_mb=ram_floor_mb,
        max_unread_results=max_unread_results, free_ram_mb=free_ram_mb,
    )


def admit_and_reserve(
    store: Store, task_id: int, supervisor: str, *,
    ram_floor_mb: int = 2048, max_unread_results: int = DEFAULT_MAX_UNREAD,
    free_ram_mb: int | None = None, lease_resource: str | None = None,
) -> tuple[AdmissionDecision, int | None, int | None]:
    """Atomic BEGIN IMMEDIATE: recheck eligibility, reserve slot/WIP, create attempt & lease."""
    with store.tx() as conn:
        trow = conn.execute("SELECT * FROM task WHERE id = ?", (int(task_id),)).fetchone()
        if not trow or trow["state"] != "queued":
            return AdmissionDecision("wait", reason="task not queued"), None, None
        task = dict(trow)
        task["spec"] = json.loads(task.pop("spec_json"))
        task["after"] = [
            int(r["predecessor"]) for r in conn.execute("SELECT predecessor FROM task_after WHERE task = ?", (int(task_id),))
        ]
        decision = _evaluate_admit(
            store, conn, task, ram_floor_mb=ram_floor_mb,
            max_unread_results=max_unread_results, free_ram_mb=free_ram_mb,
        )
        if decision.action != "admit":
            if decision.action == "hold":
                conn.execute("UPDATE task SET state = 'held', reason = ? WHERE id = ?", (decision.reason, int(task_id)))
            return decision, None, None

        spec = task.get("spec") or {}
        check_res: list[str] = []
        if lease_resource:
            check_res.append(lease_resource)
        if spec.get("resume_ref") and decision.cli:
            check_res.append(f"session:{decision.cli}:{spec['resume_ref']}")
        if spec.get("write") and spec.get("cwd"):
            check_res.append(f"worktree:{Path(str(spec['cwd'])).resolve()}")
        for res_key in check_res:
            blk = unreconciled_resource_blocker(conn, res_key)
            if blk is not None:
                hold_r = f"MANUAL_REQUIRED: {blk}"
                conn.execute("UPDATE task SET state = 'held', reason = ? WHERE id = ?", (hold_r, int(task_id)))
                return AdmissionDecision("hold", reason=hold_r), None, None

        cur = conn.execute(
            "INSERT INTO attempt(task, account, asked, supervisor, started) VALUES (?, ?, ?, ?, ?)",
            (int(task_id), decision.account, task["spec"].get("model"), supervisor, now_ms()),
        )
        attempt_id = int(cur.lastrowid)
        # Consume one-time paid approval atomically upon reservation (Seat 3 High #10)
        if task["spec"].get("paid_consent_once"):
            new_spec = dict(task["spec"])
            new_spec.pop("paid_consent", None)
            new_spec.pop("paid_consent_once", None)
            conn.execute("UPDATE task SET spec_json = ? WHERE id = ?", (json.dumps(new_spec), int(task_id)))
        fence = None
        if lease_resource:
            fence = acquire_lease(store, lease_resource, attempt_id, conn=conn)
            if fence is None:
                raise RuntimeError(f"lease contention on {lease_resource}")
        conn.execute("UPDATE task SET state = 'running' WHERE id = ?", (int(task_id),))
        store.append_event(
            "attempt.start",
            {"attempt_id": attempt_id, "account": decision.account, "cli": decision.cli},
            task_id=int(task_id), conn=conn,
        )
        return decision, attempt_id, fence


def cost_per_verified_outcome(store: Store) -> list[dict[str, Any]]:
    """Aggregate observed cost/tokens per verified (ready/done) task by account."""
    rows = store.query(
        """SELECT a.account, a.vendor, t.state, a.result_json
           FROM attempt a JOIN task t ON t.id = a.task WHERE a.ended IS NOT NULL"""
    )
    stats: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = str(r["account"])
        s = stats.setdefault(key, {"account": key, "attempts": 0, "verified_tasks": 0, "known_cost_usd": 0.0, "unknown_cost_attempts": 0})
        s["attempts"] += 1
        if r["state"] in ("ready", "done"):
            s["verified_tasks"] += 1
        res = json.loads(r["result_json"]) if r["result_json"] else {}
        cost = (res.get("usage") or {}).get("cost_usd")
        if isinstance(cost, (int, float)):
            s["known_cost_usd"] = round(s["known_cost_usd"] + float(cost), 6)
        else:
            s["unknown_cost_attempts"] += 1
    out = []
    for s in stats.values():
        v = s["verified_tasks"]
        s["cost_per_verified_usd"] = round(s["known_cost_usd"] / v, 6) if (v > 0 and s["unknown_cost_attempts"] == 0) else "unknown"
        out.append(s)
    return out


def _clean_model_token(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not (1 <= len(s) <= 128):
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in s):
        return None
    return s


def _parse_toml_scalar(val: str) -> Any:
    if val.startswith('"'):
        end, esc = -1, False
        for i in range(1, len(val)):
            ch = val[i]
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                end = i
                break
        if end < 0:
            raise ValueError(f"unterminated TOML string: {val!r}")
        tail = val[end + 1:].strip()
        if tail and not tail.startswith("#"):
            raise ValueError(f"unexpected TOML trailing token: {val!r}")
        return json.loads(val[:end + 1])
    if val.startswith("'"):
        end = val.find("'", 1)
        if end < 0:
            raise ValueError(f"unterminated TOML literal string: {val!r}")
        tail = val[end + 1:].strip()
        if tail and not tail.startswith("#"):
            raise ValueError(f"unexpected TOML trailing token: {val!r}")
        return val[1:end]
    bare = val.split("#", 1)[0].strip()
    if bare == "true":
        return True
    if bare == "false":
        return False
    if re.fullmatch(r"0x[0-9a-fA-F_]+", bare):
        return int(bare.replace("_", ""), 16)
    if re.fullmatch(r"0o[0-7_]+", bare):
        return int(bare.replace("_", ""), 8)
    if re.fullmatch(r"0b[01_]+", bare):
        return int(bare.replace("_", ""), 2)
    if re.fullmatch(r"[+-]?[0-9_]+", bare):
        return int(bare.replace("_", ""))
    if re.fullmatch(r"[+-]?[0-9_]+\.[0-9_]+(?:[eE][+-]?[0-9_]+)?", bare):
        return float(bare.replace("_", ""))
    raise ValueError(f"unsupported TOML value: {val!r}")


def _parse_toml_multiline(val: str, lines: list[str], idx: int) -> tuple[str, int]:
    q = val[:3]
    rest = val[3:]
    parts: list[str] = []
    first = True
    while True:
        i, esc = 0, False
        while i < len(rest):
            if q == '"""' and rest[i] == "\\" and not esc:
                esc = True
            elif not esc and rest.startswith(q, i):
                tail = rest[i + 3:].strip()
                if tail and not tail.startswith("#"):
                    raise ValueError(f"unexpected TOML trailing token: {tail!r}")
                parts.append(rest[:i])
                raw_s = "\n".join(parts)
                if q == '"""':
                    buf: list[str] = []
                    j = 0
                    while j < len(raw_s):
                        c = raw_s[j]
                        if c == "\\" and j + 1 < len(raw_s):
                            buf.append(raw_s[j : j + 2])
                            j += 2
                        elif c == '"':
                            buf.append('\\"')
                            j += 1
                        elif c == "\n":
                            buf.append("\\n")
                            j += 1
                        else:
                            buf.append(c)
                            j += 1
                    return json.loads('"' + "".join(buf) + '"'), idx
                return raw_s, idx
            else:
                esc = False
            i += 1
        if not (first and rest == ""):
            parts.append(rest)
        first = False
        idx += 1
        if idx >= len(lines):
            raise ValueError("unterminated TOML multiline string")
        rest = lines[idx]


def _scan_toml_state(seg: str, depth: int, ml_q: str | None) -> tuple[int, str | None]:
    i, in_q, esc = 0, None, False
    while i < len(seg):
        if ml_q is not None:
            if ml_q == '"""' and seg[i] == "\\" and not esc:
                esc = True
            elif not esc and seg.startswith(ml_q, i):
                ml_q, i = None, i + 2
            else:
                esc = False
        elif in_q is not None:
            esc = (in_q == '"' and seg[i] == "\\" and not esc)
            if not esc and seg[i] == in_q:
                in_q = None
        elif seg.startswith('"""', i) or seg.startswith("'''", i):
            ml_q, i = seg[i:i + 3], i + 2
        elif seg[i] in ('"', "'"):
            in_q = seg[i]
        elif seg[i] == "#":
            break
        elif seg[i] in "[{":
            depth += 1
        elif seg[i] in "]}":
            depth = max(0, depth - 1)
        i += 1
    return depth, ml_q


def _parse_toml_top_level(text: str) -> dict[str, Any]:
    """Parse top-level TOML keys using stdlib tomllib (3.11+) or minimal 3.10 fallback."""
    if tomllib is not None:
        return tomllib.loads(text)
    out: dict[str, Any] = {}
    lines = text.lstrip("\ufeff").splitlines()
    depth, ml_q, idx = 0, None, 0
    while idx < len(lines):
        raw_line = lines[idx]
        if ml_q is not None or depth > 0:
            depth, ml_q = _scan_toml_state(raw_line, depth, ml_q)
            idx += 1
            continue
        line = raw_line.strip()
        if not line or line.startswith("#"):
            idx += 1
            continue
        if line.startswith("["):
            break
        if "=" not in line:
            raise ValueError(f"invalid TOML line: {line!r}")
        key, rhs = line.split("=", 1)
        k, val = key.strip().strip('"').strip("'"), rhs.strip()
        if not k or not val:
            raise ValueError(f"invalid TOML entry: {line!r}")
        if val.startswith(('"""', "'''")):
            out[k], idx = _parse_toml_multiline(val, lines, idx)
            idx += 1
            continue
        if val.startswith(("[", "{")):
            depth, ml_q = _scan_toml_state(val, 0, None)
            idx += 1
            continue
        out[k] = _parse_toml_scalar(val)
        idx += 1
    return out


def probe_cli_default_model(cli: str, account_home: str | None = None) -> dict[str, Any]:
    """Read only the non-secret CLI default model setting (0 tokens, never reads auth)."""
    cli_key = (cli or "").strip().lower()
    home = None if (not account_home or str(account_home).startswith("default")) else str(account_home)
    candidates: list[tuple[Path, str, tuple[str, ...]]] = []

    if cli_key == "codex":
        base = Path(home) if home else (Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex")
        candidates.append((base / "config.toml", "toml", ("model",)))
    elif cli_key == "claude":
        base = Path(home) if home else (Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude")
        candidates.append((base / "settings.json", "json", ("model",)))
    elif cli_key == "opencode":
        if home:
            candidates.append((Path(home) / "opencode.json", "json", ("model",)))
        else:
            if os.environ.get("XDG_CONFIG_HOME"):
                candidates.append((Path(os.environ["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json", "json", ("model",)))
            candidates.append((Path.home() / ".config" / "opencode" / "opencode.json", "json", ("model",)))
    elif cli_key == "kimi":
        if home:
            candidates.append((Path(home) / "config.toml", "toml", ("default_model", "model")))
        else:
            if os.environ.get("KIMI_CODE_HOME"):
                candidates.append((Path(os.environ["KIMI_CODE_HOME"]) / "config.toml", "toml", ("default_model", "model")))
            if os.environ.get("KIMI_HOME"):
                candidates.append((Path(os.environ["KIMI_HOME"]) / "config.toml", "toml", ("default_model", "model")))
            candidates.append((Path.home() / ".kimi" / "config.toml", "toml", ("default_model", "model")))
    else:
        return {"model": None, "source": None}

    for cfg_path, fmt, keys in candidates:
        if not cfg_path.is_file():
            continue
        try:
            if fmt == "toml":
                data = _parse_toml_top_level(cfg_path.read_text(encoding="utf-8"))
            else:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            for k in keys:
                model = _clean_model_token(data.get(k))
                if model:
                    return {"model": model, "source": str(cfg_path)}
        except (OSError, ValueError, TypeError):
            continue
    return {"model": None, "source": None}


def check_model_pin_freshness(
    model: str | None,
    pinned_at: str | None,
    *,
    cli: str = "",
    cli_default: str | None = None,
    max_age_days: int = DEFAULT_PIN_MAX_AGE_DAYS,
    require_date: bool = False,
    now_utc: datetime | None = None,
) -> list[str]:
    """Return drift/staleness warnings for an explicit or saved model pin."""
    if not model:
        return []
    warnings: list[str] = []
    if cli_default and model != cli_default:
        warnings.append(f"model_override: pinned {model!r} differs from {cli or 'cli'} default {cli_default!r}")
    if pinned_at:
        try:
            dt = datetime.fromisoformat(str(pinned_at).strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            warnings.append(f"pin_undated: model {model!r} has invalid pinned_at {pinned_at!r}")
        else:
            age_days = ((now_utc or datetime.now(timezone.utc)) - dt).total_seconds() / 86400.0
            if age_days > max_age_days:
                suffix = f"; {cli or 'cli'} default is {cli_default!r}" if (cli_default and cli_default != model) else ""
                warnings.append(f"pin_stale: model {model!r} pinned {int(age_days)}d ago (>{int(max_age_days)}d){suffix}")
    elif require_date:
        warnings.append(f"pin_undated: saved pin {model!r} has no pinned_at date (check CLI default regularly)")
    return warnings


def inspect_account_model_state(account: dict[str, Any]) -> dict[str, Any]:
    """Inspect one account's native CLI default and any saved policy pin warnings."""
    raw_home = account.get("profile") or account.get("home")
    acct_home = None if (not raw_home or str(raw_home).startswith("default")) else str(raw_home)
    cli = str(account.get("cli") or "")
    dm = probe_cli_default_model(cli, acct_home)
    policy = account.get("policy") or {}
    warnings: list[str] = []
    if policy.get("pinned_model"):
        warnings = check_model_pin_freshness(
            str(policy["pinned_model"]),
            policy.get("pinned_at"),
            cli=cli,
            cli_default=dm["model"],
            max_age_days=int(policy.get("pin_max_age_days") or DEFAULT_PIN_MAX_AGE_DAYS),
            require_date=True,
        )
    return {
        "cli_default_model": dm["model"],
        "cli_default_source": dm["source"],
        "model_warnings": warnings,
    }


def release_hold(store: Store, hold_id: int) -> bool:
    """Deactivate a quota_brake, safety_hold, or cooldown row."""
    with store.tx() as conn:
        cur = conn.execute("UPDATE hold SET active = 0 WHERE id = ? AND active = 1", (int(hold_id),))
        if cur.rowcount == 1:
            store.append_event("hold.released", {"hold_id": int(hold_id)}, conn=conn)
            return True
        return False


def persist_observed_account_state(
    store: Store, alias: str, *, rate_limits: list[dict[str, Any]] | None = None,
    auth_expires_ms: int | None = None,
) -> None:
    """Merge live rate_limit_event windows by observed_at_ms & auth expiry inside one tx."""
    with store.tx() as conn:
        row = conn.execute("SELECT quota_json, auth_expires_ms FROM account WHERE alias = ?", (alias,)).fetchone()
        if not row:
            return
        merged = {str(w.get("kind") or "unknown"): w for w in json.loads(row["quota_json"] or "[]") if isinstance(w, dict)}
        for w in rate_limits or []:
            if not isinstance(w, dict):
                continue
            k = str(w.get("kind") or "unknown")
            old = merged.get(k)
            if old is None or int(w.get("observed_at_ms") or 0) >= int(old.get("observed_at_ms") or 0):
                merged[k] = w
        old_exp = row["auth_expires_ms"]
        new_exp = max(int(x) for x in (old_exp, auth_expires_ms) if x is not None) if (old_exp is not None or auth_expires_ms is not None) else None
        conn.execute(
            "UPDATE account SET quota_json = ?, auth_expires_ms = ? WHERE alias = ?",
            (json.dumps(list(merged.values())), new_exp, alias),
        )


def count_eligible_accounts(store: Store, task: dict[str, Any]) -> int:
    """Count accounts currently permitted to run this task using shared admission predicates."""
    if _task_block_reason(store._conn, task) is not None:
        return 0
    spec = task.get("spec") or {}
    preferred_cli = spec.get("cli")
    preferred_acct = spec.get("account")
    exact_model = bool(spec.get("exact_model"))
    side_effects = bool(spec.get("side_effects"))
    not_vendor = (spec.get("not_vendor") or "").strip().lower() or None
    strict_route = bool(spec.get("strict_route"))
    fallback_allowed = (not exact_model) and (not side_effects) and (not not_vendor) and (not strict_route)
    holds = _active_holds(store._conn)
    substitute_alias: str | None = None
    if preferred_acct:
        pbrakes = [h for h in holds.get(preferred_acct, []) if h["kind"] == "quota_brake" and h.get("substitute_route")]
        if pbrakes:
            substitute_alias = str(pbrakes[0]["substitute_route"])
    count = 0
    for acct in store.list_accounts():
        alias, cli = acct["alias"], acct["cli"]
        is_primary = (not preferred_acct or alias == preferred_acct) and (not preferred_cli or cli == preferred_cli)
        is_sub = bool(substitute_alias and alias == substitute_alias)
        if not is_primary and not fallback_allowed and not not_vendor and not (is_sub and not strict_route and not exact_model and not side_effects):
            continue
        if preferred_acct and alias != preferred_acct and not fallback_allowed and not (is_sub and not strict_route and not exact_model and not side_effects):
            continue
        if preferred_cli and cli != preferred_cli and not fallback_allowed and not (is_sub and not strict_route and not exact_model and not side_effects):
            continue
        if _account_ineligible_reason(store._conn, acct, task, holds) is None:
            count += 1
    return count


def normalize_error_sig(text: str) -> str:
    """Redact paths/UUIDs/SHAs/emails/durations while keeping 3-digit HTTP codes & named errors (sig_algo=v1)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    tail = lines[-1] if lines else "unknown"
    s = _SIG_UUID_RE.sub("<uuid>", tail)
    s = _SIG_EMAIL_RE.sub("<email>", s)
    s = _SIG_PATH_RE.sub("<path>", s)
    s = _SIG_SHA_RE.sub("<sha>", s)
    s = _SIG_DUR_RE.sub("<dur>", s)
    return " ".join(s.split())[:120]


def failure_hotspots(store: Store, *, window_min: int = 60, limit: int = 10) -> list[dict[str, Any]]:
    """Aggregate recent failures by (cli, cli_version, model, error_kind, error_sig)."""
    cutoff = now_ms() - max(1, int(window_min)) * 60_000
    rows = store.query(
        """SELECT ac.cli, COALESCE(a.cli_version, 'unknown') AS cli_version,
                  COALESCE(a.served, a.asked, 'default') AS model,
                  a.error AS error_kind, COALESCE(a.error_sig, '') AS error_sig,
                  COUNT(*) AS cnt, MAX(a.ended) AS last_seen,
                  COUNT(DISTINCT a.account) AS accounts, MAX(a.id) AS sample_attempt_id
           FROM attempt a JOIN account ac ON ac.alias = a.account
           WHERE a.ended IS NOT NULL AND a.ended >= ? AND a.error IS NOT NULL
           GROUP BY ac.cli, cli_version, model, a.error, error_sig
           ORDER BY cnt DESC, last_seen DESC LIMIT ?""",
        (cutoff, max(1, int(limit))),
    )
    return [dict(r) for r in rows]


def check_and_trip_infra_breaker(
    store: Store, account_alias: str, cli: str, error_kind: str | None,
    error_sig: str | None, attempt_id: int,
) -> list[str]:
    """Ratio-based infra breaker (>=3 failures AND >=50% over 15m); skips rate_limited/auth_expired."""
    if not error_kind or error_kind not in INFRA_BREAKER_KINDS:
        return []
    cutoff = now_ms() - BREAKER_WINDOW_MS
    tripped: list[str] = []
    for scope_key, where_sql, param in (
        (account_alias, "a.account = ?", account_alias),
        (cli, "ac.cli = ?", cli),
    ):
        stat = store.query_one(
            f"""SELECT COUNT(*) AS total,
                       SUM(CASE WHEN a.error = ? THEN 1 ELSE 0 END) AS fails
                FROM attempt a JOIN account ac ON ac.alias = a.account
                WHERE {where_sql} AND a.ended IS NOT NULL AND a.ended >= ?""",
            (error_kind, param, cutoff),
        )
        total = int((stat["total"] if stat else 0) or 0)
        fails = int((stat["fails"] if stat else 0) or 0)
        if fails >= 3 and total > 0 and (fails / total) >= 0.5:
            ts = now_ms()
            existing = store.query_one(
                "SELECT id FROM hold WHERE kind = 'cooldown' AND target = ? AND active = 1 AND until_ms > ?",
                (scope_key, ts),
            )
            if not existing:
                reason = f"breaker({error_kind} {fails}/{total} sig={error_sig or 'n/a'} sample=a-{attempt_id})"
                add_cooldown(store, scope_key, reason, duration_s=BREAKER_COOLDOWN_S)
                store.append_event(
                    "wake.circuit_open",
                    {"target": scope_key, "error_kind": error_kind, "fails": fails, "total": total,
                     "error_sig": error_sig, "sample_attempt_id": int(attempt_id)},
                )
                tripped.append(scope_key)
    return tripped


_VER_CACHE: dict[tuple[str, int, int], str] = {}
_SEMVER_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)?)(?:[-+]([A-Za-z0-9.-]+))?\b")


def normalize_version(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _SEMVER_RE.search(raw)
    if not m:
        return None
    return f"{m.group(1)}-{m.group(2)}" if m.group(2) else m.group(1)


def probe_cli_version_cached(cli: str) -> str | None:
    """Return normalized semver cached by (exe_path, mtime_ns, size) to avoid 80x spawns."""
    exe = shutil.which(cli)
    if not exe:
        return None
    try:
        st = os.stat(exe)
        key = (exe, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None
    if key in _VER_CACHE:
        return _VER_CACHE[key]
    try:
        p = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        raw = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        ver = normalize_version(raw) or (raw.splitlines()[0][:60] if raw else None)
    except Exception:
        ver = None
    if ver:
        _VER_CACHE[key] = ver
    return ver


def check_cli_version_drift(cli: str, caps_path: Path | None = None) -> dict[str, Any] | None:
    """Compare live cached semver against latest tested canary entry (warn-only)."""
    live = probe_cli_version_cached(cli)
    if not live:
        return None
    fp = caps_path or Path(os.environ.get("SUMMON_CAPABILITIES_FILE") or (Path.home() / ".agents" / "capabilities.json"))
    if not fp.exists():
        return None
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        entries = [v for k, v in (data.get("clis") or {}).items() if isinstance(v, dict) and v.get("cli") == cli]
    except (OSError, ValueError):
        return None
    if not entries:
        return None
    latest = max(entries, key=lambda e: int(e.get("tested_at_ms") or 0))
    tested = normalize_version(str(latest.get("version") or "")) or str(latest.get("version") or "")
    if not tested:
        return None
    live_mm = ".".join(live.split("-")[0].split(".")[:2])
    tested_mm = ".".join(tested.split("-")[0].split(".")[:2])
    if live_mm != tested_mm:
        return {"cli": cli, "live_version": live, "tested_version": tested, "kind": "cli_version_drift"}
    return None

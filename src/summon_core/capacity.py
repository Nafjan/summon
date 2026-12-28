"""OS resource probes, dual-window quota forecasts, two-type holds, and admit(task)."""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from summon_core.lease import DEFAULT_MAX_UNREAD, wip_counts
from summon_core.store import Store, now_ms


def probe_memory_mb() -> dict[str, Any]:
    """Stdlib memory probe (Windows GlobalMemoryStatusEx / Linux /proc / macOS vm_stat)."""
    if os.name == "nt":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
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
                return {
                    "total_mb": vals["MemTotal"],
                    "free_mb": vals.get("MemAvailable", vals.get("MemFree", 0)),
                    "source": "/proc/meminfo",
                }
        except Exception:
            pass
    return {"total_mb": None, "free_mb": None, "source": "unknown"}


def probe_machine(disk_path: Path | None = None) -> dict[str, Any]:
    target = disk_path or Path.home()
    try:
        du = shutil.disk_usage(str(target))
        disk_free_gb = round(du.free / (1024 ** 3), 1)
    except OSError:
        disk_free_gb = None
    return {
        "os": platform.system(),
        "arch": platform.machine(),
        "cpus": os.cpu_count(),
        "memory": probe_memory_mb(),
        "disk_free_gb": disk_free_gb,
        "observed_at": now_ms(),
    }


def forecast_window(window: dict[str, Any], *, reserve_pct: float = 20.0, needed_until_ms: int | None = None) -> dict[str, Any]:
    """Forecast exhaustion across a quota window (never fabricates 100% from unknown)."""
    remaining = window.get("remaining_pct")
    if remaining is None:
        return {"kind": window.get("kind", "unknown"), "status": "unknown", "exhausts_at_ms": None}
    burn = window.get("burn_pct_per_hour")
    reset_at = window.get("reset_at_ms")
    usable = float(remaining) - float(reserve_pct)
    if usable <= 0:
        return {
            "kind": window.get("kind", "unknown"),
            "status": "below_reserve",
            "remaining_pct": remaining,
            "exhausts_at_ms": now_ms(),
            "reset_at_ms": reset_at,
        }
    exhausts_at = None
    if burn is not None and float(burn) > 0:
        hours_left = usable / float(burn)
        exhausts_at = now_ms() + int(hours_left * 3600 * 1000)
    shortfall = bool(
        exhausts_at is not None
        and needed_until_ms is not None
        and exhausts_at < needed_until_ms
        and (reset_at is None or reset_at > exhausts_at)
    )
    return {
        "kind": window.get("kind", "unknown"),
        "status": "shortfall" if shortfall else "ok",
        "remaining_pct": remaining,
        "exhausts_at_ms": exhausts_at,
        "reset_at_ms": reset_at,
    }


def add_quota_brake(
    store: Store,
    account: str,
    reason: str,
    until_ms: int,
    substitute_route: str | None,
) -> int:
    """Discretionary quota brake — REFUSED unless a valid substitute route is named."""
    sub = (substitute_route or "").strip()
    if not sub:
        raise ValueError("quota_brake requires a valid substitute_route (no silent stranding)")
    if sub == account:
        raise ValueError("quota_brake substitute_route must differ from target account")
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO hold(kind, target, reason, until_ms, substitute_route, created)
               VALUES ('quota_brake', ?, ?, ?, ?, ?)""",
            (account, reason, int(until_ms), sub, now_ms()),
        )
        hid = int(cur.lastrowid)
        store.append_event("hold.quota_brake", {"hold_id": hid, "target": account, "substitute": sub}, conn=conn)
        return hid


def add_safety_hold(
    store: Store,
    target: str,
    reason: str,
    owner: str,
    review_at_ms: int,
) -> int:
    """Mandatory safety/spend/auth hold — enforceable WITHOUT a substitute (MANUAL_REQUIRED)."""
    with store.tx() as conn:
        cur = conn.execute(
            """INSERT INTO hold(kind, target, reason, owner, review_at, created)
               VALUES ('safety_hold', ?, ?, ?, ?, ?)""",
            (target, f"MANUAL_REQUIRED: {reason}", owner, int(review_at_ms), now_ms()),
        )
        hid = int(cur.lastrowid)
        store.append_event("hold.safety", {"hold_id": hid, "target": target, "owner": owner}, conn=conn)
        return hid


@dataclass
class AdmissionDecision:
    action: str  # "admit" | "wait" | "hold"
    account: str | None = None
    cli: str | None = None
    reason: str = ""
    fallback_used: bool = False


def _active_holds(store: Store) -> dict[str, list[dict[str, Any]]]:
    ts = now_ms()
    rows = store.query(
        "SELECT * FROM hold WHERE active = 1 AND (until_ms IS NULL OR until_ms > ?)", (ts,)
    )
    by_target: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_target.setdefault(str(r["target"]), []).append(dict(r))
    return by_target


def admit(
    store: Store,
    task: dict[str, Any],
    *,
    ram_floor_mb: int = 2048,
    max_unread_results: int = DEFAULT_MAX_UNREAD,
    free_ram_mb: int | None = None,
) -> AdmissionDecision:
    """Pure admission check returning ADMIT(route), WAIT(reason), or HOLD(reason)."""
    spec = task.get("spec") or {}
    role = str(spec.get("role") or "maker")
    tid = int(task["id"])

    # 1. Dependencies & cancellation
    if task.get("state") == "cancelled":
        return AdmissionDecision("hold", reason="task cancelled")
    for pred in task.get("after") or []:
        pt = store.get_task(int(pred))
        if not pt or pt["state"] not in ("ready", "done"):
            return AdmissionDecision("wait", reason=f"blocked_on t-{pred}")

    # 2. Safety stop / uncertain remote state / paid consent guard
    if spec.get("safety_stopped"):
        return AdmissionDecision("hold", reason="MANUAL_REQUIRED: provider safety stop")
    if task.get("state") == "unknown":
        return AdmissionDecision("hold", reason="MANUAL_REQUIRED: uncertain remote execution state")
    if spec.get("requires_paid") and not spec.get("paid_consent"):
        return AdmissionDecision("hold", reason="MANUAL_REQUIRED: first paid spend requires explicit consent")

    # 3. WIP backpressure (reserve reviewers & mergers so makers never starve integration)
    if role not in ("review", "merge"):
        wc = wip_counts(store)
        if wc["unread_and_reserved"] >= max_unread_results:
            return AdmissionDecision(
                "wait",
                reason=f"backpressure: unread+reserved={wc['unread_and_reserved']}>={max_unread_results}",
            )

    # 4. RAM floor check
    free = free_ram_mb if free_ram_mb is not None else probe_memory_mb().get("free_mb")
    if free is not None and free < ram_floor_mb:
        return AdmissionDecision("wait", reason=f"ram below floor ({free}MB < {ram_floor_mb}MB)")

    # 5. Candidate account filtering
    accounts = store.list_accounts()
    if not accounts:
        return AdmissionDecision("hold", reason="no configured accounts (run summon setup or accounts add)")

    holds = _active_holds(store)
    exact_model = bool(spec.get("exact_model"))
    side_effects = bool(spec.get("side_effects"))
    preferred_cli = spec.get("cli")
    preferred_acct = spec.get("account")
    not_vendor = spec.get("not_vendor")
    needed_until = task.get("due")
    fallback_allowed = (not exact_model) and (not side_effects) and (not not_vendor)

    # Build ordered candidates (preferred first, then safe class alternatives)
    ordered = sorted(
        accounts,
        key=lambda a: (
            0 if (preferred_acct and a["alias"] == preferred_acct) else 1,
            0 if (preferred_cli and a["cli"] == preferred_cli) else 1,
            a["alias"],
        ),
    )

    reasons: list[str] = []
    for acct in ordered:
        alias = acct["alias"]
        cli = acct["cli"]
        is_primary = (not preferred_acct or alias == preferred_acct) and (not preferred_cli or cli == preferred_cli)
        if not is_primary and not fallback_allowed:
            continue

        acct_holds = holds.get(alias, [])
        safety = [h for h in acct_holds if h["kind"] == "safety_hold"]
        if safety:
            reasons.append(f"{alias}: {safety[0]['reason']}")
            continue
        brakes = [h for h in acct_holds if h["kind"] == "quota_brake"]
        if brakes:
            reasons.append(f"{alias}: quota_brake -> {brakes[0]['substitute_route']}")
            continue

        if acct["auth"] in ("expired", "invalid"):
            reasons.append(f"{alias}: auth_{acct['auth']}")
            continue

        # Live slot count
        live = store.query_one(
            "SELECT COUNT(*) AS c FROM attempt WHERE account = ? AND ended IS NULL",
            (alias,),
        )
        if live and int(live["c"]) >= int(acct["slots"]):
            reasons.append(f"{alias}: slots full")
            continue

        # Dual-window forecast check
        policy = acct.get("policy") or {}
        reserve_pct = float(policy.get("reserve_percent", 20.0))
        blocked_win = None
        for win in acct.get("quota") or []:
            fc = forecast_window(win, reserve_pct=reserve_pct, needed_until_ms=needed_until)
            if fc["status"] in ("below_reserve", "shortfall"):
                blocked_win = f"{fc['kind']}:{fc['status']}"
                break
        if blocked_win:
            reasons.append(f"{alias}: {blocked_win}")
            continue

        if not is_primary and not_vendor:
            continue

        return AdmissionDecision(
            action="admit",
            account=alias,
            cli=cli,
            reason="admitted" if is_primary else f"auto_fallback from {preferred_acct or preferred_cli}",
            fallback_used=not is_primary,
        )

    if exact_model or side_effects or not_vendor:
        return AdmissionDecision("hold", reason=f"strict constraint unsatisfied ({'; '.join(reasons[:3]) or 'no matching route'})")
    if reasons and all("slots full" in r for r in reasons):
        return AdmissionDecision("wait", reason="; ".join(reasons[:3]))
    return AdmissionDecision("hold", reason="; ".join(reasons[:3]) or "no eligible account")

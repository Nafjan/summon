"""OS probes, account sync, dual-window forecast, holds, atomic admit_and_reserve."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_core.lease import DEFAULT_MAX_UNREAD, acquire_lease, wip_counts
from summon_core.store import Store, now_ms

QUOTA_STALE_MS = 6 * 3600 * 1000
DEFAULT_PIN_MAX_AGE_DAYS = 30
_DEFAULT_CLI_VENDORS = {
    "claude": "anthropic",
    "codex": "openai",
    "agy": "google",
    "kimi": "moonshot",
}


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
                return {"total_mb": vals["MemTotal"], "free_mb": vals.get("MemAvailable", vals.get("MemFree", 0)),
                        "source": "/proc/meminfo"}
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
                existing = {a["alias"]: a for a in store.list_accounts()}
                for alias, info in accounts.items():
                    if not isinstance(info, dict) or not info.get("cli"):
                        continue
                    cli = str(info["cli"])
                    profile = str(info.get("home") or f"default:{cli}")
                    prev = existing.get(alias)
                    store.upsert_account(
                        alias, cli, profile,
                        slots=int(info.get("slots") or 2),
                        auth=str(info.get("auth_status") or (prev["auth"] if prev else "unknown")),
                        auth_expires_ms=info.get("auth_expires_ms") or (prev["auth_expires_ms"] if prev else None),
                        quota=info.get("quota") if info.get("quota") is not None else (prev["quota"] if prev else []),
                        policy=info.get("policy") or {},
                    )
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


def _evaluate_admit(
    store: Store,
    conn: sqlite3.Connection,
    task: dict[str, Any],
    *,
    ram_floor_mb: int = 2048,
    max_unread_results: int = DEFAULT_MAX_UNREAD,
    free_ram_mb: int | None = None,
) -> AdmissionDecision:
    spec = task.get("spec") or {}
    role = str(spec.get("role") or "maker")
    if task.get("state") == "cancelled":
        return AdmissionDecision("hold", reason="task cancelled")
    for pred in task.get("after") or []:
        row = conn.execute("SELECT state FROM task WHERE id = ?", (int(pred),)).fetchone()
        ok_states = ("ready", "done", "unverified") if role in ("synth", "review") else ("ready", "done")
        if not row or row["state"] not in ok_states:
            return AdmissionDecision("wait", reason=f"blocked_on t-{pred}")

    if spec.get("safety_stopped"):
        return AdmissionDecision("hold", reason="MANUAL_REQUIRED: provider safety stop")
    if task.get("state") == "unknown":
        return AdmissionDecision("hold", reason="MANUAL_REQUIRED: uncertain remote execution state")
    if spec.get("requires_paid") and not spec.get("paid_consent"):
        return AdmissionDecision("hold", reason="MANUAL_REQUIRED: first paid spend requires explicit consent")

    if role not in ("review", "merge", "synth"):
        unread_n = conn.execute("SELECT COUNT(*) FROM task WHERE state IN ('ready', 'unverified')").fetchone()[0]
        running_m = conn.execute(
            """SELECT COUNT(*) FROM task WHERE state = 'running'
               AND COALESCE(json_extract(spec_json, '$.role'), 'maker') NOT IN ('review','merge','synth')"""
        ).fetchone()[0]
        if int(unread_n) + int(running_m) >= max_unread_results:
            return AdmissionDecision("wait", reason=f"backpressure: unread+reserved={int(unread_n)+int(running_m)}>={max_unread_results}")

    free = free_ram_mb if free_ram_mb is not None else probe_memory_mb().get("free_mb")
    if free is not None and free < ram_floor_mb:
        return AdmissionDecision("wait", reason=f"ram below floor ({free}MB < {ram_floor_mb}MB)")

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
    permission = str(spec.get("permission") or ("write" if spec.get("write") else "read-only"))
    needed_until = task.get("due")
    fallback_allowed = (not exact_model) and (not side_effects) and (not not_vendor)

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
        alias, cli = acct["alias"], acct["cli"]
        is_primary = (not preferred_acct or alias == preferred_acct) and (not preferred_cli or cli == preferred_cli)
        if not is_primary and not fallback_allowed and not not_vendor:
            continue
        if preferred_acct and alias != preferred_acct and not fallback_allowed:
            continue
        if preferred_cli and cli != preferred_cli and not fallback_allowed:
            continue

        # Pre-admission read-only capability & vendor exclusion checks
        try:
            ad = get_adapter(cli)
            if permission == "read-only" and not ad.supports_read_only:
                reasons.append(f"{alias}: no_readonly")
                continue
        except KeyError:
            reasons.append(f"{alias}: unknown_adapter")
            continue

        if not_vendor and _DEFAULT_CLI_VENDORS.get(cli) == not_vendor:
            reasons.append(f"{alias}: excluded_vendor({not_vendor})")
            continue

        acct_holds = holds.get(alias, [])
        if any(h["kind"] == "safety_hold" for h in acct_holds):
            reasons.append(f"{alias}: MANUAL_REQUIRED safety_hold")
            continue
        brakes = [h for h in acct_holds if h["kind"] == "quota_brake"]
        if brakes:
            reasons.append(f"{alias}: quota_brake -> {brakes[0]['substitute_route']}")
            continue
        if any(h["kind"] == "cooldown" for h in acct_holds):
            reasons.append(f"{alias}: cooldown")
            continue

        if acct["auth"] in ("expired", "invalid", "unauthenticated"):
            reasons.append(f"{alias}: auth_{acct['auth']}")
            continue
        if acct.get("auth_expires_ms") and int(acct["auth_expires_ms"]) <= now_ms():
            reasons.append(f"{alias}: auth_expired")
            continue

        live_n = conn.execute("SELECT COUNT(*) FROM attempt WHERE account = ? AND ended IS NULL", (alias,)).fetchone()[0]
        if int(live_n) >= int(acct["slots"]):
            reasons.append(f"{alias}: slots full")
            continue

        reserve_pct = float((acct.get("policy") or {}).get("reserve_percent", 20.0))
        blocked = None
        for win in acct.get("quota") or []:
            fc = forecast_window(win, reserve_pct=reserve_pct, needed_until_ms=needed_until)
            if fc["status"] in ("below_reserve", "shortfall"):
                blocked = f"{fc['kind']}:{fc['status']}"
                break
        if blocked:
            reasons.append(f"{alias}: {blocked}")
            continue

        return AdmissionDecision(
            action="admit", account=alias, cli=cli,
            reason="admitted" if is_primary else f"auto_fallback from {preferred_acct or preferred_cli}",
            fallback_used=not is_primary,
        )

    if exact_model or side_effects or not_vendor:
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

        cur = conn.execute(
            "INSERT INTO attempt(task, account, asked, supervisor, started) VALUES (?, ?, ?, ?, ?)",
            (int(task_id), decision.account, task["spec"].get("model"), supervisor, now_ms()),
        )
        attempt_id = int(cur.lastrowid)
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
        base = Path(home) if home else Path.home() / ".kimi"
        candidates.append((base / "config.toml", "toml", ("default_model", "model")))
    else:
        return {"model": None, "source": None}

    for cfg_path, fmt, keys in candidates:
        if not cfg_path.is_file():
            continue
        try:
            if fmt == "toml":
                data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            else:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            for k in keys:
                model = _clean_model_token(data.get(k))
                if model:
                    return {"model": model, "source": str(cfg_path)}
        except (OSError, ValueError, TypeError, tomllib.TOMLDecodeError):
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

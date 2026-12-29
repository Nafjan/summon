"""Read-only environment & fleet health diagnostics (no runner import)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from summon_core.capacity import check_cli_version_drift, failure_hotspots, probe_machine
from summon_core.store import Store, now_ms
from summon_setup.accounts import check_accounts

_STALE_LOG_MS = 30 * 86400 * 1000
_BIG_LOG_BYTES = 50 * 1024 * 1024


def run_doctor(state_root: Path) -> dict[str, Any]:
    """Audit store integrity, worktrees, logs, leases, CLI drift, auth, and failure hotspots (dry-run)."""
    root = state_root.resolve()
    findings: list[dict[str, Any]] = []
    machine = probe_machine(root)
    db_path = root / "summon.db"
    db_info: dict[str, Any] = {"exists": db_path.exists(), "size_bytes": 0, "quick_check": "missing"}
    hotspots: list[dict[str, Any]] = []
    dead_leases = 0
    done_worktrees = 0

    if db_path.exists():
        db_info["size_bytes"] = db_path.stat().st_size
        with Store(db_path, read_only=True) as st:
            try:
                qc = st.query_one("PRAGMA quick_check")
                db_info["quick_check"] = str(qc[0]) if qc else "unknown"
            except Exception as exc:
                db_info["quick_check"] = f"error: {str(exc)[:80]}"
            if db_info["quick_check"] != "ok":
                findings.append({"sev": "high", "kind": "sqlite_integrity", "detail": db_info["quick_check"]})
            ts = now_ms()
            dl = st.query_one("SELECT COUNT(*) AS c FROM lease WHERE indeterminate = 1 OR expires <= ?", (ts,))
            dead_leases = int((dl["c"] if dl else 0) or 0)
            if dead_leases:
                findings.append({"sev": "warn", "kind": "stale_or_indeterminate_leases", "detail": f"{dead_leases} lease(s)"})
            dw = st.query_one("SELECT COUNT(*) AS c FROM task WHERE state IN ('done','cancelled') AND worktree IS NOT NULL")
            done_worktrees = int((dw["c"] if dw else 0) or 0)
            if done_worktrees:
                findings.append({"sev": "info", "kind": "prunable_worktrees", "detail": f"{done_worktrees} done/cancelled task(s) with worktree"})
            try:
                hotspots = failure_hotspots(st, window_min=60, limit=5)
            except Exception:
                hotspots = []
            if hotspots:
                findings.append({"sev": "warn", "kind": "failure_hotspots", "detail": f"{len(hotspots)} hotspot(s) in last 60m"})

    logs_dir = root / "logs"
    old_logs = 0
    big_logs = 0
    if logs_dir.exists():
        cutoff_s = time.time() - (_STALE_LOG_MS / 1000.0)
        for fp in logs_dir.glob("attempt-*.log"):
            try:
                st_f = os.lstat(fp)
                if st_f.st_mtime < cutoff_s:
                    old_logs += 1
                if st_f.st_size >= _BIG_LOG_BYTES:
                    big_logs += 1
            except OSError:
                continue
        if old_logs or big_logs:
            findings.append({"sev": "info", "kind": "logs", "detail": f"{old_logs} old (>30d), {big_logs} large (>=50MB)"})

    accts = check_accounts(probe_quota=False)
    drifts = []
    for cli in sorted({str(a.get("cli")) for a in accts if a.get("cli")}):
        d = check_cli_version_drift(cli)
        if d:
            drifts.append(d)
            findings.append({"sev": "warn", "kind": "cli_version_drift", "detail": f"{cli}: live={d['live_version']} tested={d['tested_version']}"})
    for a in accts:
        if a.get("auth_status") in ("expired", "invalid"):
            findings.append({"sev": "high", "kind": "auth_expired", "detail": f"{a['alias']} ({a['cli']}) -> summon accounts reauth {a['alias']}"})

    return {
        "schema": "summon.doctor/v1",
        "ok": all(f["sev"] != "high" for f in findings),
        "dry_run": True,
        "machine": machine,
        "db": db_info,
        "dead_leases": dead_leases,
        "prunable_worktrees": done_worktrees,
        "drifts": drifts,
        "hotspots": hotspots,
        "findings": findings,
        "summary": f"doctor: {len(findings)} finding(s), db={db_info['quick_check']}, drifts={len(drifts)}, hotspots={len(hotspots)}",
    }

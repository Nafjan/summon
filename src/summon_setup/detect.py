"""Zero-cost environment discovery, CLI detection, and account status summary."""

from __future__ import annotations

import json
import platform
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from summon_adapters import list_adapters
from summon_core.capacity import probe_cli_default_model, probe_machine
from summon_core.proc import run_flags
from summon_core.store import WAL_RESET_SAFE_VERSION, atomic_write_text, parse_sqlite_version
from summon_setup.accounts import check_accounts
from summon_setup.installer import INSTALL_RECIPES, build_install_plan

PKG_MANAGERS = ("winget", "brew", "npm", "uv", "pipx")


def _probe_version(binary: str) -> dict[str, Any]:
    path = shutil.which(binary)
    if not path:
        return {"found": False, "version": None}
    try:
        p = subprocess.run(
            [path, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=6, **run_flags(),
        )
        ver = (p.stdout or p.stderr).strip().splitlines()[0][:80] if (p.stdout or p.stderr).strip() else None
        return {"found": True, "version": ver}
    except Exception:
        return {"found": True, "version": "unknown"}


def discover_environment(*, probe_quota: bool = False) -> dict[str, Any]:
    machine = probe_machine()
    sq_ver = sqlite3.sqlite_version
    sq_safe = parse_sqlite_version(sq_ver) >= WAL_RESET_SAFE_VERSION
    pkg_mgrs = [m for m in PKG_MANAGERS if shutil.which(m)]

    cli_ids = list(INSTALL_RECIPES.keys())
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {cid: pool.submit(_probe_version, cid) for cid in cli_ids}
        clis = []
        for cid in cli_ids:
            res = futs[cid].result()
            plan = build_install_plan(cid)
            dm = probe_cli_default_model(cid) if res["found"] else {"model": None, "source": None}
            clis.append({
                "id": cid,
                "found": res["found"],
                "version": res["version"],
                "default_model": dm["model"],
                "default_model_source": dm["source"],
                "install_hint": plan.get("command_display") or plan.get("manual_url"),
                "auth_hint": plan.get("auth_after"),
            })

    accounts = check_accounts(probe_quota=probe_quota)
    return {
        "schema": "summon.setup/v1",
        "zero_cost": True,
        "machine": machine,
        "sqlite": {"version": sq_ver, "wal_reset_safe": sq_safe},
        "package_managers": pkg_mgrs,
        "registered_adapters": list_adapters(),
        "clis": clis,
        "accounts": accounts,
        "advisor_note": (
            "Run `summon setup --advise` for bottleneck-first recommendations. "
            "Fix integration bottlenecks before buying more capacity."
        ),
    }


def write_capacity_snapshot(report: dict[str, Any], out_path: Path | None = None) -> Path:
    dest = out_path or (Path.home() / ".agents" / "capacity.json")
    atomic_write_text(dest, json.dumps(report, indent=2) + "\n")
    return dest

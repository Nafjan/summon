"""Zero-cost environment discovery, CLI detection, and consent-gated install preview."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from summon_adapters import list_adapters
from summon_core.capacity import probe_machine
from summon_core.proc import run_flags
from summon_core.store import WAL_RESET_SAFE_VERSION, atomic_write_text, parse_sqlite_version
from summon_setup.accounts import check_accounts

# Data-only official install hints (zero curl|sh, zero silent elevation).
CLI_SPECS: tuple[dict[str, Any], ...] = (
    {"id": "claude", "bin": "claude", "builtin": True,
     "install": {"default": "npm install -g @anthropic-ai/claude-code"}, "auth": "claude auth login"},
    {"id": "codex", "bin": "codex", "builtin": True,
     "install": {"default": "npm install -g @openai/codex"}, "auth": "codex login"},
    {"id": "agy", "bin": "agy", "builtin": True,
     "install": {"default": "Install via Antigravity installer (https://antigravity.google)"}, "auth": "agy login"},
    {"id": "opencode", "bin": "opencode", "builtin": True,
     "install": {"default": "npm install -g opencode-ai"}, "auth": "opencode auth login"},
    {"id": "kimi", "bin": "kimi", "builtin": False,
     "install": {"default": "See https://moonshotai.github.io/kimi-code/"}, "auth": "kimi login"},
    {"id": "cursor-agent", "bin": "cursor-agent", "builtin": False,
     "install": {"default": "See https://cursor.com/cli"}, "auth": "cursor-agent login"},
    {"id": "gemini", "bin": "gemini", "builtin": False,
     "install": {"default": "npm install -g @google/gemini-cli"}, "auth": "gemini"},
    {"id": "arkcli", "bin": "arkcli", "builtin": False,
     "install": {"default": "npm install -g @byteplus/ark-cli"}, "auth": "arkcli auth login"},
)

PKG_MANAGERS = ("winget", "brew", "npm", "uv", "pipx")


def _probe_version(binary: str) -> dict[str, Any]:
    path = shutil.which(binary)
    if not path:
        return {"found": False, "version": None}
    try:
        p = subprocess.run(
            [path, "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=6, **run_flags(),
        )
        ver = (p.stdout or p.stderr).strip().splitlines()[0][:80] if (p.stdout or p.stderr).strip() else None
        return {"found": True, "version": ver}
    except Exception:
        return {"found": True, "version": "unknown"}


def discover_environment(*, probe_quota: bool = False) -> dict[str, Any]:
    """Zero-cost discovery: machine, SQLite safety, pkg managers, CLIs, and accounts."""
    machine = probe_machine()
    sq_ver = sqlite3.sqlite_version
    sq_safe = parse_sqlite_version(sq_ver) >= WAL_RESET_SAFE_VERSION
    pkg_mgrs = [m for m in PKG_MANAGERS if shutil.which(m)]

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {spec["id"]: pool.submit(_probe_version, spec["bin"]) for spec in CLI_SPECS}
        clis = []
        for spec in CLI_SPECS:
            res = futs[spec["id"]].result()
            clis.append({
                "id": spec["id"],
                "builtin": spec["builtin"],
                "found": res["found"],
                "version": res["version"],
                "install_hint": spec["install"].get(platform.system()) or spec["install"]["default"],
                "auth_hint": spec["auth"],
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
            "Subscription recommendations require measured local receipts (quota-% per merged task). "
            "Fix integration bottlenecks before buying more capacity."
        ),
    }


def install_preview(cli_id: str) -> dict[str, Any]:
    """Dry-run consent preview for installing a missing CLI (never runs curl|sh)."""
    spec = next((s for s in CLI_SPECS if s["id"] == cli_id), None)
    if not spec:
        return {"ok": False, "summary": f"unknown CLI: {cli_id}"}
    cmd = spec["install"].get(platform.system()) or spec["install"]["default"]
    return {
        "ok": True,
        "dry_run": True,
        "cli": cli_id,
        "command": cmd,
        "auth_after": spec["auth"],
        "privileges": "no elevation requested",
        "note": "Review and run manually, or approve in Phase 2 consent-gated installer.",
    }


def write_capacity_snapshot(report: dict[str, Any], out_path: Path | None = None) -> Path:
    dest = out_path or (Path.home() / ".agents" / "capacity.json")
    atomic_write_text(dest, json.dumps(report, indent=2) + "\n")
    return dest

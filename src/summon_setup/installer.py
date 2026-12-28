"""Consent-gated cross-OS CLI installer (argv arrays only, zero curl|sh, dry-run default)."""

from __future__ import annotations

import platform
import shutil
import subprocess
from typing import Any

from summon_adapters import get_adapter
from summon_core.proc import run_flags

# Structured argv install recipes (never shell strings, never curl|sh, never silent elevation).
INSTALL_RECIPES: dict[str, dict[str, Any]] = {
    "claude": {
        "publisher": "Anthropic",
        "pkg": "@anthropic-ai/claude-code",
        "argv": {"default": ["npm", "install", "-g", "@anthropic-ai/claude-code"]},
        "auth": "claude auth login",
    },
    "codex": {
        "publisher": "OpenAI",
        "pkg": "@openai/codex",
        "argv": {"default": ["npm", "install", "-g", "@openai/codex"]},
        "auth": "codex login",
    },
    "opencode": {
        "publisher": "OpenCode",
        "pkg": "opencode-ai",
        "argv": {"default": ["npm", "install", "-g", "opencode-ai"]},
        "auth": "opencode auth login",
    },
    "gemini": {
        "publisher": "Google",
        "pkg": "@google/gemini-cli",
        "argv": {"default": ["npm", "install", "-g", "@google/gemini-cli"]},
        "auth": "gemini",
    },
    "arkcli": {
        "publisher": "BytePlus",
        "pkg": "@byteplus/ark-cli",
        "argv": {"default": ["npm", "install", "-g", "@byteplus/ark-cli"]},
        "auth": "arkcli auth login",
    },
    "agy": {
        "publisher": "Google Antigravity",
        "pkg": "manual",
        "argv": {},
        "manual_url": "https://antigravity.google",
        "auth": "agy login",
    },
    "kimi": {
        "publisher": "Moonshot AI",
        "pkg": "manual",
        "argv": {},
        "manual_url": "https://moonshotai.github.io/kimi-code/",
        "auth": "kimi login",
    },
    "cursor-agent": {
        "publisher": "Cursor",
        "pkg": "manual",
        "argv": {},
        "manual_url": "https://cursor.com/cli",
        "auth": "cursor-agent login",
    },
}


def build_install_plan(cli_id: str) -> dict[str, Any]:
    spec = INSTALL_RECIPES.get(cli_id.strip().lower())
    if not spec:
        return {"ok": False, "summary": f"unknown CLI: {cli_id!r}"}
    os_name = platform.system()
    argv = spec["argv"].get(os_name) or spec["argv"].get("default")
    if not argv:
        return {
            "ok": True,
            "cli": cli_id,
            "manual_only": True,
            "publisher": spec["publisher"],
            "manual_url": spec.get("manual_url"),
            "auth_after": spec["auth"],
            "summary": f"manual install required from {spec.get('manual_url')}",
        }
    return {
        "ok": True,
        "cli": cli_id,
        "manual_only": False,
        "publisher": spec["publisher"],
        "package": spec["pkg"],
        "argv": list(argv),
        "command_display": " ".join(argv),
        "privileges": "no elevation requested",
        "trust_note": "Package manager executes vendor registry package (may run lifecycle scripts).",
        "auth_after": spec["auth"],
    }


def install_cli(cli_id: str, *, apply: bool = False, yes: bool = False) -> dict[str, Any]:
    """Preview (default) or execute a consent-gated CLI install via structured argv."""
    plan = build_install_plan(cli_id)
    if not plan.get("ok") or plan.get("manual_only") or not apply:
        return {**plan, "dry_run": not apply}
    if not yes:
        return {
            **plan,
            "ok": False,
            "dry_run": True,
            "summary": "refusing unattended install without --yes (consent required)",
        }

    argv = list(plan["argv"])
    exe = shutil.which(argv[0])
    if not exe:
        return {**plan, "ok": False, "summary": f"package manager {argv[0]!r} not found on PATH"}
    argv[0] = exe

    proc = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, shell=False, **run_flags(),
    )
    if proc.returncode != 0:
        return {
            **plan, "ok": False, "exit_code": int(proc.returncode),
            "summary": (proc.stderr or proc.stdout).strip()[:240] or "install failed",
        }

    # Post-install verification + non-inference auth check
    found = shutil.which(cli_id)
    auth_state = "unknown"
    try:
        ad = get_adapter(cli_id)
        auth_state = ad.probe_auth().status
    except Exception:
        pass
    return {
        **plan,
        "ok": bool(found),
        "installed_path": found,
        "auth_status": auth_state,
        "summary": f"installed {cli_id} (auth={auth_state}; next: {plan['auth_after']})",
    }

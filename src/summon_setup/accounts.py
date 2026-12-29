"""Private multi-account registry with strict overlap, symlink, and in-tree checks."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_core.capacity import inspect_account_model_state
from summon_core.store import atomic_write_text

ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_ACCOUNTS_FILE = Path.home() / ".agents" / "summon-accounts.json"


def accounts_file(override: Path | str | None = None) -> Path:
    raw = override or os.environ.get("SUMMON_ACCOUNTS_FILE") or DEFAULT_ACCOUNTS_FILE
    return Path(raw).expanduser().resolve()


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & 0x0400)  # FILE_ATTRIBUTE_REPARSE_POINT (Windows junction)
    except OSError:
        return False


def _inside_dir(candidate: Path, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        c = os.path.normcase(str(candidate.resolve()))
        r = os.path.normcase(str(root.resolve()))
        home = os.path.normcase(str(Path.home().resolve()))
        if r == home:
            return False
        return os.path.commonpath((c, r)) == r
    except ValueError:
        return False


def validate_account_home(raw_home: str, *, dispatch_cwd: Path | None = None) -> Path:
    """Fail closed on relative paths, control chars, symlinks/junctions, and in-tree dirs."""
    if not raw_home or "\x00" in raw_home or "\r" in raw_home or "\n" in raw_home:
        raise ValueError("account home contains invalid or empty characters")
    p = Path(os.path.expandvars(os.path.expanduser(raw_home.strip())))
    if not p.is_absolute():
        raise ValueError(f"account home must be absolute: {raw_home!r}")
    if _is_reparse_or_symlink(p):
        raise ValueError(f"account home must not be a symlink or junction: {raw_home!r}")
    resolved = p.resolve()
    if _inside_dir(resolved, dispatch_cwd):
        raise ValueError(f"account home must live outside the project tree: {resolved}")
    return resolved


def load_accounts(path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    fp = accounts_file(path)
    if not fp.exists():
        return {}
    data = json.loads(fp.read_text(encoding="utf-8"))
    accts = data.get("accounts") if isinstance(data, dict) else {}
    return dict(accts) if isinstance(accts, dict) else {}


def save_accounts(accounts: dict[str, dict[str, Any]], path: Path | str | None = None) -> Path:
    fp = accounts_file(path)
    atomic_write_text(fp, json.dumps({"schema": "summon.accounts/v1", "accounts": accounts}, indent=2) + "\n")
    return fp


def add_account(
    alias: str,
    cli: str,
    home: str | None = None,
    *,
    slots: int = 2,
    reserve_percent: float = 20.0,
    dispatch_cwd: Path | None = None,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """Register one isolated account alias; rejects overlapping homes across aliases."""
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError(f"invalid account alias: {alias!r}")
    adapter = get_adapter(cli)
    accounts = load_accounts(path)
    resolved_home: str | None = None
    if home:
        hpath = validate_account_home(home, dispatch_cwd=dispatch_cwd)
        norm_new = os.path.normcase(str(hpath))
        for existing_alias, info in accounts.items():
            if existing_alias == alias:
                continue
            other = info.get("home")
            if other and os.path.normcase(str(Path(other).resolve())) == norm_new:
                raise ValueError(
                    f"account home overlaps existing alias {existing_alias!r}; "
                    "shared credential dirs risk OAuth refresh-token invalidation"
                )
        resolved_home = str(hpath)
    entry = {
        "alias": alias,
        "cli": adapter.name,
        "home": resolved_home,
        "slots": max(1, int(slots)),
        "isolation_level": adapter.isolation_level,
        "policy": {"reserve_percent": float(reserve_percent), "paid_overflow": False},
    }
    accounts[alias] = entry
    save_accounts(accounts, path)
    return entry


def check_accounts(
    *,
    probe_quota: bool = False,
    path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Run non-inference auth/quota checks (never reads raw credentials or prints secrets)."""
    accounts = load_accounts(path)
    rows: list[dict[str, Any]] = []
    for alias, info in sorted(accounts.items()):
        home = info.get("home")
        exists = Path(home).exists() if home else None
        try:
            adapter = get_adapter(str(info["cli"]))
            auth = adapter.probe_auth(home)
            quotas = [w.to_dict() for w in adapter.probe_quota(home)] if probe_quota else []
            mstate = inspect_account_model_state({"cli": adapter.name, "home": home, "policy": info.get("policy") or {}})
            rows.append({
                "alias": alias,
                "cli": adapter.name,
                "isolation_level": adapter.isolation_level,
                "home_present": exists,
                "auth_status": auth.status,
                "auth_detail": auth.detail,
                "auth_expiry": "unknown",
                "cli_default_model": mstate["cli_default_model"],
                "model_warnings": mstate["model_warnings"],
                "quota": quotas,
            })
        except Exception as exc:
            rows.append({
                "alias": alias,
                "cli": info.get("cli"),
                "auth_status": "unknown",
                "auth_detail": str(exc)[:120],
                "auth_expiry": "unknown",
                "quota": [],
            })
    return rows


_LOGIN_CMDS = {
    "claude": "claude auth login",
    "codex": "codex login",
    "agy": "agy auth login",
    "opencode": "opencode auth login",
    "kimi": "kimi login",
}


def format_reauth_command(alias: str, *, path: Path | str | None = None) -> dict[str, Any]:
    """Dry-run print-only isolated re-authentication command (never exposes tokens or modifies files)."""
    accounts = load_accounts(path)
    if alias not in accounts:
        return {"ok": False, "alias": alias, "summary": f"unknown account alias: {alias!r}"}
    info = accounts[alias]
    cli = str(info.get("cli") or "")
    adapter = get_adapter(cli)
    home = info.get("home")
    login_cmd = _LOGIN_CMDS.get(cli, f"{cli} login")
    env_var = adapter.home_env_var
    if os.name == "nt":
        env_prefix = f"$env:{env_var}=\"{home}\"; " if (home and env_var) else ""
    else:
        env_prefix = f"{env_var}='{home}' " if (home and env_var) else ""
    full_cmd = f"{env_prefix}{login_cmd}"
    return {
        "ok": True,
        "dry_run": True,
        "alias": alias,
        "cli": cli,
        "home_env_var": env_var,
        "command": full_cmd,
        "note": "Quiesce active workers on this alias before logging in to avoid refresh-token races.",
        "summary": f"reauth {alias}: {full_cmd}",
    }

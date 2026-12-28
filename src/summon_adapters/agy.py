"""Antigravity CLI (agy) adapter — NDJSON stdin, live usage JSON, served-vendor guard."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from summon_adapters.base import (
    AuthStatus,
    ParsedTurn,
    QuotaWindow,
    TurnCommand,
    TurnRequest,
    canonical_vendor,
    parse_iso_ms,
    truncate_summary,
    validate_selector,
)
from summon_core.proc import run_flags


def parse_agy_usage(stdout: str) -> list[QuotaWindow]:
    """Parse real `agy usage --json` groups/buckets (remaining_fraction + reset_time)."""
    ts = int(time.time() * 1000)
    txt = stdout.strip()
    if not (txt.startswith("{") or txt.startswith("[")):
        return []
    try:
        obj = json.loads(txt)
    except ValueError:
        return []
    windows: list[QuotaWindow] = []
    # Live schema: command.data.groups[].buckets[]
    groups = (((obj.get("command") or {}).get("data") or {}).get("groups")) if isinstance(obj, dict) else None
    if isinstance(groups, list):
        for g in groups:
            gname = str(g.get("name") or "group").lower().split()[0]
            for b in g.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                frac = b.get("remaining_fraction")
                rem = round(float(frac) * 100.0, 2) if isinstance(frac, (int, float)) else None
                if rem is None:
                    continue
                win = str(b.get("window") or "unknown")
                windows.append(QuotaWindow(
                    kind=f"{gname}:{win}", remaining_pct=rem,
                    reset_at_ms=parse_iso_ms(b.get("reset_time")),
                    source="agy_usage_json", observed_at_ms=ts,
                ))
        return windows
    # Fallback flat list schema (used in simple mocks)
    items = obj if isinstance(obj, list) else (obj.get("windows") or obj.get("quotas") or [])
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            rem = it.get("remaining_pct")
            if rem is None and it.get("remaining_fraction") is not None:
                rem = float(it["remaining_fraction"]) * 100.0
            if rem is not None:
                windows.append(QuotaWindow(
                    kind=str(it.get("kind") or it.get("window") or "unknown"),
                    remaining_pct=round(float(rem), 2),
                    reset_at_ms=parse_iso_ms(it.get("reset_time")),
                    source="agy_usage_json", observed_at_ms=ts,
                ))
    return windows


class AgyAdapter:
    name = "agy"
    supports_read_only = False
    isolation_level = "experimental"
    home_env_var = "USERPROFILE" if os.name == "nt" else "HOME"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        if req.permission == "read-only":
            raise ValueError("agy has no enforced read-only sandbox; use --write in isolated worktree")
        exe = shutil.which("agy") or "agy"
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        argv = [
            exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--no-server", "--mode", "auto" if req.permission == "write" else "accept-edits",
        ]
        if req.permission == "full":
            argv.append("--dangerously-skip-permissions")
        if model:
            argv.extend(["--model", model])
        if effort:
            argv.extend(["--effort", effort])
        env: dict[str, str | None] = {}
        if req.account_home:
            env["HOME"] = req.account_home
            if os.name == "nt":
                env["USERPROFILE"] = req.account_home
        ndjson = json.dumps({"role": "user", "content": req.prompt}) + "\n"
        return TurnCommand(argv=argv, env=env, stdin_text=ndjson)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        delta_parts: list[str] = []
        final_result: str | None = None
        served_model: str | None = None
        proof = "absent"
        usage: dict[str, Any] = {}
        is_err = exit_code != 0

        for line in stdout.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            # Prefer explicit served_model; take first authoritative model only
            if ev.get("served_model"):
                served_model = str(ev["served_model"]).strip()
                proof = "reported"
            elif served_model is None:
                for key in ("canonicalModel", "model"):
                    val = ev.get(key)
                    if isinstance(val, str) and val.strip():
                        served_model = val.strip()
                        proof = "reported"
                        break
            if isinstance(ev.get("result"), str):
                final_result = ev["result"]
            elif isinstance(ev.get("response"), str):
                final_result = ev["response"]
            elif isinstance(ev.get("text"), str):
                delta_parts.append(ev["text"])
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if ev.get("is_error") or ev.get("type") == "error" or str(ev.get("status") or "").upper() == "ERROR":
                is_err = True

        full_text = final_result if final_result is not None else ("".join(delta_parts).strip() or stdout.strip() or stderr.strip())
        err_kind = None
        if is_err:
            low = f"{full_text}\n{stderr}".lower()
            if "login" in low or "auth" in low or "401" in low:
                err_kind = "auth_expired"
            elif "429" in low or "quota" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"

        return ParsedTurn(
            ok=not is_err, text=full_text, summary=truncate_summary(full_text),
            served_model=served_model, served_vendor=canonical_vendor(served_model),
            proof=proof, error_kind=err_kind, usage=usage,
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("agy")
        if not exe:
            return AuthStatus("unknown", "agy binary not found")
        env = dict(os.environ)
        if account_home:
            env["HOME"] = account_home
            if os.name == "nt":
                env["USERPROFILE"] = account_home
        try:
            p = subprocess.run(
                [exe, "usage", "--json"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags(),
            )
            if p.returncode == 0 and '"status":"SUCCESS"' in p.stdout.replace(" ", ""):
                return AuthStatus("authenticated", "agy usage ok")
            return AuthStatus("unknown", "agy auth unverified")
        except Exception:
            return AuthStatus("unknown", "agy probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        exe = shutil.which("agy")
        if not exe:
            return []
        env = dict(os.environ)
        if account_home:
            env["HOME"] = account_home
            if os.name == "nt":
                env["USERPROFILE"] = account_home
        try:
            p = subprocess.run(
                [exe, "usage", "--json"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags(),
            )
            return parse_agy_usage(p.stdout) if p.returncode == 0 else []
        except Exception:
            return []

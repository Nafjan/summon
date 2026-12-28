"""Antigravity CLI (agy) adapter — honest sandbox flags & served-vendor enforcement."""

from __future__ import annotations

import json
import os
import re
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
    truncate_summary,
)
from summon_core.proc import run_flags

_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def parse_agy_usage(stdout: str) -> list[QuotaWindow]:
    """Parse `agy usage --json` or fallback text percentages without inventing values."""
    ts = int(time.time() * 1000)
    txt = stdout.strip()
    if txt.startswith("{") or txt.startswith("["):
        try:
            obj = json.loads(txt)
            windows: list[QuotaWindow] = []
            items = obj if isinstance(obj, list) else (obj.get("windows") or obj.get("quotas") or [])
            if isinstance(items, list):
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    rem = it.get("remaining_pct")
                    if rem is None and it.get("used_pct") is not None:
                        rem = max(0.0, 100.0 - float(it["used_pct"]))
                    if rem is not None:
                        windows.append(QuotaWindow(
                            kind=str(it.get("kind") or it.get("window") or "unknown"),
                            remaining_pct=round(float(rem), 2),
                            source="agy_usage_json",
                            observed_at_ms=ts,
                        ))
                if windows:
                    return windows
        except ValueError:
            pass
    matches = _PCT_RE.findall(txt)
    if matches:
        return [QuotaWindow(kind="unknown", remaining_pct=round(float(matches[0]), 2),
                            source="agy_usage_text", observed_at_ms=ts)]
    return []


class AgyAdapter:
    name = "agy"
    # AGY has no enforced read-only sandbox; Summon refuses to fake read-only!
    supports_read_only = False
    isolation_level = "experimental"
    home_env_var = "USERPROFILE" if os.name == "nt" else "HOME"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        if req.permission == "read-only":
            raise ValueError("agy has no enforced read-only sandbox; use --write in isolated worktree")
        exe = shutil.which("agy") or "agy"
        argv = [exe, "-p", "--output-format", "stream-json", "--no-server",
                "--dangerously-skip-permissions"]
        if req.model:
            argv.extend(["--model", req.model])
        if req.effort:
            argv.extend(["--effort", req.effort])
        env: dict[str, str] = {}
        if req.account_home:
            # Explicit account home binding (fixes 3.9.0 default-home seeding bug)
            env["HOME"] = req.account_home
            if os.name == "nt":
                env["USERPROFILE"] = req.account_home
        return TurnCommand(argv=argv, env=env, stdin_text=req.prompt)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        text_parts: list[str] = []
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
            for key in ("served_model", "model", "canonicalModel"):
                val = ev.get(key)
                if isinstance(val, str) and val.strip():
                    served_model = val.strip()
                    proof = "reported"
            if isinstance(ev.get("text"), str):
                text_parts.append(ev["text"])
            elif isinstance(ev.get("result"), str):
                text_parts.append(ev["result"])
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if ev.get("is_error") or ev.get("type") == "error":
                is_err = True

        full_text = "".join(text_parts).strip() or stdout.strip() or stderr.strip()
        err_kind = None
        if is_err:
            low = f"{full_text}\n{stderr}".lower()
            if "login" in low or "auth" in low or "401" in low:
                err_kind = "auth_expired"
            elif "429" in low or "quota" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"

        # Crucial: if AGY actually served a Claude model, canonical_vendor returns "anthropic"
        # so cross-vendor independence checks against a Claude maker automatically FAIL.
        return ParsedTurn(
            ok=not is_err,
            text=full_text,
            summary=truncate_summary(full_text),
            served_model=served_model,
            served_vendor=canonical_vendor(served_model),
            proof=proof,
            error_kind=err_kind,
            usage=usage,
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
                [exe, "--version"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=10, env=env, **run_flags(),
            )
            if p.returncode == 0:
                return AuthStatus("unknown", f"agy {p.stdout.strip()} present (login unverified)")
            return AuthStatus("unknown", "agy version probe failed")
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
                [exe, "usage"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, env=env, **run_flags(),
            )
            return parse_agy_usage(p.stdout) if p.returncode == 0 else []
        except Exception:
            return []

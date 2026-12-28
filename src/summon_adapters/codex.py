"""OpenAI Codex adapter (stdin transport, unpinned dual-window app-server quota probe)."""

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
    truncate_summary,
)
from summon_core.proc import run_flags


def _parse_rate_limits(payload: dict[str, Any], *, source: str = "codex_app_server") -> list[QuotaWindow]:
    """Normalize BOTH primary (5h) and secondary (weekly) buckets without version pinning."""
    ts = int(time.time() * 1000)
    root = payload.get("rateLimits") if isinstance(payload.get("rateLimits"), dict) else payload
    windows: list[QuotaWindow] = []
    for key, default_kind in (("primary", "5h"), ("secondary", "weekly")):
        bucket = root.get(key)
        if not isinstance(bucket, dict):
            continue
        used = bucket.get("usedPercent")
        remaining = round(max(0.0, 100.0 - float(used)), 2) if used is not None else None
        reset_raw = bucket.get("resetsAt") or bucket.get("resetAt")
        reset_ms = None
        if isinstance(reset_raw, (int, float)):
            reset_ms = int(reset_raw * 1000) if reset_raw < 10_000_000_000 else int(reset_raw)
        mins = bucket.get("windowDurationMins")
        kind = default_kind
        if isinstance(mins, (int, float)):
            kind = "weekly" if mins >= 24 * 60 else ("5h" if mins <= 6 * 60 else f"{int(mins)}m")
        windows.append(QuotaWindow(kind=kind, remaining_pct=remaining, reset_at_ms=reset_ms,
                                   source=source, observed_at_ms=ts))
    return windows


class CodexAdapter:
    name = "codex"
    supports_read_only = True
    isolation_level = "verified"
    home_env_var = "CODEX_HOME"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("codex") or "codex"
        sandbox = "read-only" if req.permission == "read-only" else "workspace-write"
        argv = [exe]
        if req.account_home:
            argv.extend([
                "-c", 'cli_auth_credentials_store="file"',
                "-c", 'forced_login_method="chatgpt"',
                "-c", 'model_provider="openai"',
            ])
        if req.model:
            argv.extend(["-m", req.model])
        if req.effort:
            argv.extend(["-c", f'model_reasoning_effort="{req.effort}"'])
        argv.extend(["exec", "--json", "--ephemeral", "--skip-git-repo-check", "-C", req.cwd])
        if req.permission == "full":
            argv.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            argv.extend(["-s", sandbox])
        argv.append("-")  # prompt always travels over stdin, never argv

        env: dict[str, str] = {}
        if req.account_home:
            env[self.home_env_var] = req.account_home
        if not req.policy.get("allow_openai_api_key"):
            env["OPENAI_API_KEY"] = ""
            env["CODEX_API_KEY"] = ""
        return TurnCommand(argv=argv, env=env, stdin_text=req.prompt)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        last_text = ""
        usage: dict[str, Any] = {}
        served_model: str | None = None
        proof = "absent"
        err_msg = ""

        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            etype = ev.get("type")
            if etype == "turn.completed" and isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if etype == "item.completed":
                item = ev.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    last_text = str(item.get("text") or last_text)
            if isinstance(ev.get("model"), str) and ev["model"]:
                served_model = ev["model"]
                proof = "reported"
            if etype == "error":
                err_msg = str(ev.get("message") or err_msg)

        text = last_text or (stdout.strip() if not stdout.strip().startswith("{") else "") or stderr.strip()
        ok = exit_code == 0 and not err_msg
        err_kind = None
        if not ok:
            low = f"{err_msg}\n{stderr}".lower()
            if "auth" in low or "login" in low or "401" in low:
                err_kind = "auth_expired"
            elif "429" in low or "rate limit" in low or "quota" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"
        return ParsedTurn(
            ok=ok,
            text=text,
            summary=truncate_summary(text or err_msg or stderr),
            served_model=served_model,
            served_vendor=canonical_vendor(served_model),
            proof=proof,
            error_kind=err_kind,
            usage=usage,
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("codex")
        if not exe:
            return AuthStatus("unknown", "codex binary not found")
        env = dict(os.environ)
        if account_home:
            env[self.home_env_var] = account_home
        try:
            p = subprocess.run(
                [exe, "login", "status"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, env=env, **run_flags(),
            )
            low = f"{p.stdout}\n{p.stderr}".lower()
            if p.returncode == 0 and "logged in" in low:
                return AuthStatus("authenticated", "codex login status ok")
            return AuthStatus("unauthenticated", "codex login required")
        except Exception:
            return AuthStatus("unknown", "codex status probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        """Zero-token quota read via `codex app-server` (account/rateLimits/read)."""
        exe = shutil.which("codex")
        if not exe:
            return []
        env = dict(os.environ)
        if account_home:
            env[self.home_env_var] = account_home
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "summon", "version": "4.0"}}},
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "account/read", "params": {"refreshToken": False}},
            {"jsonrpc": "2.0", "id": 3, "method": "account/rateLimits/read", "params": {}},
        ]
        stdin_data = "\n".join(json.dumps(r) for r in reqs) + "\n"
        try:
            p = subprocess.run(
                [exe, "app-server"],
                input=stdin_data, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=12, env=env, **run_flags(),
            )
            for line in p.stdout.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == 3 and isinstance(msg.get("result"), dict):
                    return _parse_rate_limits(msg["result"])
        except Exception:
            return []
        return []

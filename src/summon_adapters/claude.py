"""Claude Code adapter (stdin transport, modelUsage provenance, non-inference auth)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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

_AUTH_ERR_SIGNS = (
    "failed to authenticate",
    "login reached its time limit",
    "not logged in",
    "run `claude auth login`",
    "invalid api key",
)


def _classify_error(text: str) -> str | None:
    low = text.lower()
    if any(s in low for s in _AUTH_ERR_SIGNS):
        return "auth_expired"
    if "rate limit" in low or "429" in low:
        return "rate_limited"
    if "safety" in low or "content policy" in low:
        return "safety_stop"
    return None


class ClaudeAdapter:
    name = "claude"
    supports_read_only = True
    isolation_level = "verified"
    home_env_var = "CLAUDE_CONFIG_DIR"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("claude") or "claude"
        argv = [
            exe, "-p",
            "--output-format", "json",
            "--no-session-persistence",
            "--permission-prompts", "none",
        ]
        if req.permission == "read-only":
            argv.extend(["--tools", "Read,Glob,Grep", "--permission-mode", "plan"])
        elif req.permission == "write":
            argv.extend(["--permission-mode", "acceptEdits"])
        elif req.permission == "full":
            argv.append("--dangerously-skip-permissions")
        else:
            raise ValueError(f"unsupported claude permission tier: {req.permission!r}")

        if req.model:
            argv.extend(["--model", req.model])
        if req.effort:
            argv.extend(["--effort", req.effort])

        env: dict[str, str] = {}
        if req.account_home:
            env[self.home_env_var] = req.account_home
            # Keep user settings scoped cleanly when switching account homes
            argv.extend(["--setting-sources", "user"])
        return TurnCommand(argv=argv, env=env, stdin_text=req.prompt)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        data: dict[str, Any] | None = None
        for candidate in (stdout.strip(), *reversed(stdout.strip().splitlines())):
            if not candidate.startswith("{"):
                continue
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    data = obj
                    break
            except ValueError:
                continue

        if data is not None:
            text = str(data.get("result") or "")
            is_err = bool(data.get("is_error")) or exit_code != 0
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            model_usage = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
            served_model: str | None = None
            proof = "absent"
            if len(model_usage) == 1:
                only_key, info = next(iter(model_usage.items()))
                served_model = str(info.get("canonicalModel") or only_key) if isinstance(info, dict) else str(only_key)
                proof = "reported"
            elif model_usage:
                # Pick highest output-token model, marked honestly as inferred when mixed
                best = max(
                    model_usage.items(),
                    key=lambda kv: int((kv[1] or {}).get("outputTokens", 0)) if isinstance(kv[1], dict) else 0,
                )
                served_model = str(best[1].get("canonicalModel") or best[0]) if isinstance(best[1], dict) else str(best[0])
                proof = "inferred"
            err_kind = _classify_error(f"{text}\n{stderr}") if is_err else None
            if is_err and not err_kind:
                err_kind = str(data.get("terminal_reason") or "provider_error")
            out_usage = dict(usage)
            if "total_cost_usd" in data:
                out_usage["cost_usd"] = data["total_cost_usd"]
            return ParsedTurn(
                ok=not is_err,
                text=text,
                summary=truncate_summary(text or stderr or (err_kind or "error")),
                served_model=served_model,
                served_vendor=canonical_vendor(served_model),
                proof=proof,
                error_kind=err_kind,
                usage=out_usage,
            )

        raw = stdout.strip() or stderr.strip()
        err_kind = _classify_error(raw) if exit_code != 0 else None
        return ParsedTurn(
            ok=exit_code == 0,
            text=raw,
            summary=truncate_summary(raw),
            proof="absent",
            error_kind=err_kind or ("provider_error" if exit_code != 0 else None),
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("claude")
        if not exe:
            return AuthStatus("unknown", "claude binary not found")
        env = dict(os.environ)
        if account_home:
            env[self.home_env_var] = account_home
        try:
            p = subprocess.run(
                [exe, "auth", "status"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, env=env, **run_flags(),
            )
            combined = f"{p.stdout}\n{p.stderr}".lower()
            if p.returncode == 0 and ("logged in" in combined or "authenticated" in combined or '"loggedin": true' in combined):
                return AuthStatus("authenticated", "claude auth status ok")
            if "expired" in combined or "time limit" in combined:
                return AuthStatus("expired", "login expired")
            if p.returncode != 0:
                return AuthStatus("unauthenticated", "not authenticated")
            return AuthStatus("unknown", "status inconclusive")
        except Exception:
            return AuthStatus("unknown", "status probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        # Claude exposes limit events via status-line / turn responses, never a free RPC.
        return []

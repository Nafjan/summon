"""Claude Code adapter (stdin transport, modelUsage provenance, loginExpiresAt probe)."""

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
    parse_iso_ms,
    truncate_summary,
    validate_selector,
)
from summon_core.proc import run_flags

_AUTH_ERR_SIGNS = (
    "failed to authenticate", "login reached its time limit",
    "not logged in", "run `claude auth login`", "invalid api key",
)


def _classify_error(text: str) -> str | None:
    low = text.lower()
    if any(s in low for s in _AUTH_ERR_SIGNS):
        return "auth_expired"
    if any(s in low for s in ("rate limit", "429", "usage limit reached", "limit reached")):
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
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        argv = [
            exe, "-p", "--output-format", "json",
            "--no-session-persistence", "--permission-prompts", "none",
            "--setting-sources", "user",  # always block untrusted repo .claude/settings.json hooks
        ]
        if req.permission == "read-only":
            argv.extend(["--tools", "Read,Glob,Grep", "--permission-mode", "plan"])
        elif req.permission == "write":
            argv.extend(["--permission-mode", "acceptEdits"])
        elif req.permission == "full":
            argv.append("--dangerously-skip-permissions")
        else:
            raise ValueError(f"unsupported claude permission tier: {req.permission!r}")

        if model:
            argv.extend(["--model", model])
        if effort:
            argv.extend(["--effort", effort])

        # Unset inherited API/auth/config vars unless explicitly allowed by account policy
        env: dict[str, str | None] = {}
        if not req.policy.get("allow_anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = None
            env["ANTHROPIC_AUTH_TOKEN"] = None
            env["ANTHROPIC_BASE_URL"] = None
        env[self.home_env_var] = req.account_home if req.account_home else None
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
            usage = dict(data["usage"]) if isinstance(data.get("usage"), dict) else {}
            if "total_cost_usd" in data:
                usage["cost_usd"] = data["total_cost_usd"]
            model_usage = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
            served_model: str | None = None
            proof = "absent"
            if len(model_usage) == 1:
                k, info = next(iter(model_usage.items()))
                served_model = str(info.get("canonicalModel") or k) if isinstance(info, dict) else str(k)
                proof = "reported"
            elif model_usage:
                vendors = set()
                for k, info in model_usage.items():
                    mid = str(info.get("canonicalModel") or k) if isinstance(info, dict) else str(k)
                    vendors.add(canonical_vendor(mid))
                best = max(
                    model_usage.items(),
                    key=lambda kv: int((kv[1] or {}).get("outputTokens", 0)) if isinstance(kv[1], dict) else 0,
                )
                served_model = str(best[1].get("canonicalModel") or best[0]) if isinstance(best[1], dict) else str(best[0])
                # Reported if every auxiliary model shares the exact same vendor
                proof = "reported" if (len(vendors) == 1 and None not in vendors) else "inferred"
            err_kind = _classify_error(f"{text}\n{stderr}") if is_err else None
            if is_err and not err_kind:
                err_kind = str(data.get("terminal_reason") or "provider_error")
            return ParsedTurn(
                ok=not is_err, text=text, summary=truncate_summary(text or stderr or (err_kind or "error")),
                served_model=served_model, served_vendor=canonical_vendor(served_model),
                proof=proof, error_kind=err_kind, usage=usage,
            )

        raw = stdout.strip() or stderr.strip()
        return ParsedTurn(
            ok=exit_code == 0, text=raw, summary=truncate_summary(raw),
            proof="absent", error_kind=(_classify_error(raw) or "provider_error") if exit_code != 0 else None,
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("claude")
        if not exe:
            return AuthStatus("unknown", "claude binary not found")
        env = dict(os.environ)
        if account_home:
            env[self.home_env_var] = account_home
        else:
            env.pop(self.home_env_var, None)
        try:
            p = subprocess.run(
                [exe, "auth", "status"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags(),
            )
            txt = p.stdout.strip()
            if txt.startswith("{"):
                try:
                    d = json.loads(txt)
                    exp_ms = parse_iso_ms(d.get("loginExpiresAt"))
                    if d.get("loggedIn") is True:
                        return AuthStatus("authenticated", "claude auth ok", expires_at_ms=exp_ms)
                    if d.get("loggedIn") is False:
                        return AuthStatus("unauthenticated", "claude login required", expires_at_ms=exp_ms)
                except ValueError:
                    pass
            low = f"{txt}\n{p.stderr}".lower()
            if "not logged in" in low or "false" in low:
                return AuthStatus("unauthenticated", "not authenticated")
            if "expired" in low or "time limit" in low:
                return AuthStatus("expired", "login expired")
            return AuthStatus("unknown", "status inconclusive")
        except Exception:
            return AuthStatus("unknown", "status probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        return []

"""Claude Code adapter (stream-json live steer/interrupt, full env scrub, rate limits)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from summon_adapters.base import (
    AuthStatus, ParsedTurn, QuotaWindow, StreamEvent, TurnCommand, TurnRequest,
    canonical_vendor, parse_epoch_or_iso_ms, parse_iso_ms, truncate_summary,
    validate_resume_ref, validate_selector,
)
from summon_core.proc import run_flags

_AUTH_ERR = ("failed to authenticate", "login reached its time limit", "not logged in", "run `claude auth login`", "invalid api key")
_BAD_SUBTYPES = frozenset({"error_during_execution", "interrupted", "error_max_turns", "error_max_budget_usd"})


def _failed(ev: dict[str, Any]) -> bool:
    reason = str(ev.get("terminal_reason") or "").lower()
    return bool(ev.get("is_error")) or str(ev.get("subtype")) in _BAD_SUBTYPES or reason in {
        "interrupted", "sigint", "error", "cancelled", "canceled", "failed",
    }


def _classify_error(text: str) -> str | None:
    low = text.lower()
    if any(s in low for s in _AUTH_ERR):
        return "auth_expired"
    if any(s in low for s in ("rate limit", "429", "usage limit reached", "limit reached")):
        return "rate_limited"
    if "safety" in low or "content policy" in low:
        return "safety_stop"
    return None


def _extract_model_usage(model_usage: dict[str, Any]) -> tuple[str | None, str]:
    if not model_usage:
        return None, "absent"
    if len(model_usage) == 1:
        k, info = next(iter(model_usage.items()))
        return (str(info.get("canonicalModel") or k) if isinstance(info, dict) else str(k)), "reported"
    # Selecting one model by token count is an inference even within one vendor.
    best = max(model_usage.items(), key=lambda kv: int((kv[1] or {}).get("outputTokens", 0)) if isinstance(kv[1], dict) else 0)
    served = str(best[1].get("canonicalModel") or best[0]) if isinstance(best[1], dict) else str(best[0])
    return served, "inferred"


def _parse_rate_limit(ev: dict[str, Any]) -> list[QuotaWindow]:
    info = ev.get("rate_limit_info")
    if not isinstance(info, dict):
        return []
    ts = int(time.time() * 1000)
    status = str(info.get("status") or "").lower()
    util = info.get("utilization")
    rem = round(max(0.0, (1.0 - float(util)) * 100.0), 2) if isinstance(util, (int, float)) else None
    if rem is None and isinstance(info.get("remaining_pct"), (int, float)):
        rem = round(float(info["remaining_pct"]), 2)
    if rem is None and status == "rejected":
        rem = 0.0
    src = f"claude_rate_limit_event:{status}" if status else "claude_rate_limit_event"
    kind = str(info.get("rateLimitType") or info.get("type") or "window")
    return [QuotaWindow(kind=kind, remaining_pct=rem, reset_at_ms=parse_epoch_or_iso_ms(info.get("resetsAt")),
                        source=src, observed_at_ms=ts)]


class ClaudeAdapter:
    name = "claude"
    supports_read_only = True
    isolation_level = "verified"
    home_env_var = "CLAUDE_CONFIG_DIR"
    steer_mode = "live"

    def format_steer_input(self, text: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}) + "\n"

    def format_interrupt_input(self, req_id: str) -> str:
        return json.dumps({"type": "control_request", "request_id": req_id, "request": {"subtype": "interrupt"}}) + "\n"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("claude") or "claude"
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        sid = validate_resume_ref(req.resume_ref)
        argv = [exe, "-p", "--output-format", "stream-json", "--verbose", "--permission-prompts", "none", "--setting-sources", "user"]
        if not req.resumable and not sid and not req.live_steer:
            argv.append("--no-session-persistence")
        if sid:
            argv.extend(["--resume", sid])
        if req.live_steer:
            argv.extend(["--input-format", "stream-json"])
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
        allow_api = bool(req.policy.get("allow_anthropic_api_key"))
        env: dict[str, str | None] = {
            k: None for k in os.environ
            if k.startswith("CLAUDE") or (not allow_api and k.startswith("ANTHROPIC_"))
        }
        env[self.home_env_var] = req.account_home if req.account_home else None
        return TurnCommand(argv=argv, env=env, stdin_text=self.format_steer_input(req.prompt) if req.live_steer else req.prompt, keep_stdin_open=req.live_steer)

    def parse_event(self, line: str) -> StreamEvent | None:
        s = line.strip()
        if not s.startswith("{"):
            return None
        try:
            ev = json.loads(s)
        except ValueError:
            return None
        if not isinstance(ev, dict):
            return None
        etype = ev.get("type")
        sid = str(ev["session_id"]) if isinstance(ev.get("session_id"), str) and ev["session_id"] else None
        cred_exp = parse_epoch_or_iso_ms(ev.get("credential_expires_at"))
        if etype == "system" and ev.get("subtype") == "init":
            return StreamEvent("init", session_id=sid, model=ev.get("model"), effort=ev.get("effort"), credential_expires_at_ms=cred_exp)
        if etype == "rate_limit_event":
            return StreamEvent("rate_limit", session_id=sid, rate_limits=_parse_rate_limit(ev), credential_expires_at_ms=cred_exp)
        if etype == "control_response":
            return StreamEvent("control_ack", session_id=sid, subtype=str((ev.get("response") or {}).get("subtype") or ""))
        if etype == "assistant" and isinstance(ev.get("message"), dict) and not ev.get("parent_tool_use_id"):
            msg = ev["message"]
            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    return StreamEvent("tool_start", session_id=sid, model=msg.get("model"), effort=ev.get("effort"), tool_name=str(b.get("name") or "tool"))
            texts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            return StreamEvent("text", session_id=sid, model=msg.get("model"), effort=ev.get("effort"), text="".join(texts))
        if etype == "user" and isinstance(ev.get("message"), dict):
            blocks = ev["message"].get("content") if isinstance(ev["message"].get("content"), list) else []
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                return StreamEvent("tool_end", session_id=sid)
        if etype == "result":
            sub = str(ev.get("subtype") or "")
            is_err = _failed(ev)
            usage = dict(ev["usage"]) if isinstance(ev.get("usage"), dict) else {}
            if "total_cost_usd" in ev:
                usage["cost_usd"] = ev["total_cost_usd"]
            served, _ = _extract_model_usage(ev.get("modelUsage") if isinstance(ev.get("modelUsage"), dict) else {})
            return StreamEvent("result", session_id=sid, model=served, text=str(ev.get("result") or ""),
                               is_error=is_err, error_kind=(_classify_error(str(ev.get("result") or "")) or ev.get("terminal_reason") or sub or "provider_error") if is_err else None,
                               subtype=sub, usage=usage, credential_expires_at_ms=cred_exp)
        return StreamEvent("other", session_id=sid, model=ev.get("model") if isinstance(ev.get("model"), str) else None)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        result_texts: list[str] = []
        result_obj: dict[str, Any] | None = None
        sid = effort_served = first_model = None
        rate_limits: list[QuotaWindow] = []
        cred_exp: int | None = None
        candidates = [ln.strip() for ln in stdout.splitlines() if ln.strip().startswith("{")]
        if stdout.strip().startswith("{") and len(candidates) > 1:
            candidates = [stdout.strip(), *candidates]
        for cand in candidates:
            try:
                ev = json.loads(cand)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if not sid and isinstance(ev.get("session_id"), str) and ev["session_id"]:
                sid = ev["session_id"]
            if ev.get("credential_expires_at"):
                cred_exp = parse_epoch_or_iso_ms(ev.get("credential_expires_at")) or cred_exp
            if ev.get("effort"):
                effort_served = str(ev["effort"])
            if ev.get("type") == "rate_limit_event":
                rate_limits.extend(_parse_rate_limit(ev))
            elif ev.get("type") == "system" and isinstance(ev.get("model"), str):
                first_model = first_model or ev["model"]
            elif ev.get("type") == "assistant" and isinstance(ev.get("message"), dict) and not ev.get("parent_tool_use_id"):
                if isinstance(ev["message"].get("model"), str) and not first_model:
                    first_model = ev["message"]["model"]
            elif ev.get("type") == "result" or ("result" in ev and "is_error" in ev):
                result_obj = ev
                if ev.get("result") is not None:
                    result_texts.append(str(ev.get("result")))
        if result_obj is not None:
            text = "\n".join(t for t in result_texts if t).strip() if len(result_texts) > 1 else str(result_obj.get("result") or "")
            sub = str(result_obj.get("subtype") or "")
            is_err = _failed(result_obj) or exit_code != 0
            usage = dict(result_obj["usage"]) if isinstance(result_obj.get("usage"), dict) else {}
            if "total_cost_usd" in result_obj:
                usage["cost_usd"] = result_obj["total_cost_usd"]
            served, proof = _extract_model_usage(result_obj.get("modelUsage") if isinstance(result_obj.get("modelUsage"), dict) else {})
            if not served and first_model:
                served, proof = first_model, "reported"
            err_kind = (_classify_error(f"{text}\n{stderr}") or result_obj.get("terminal_reason") or sub or "provider_error") if is_err else None
            return ParsedTurn(
                ok=not is_err, text=text, summary=truncate_summary(text or stderr or (err_kind or "error")),
                served_model=served, served_vendor=canonical_vendor(served), proof=proof,
                error_kind=str(err_kind) if err_kind else None, usage=usage,
                session_id=sid, effort_served=effort_served, rate_limits=rate_limits, credential_expires_at_ms=cred_exp,
            )
        # Positive completion required: exit 0 with empty/truncated stream without result is failure
        raw = stdout.strip() or stderr.strip()
        return ParsedTurn(
            ok=False, text=raw, summary=truncate_summary(raw or "missing result event"), served_model=first_model,
            served_vendor=canonical_vendor(first_model), proof="reported" if first_model else "absent",
            error_kind=(_classify_error(raw) or "no_result_event"),
            session_id=sid, effort_served=effort_served, rate_limits=rate_limits, credential_expires_at_ms=cred_exp,
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("claude")
        if not exe:
            return AuthStatus("unknown", "claude binary not found")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        if account_home:
            env[self.home_env_var] = account_home
        try:
            p = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags())
            txt = p.stdout.strip()
            if txt.startswith("{"):
                d = json.loads(txt)
                exp_ms = parse_iso_ms(d.get("loginExpiresAt"))
                if d.get("loggedIn") is True:
                    return AuthStatus("authenticated", "claude auth ok", expires_at_ms=exp_ms)
                if d.get("loggedIn") is False:
                    return AuthStatus("unauthenticated", "claude login required", expires_at_ms=exp_ms)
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

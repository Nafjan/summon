"""Kimi Code CLI adapter (`kimi -p --output-format stream-json`, KIMI_CODE_HOME)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

from summon_adapters.base import (
    AuthStatus,
    ParsedTurn,
    QuotaWindow,
    StreamEvent,
    TurnCommand,
    TurnRequest,
    canonical_vendor,
    truncate_summary,
    validate_resume_ref,
    validate_selector,
)
from summon_core.proc import run_flags


class KimiAdapter:
    name = "kimi"
    supports_read_only = False  # --plan is advisory, not an OS-enforced sandbox
    isolation_level = "experimental"
    home_env_var = "KIMI_CODE_HOME"
    steer_mode = "stop_resume"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        if req.permission == "read-only":
            raise ValueError("kimi has no enforced read-only sandbox; use --write in isolated worktree")
        exe = shutil.which("kimi") or "kimi"
        model = validate_selector(req.model, "model")
        sid = validate_resume_ref(req.resume_ref)
        argv = [exe, "--output-format", "stream-json"]
        if sid:
            argv.extend(["-S", sid])
        if req.permission not in ("write", "full"):
            raise ValueError(f"unsupported kimi permission tier: {req.permission!r}")
        if model:
            argv.extend(["-m", model])
        # Kimi 2.11.1 prompt mode rejects --yolo and --auto. Both tiers can run
        # shell commands. Isolate the worktree externally. "-" is a literal prompt.
        argv.extend(["-p", "--stdin"])
        env = {self.home_env_var: req.account_home or None, "KIMI_SHARE_DIR": req.account_home or None}
        return TurnCommand(argv=argv, env=env, stdin_text=req.prompt)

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
        sid = str(ev["session_id"]) if isinstance(ev.get("session_id"), str) and ev["session_id"] else None
        model = ev.get("model").strip() if isinstance(ev.get("model"), str) and ev["model"].strip() else None
        if ev.get("is_error") or ev.get("type") == "error" or str(ev.get("status", "")).lower() in ("error", "failed", "interrupted"):
            return StreamEvent("error", session_id=sid, model=model, is_error=True, error_kind="provider_error",
                               text=str(ev.get("message") or ev.get("error") or ""))
        if ev.get("role") == "assistant":
            content = ev.get("content")
            if isinstance(content, list):
                content = "".join(part["text"] for part in content if isinstance(part, dict)
                                  and part.get("type") == "text" and isinstance(part.get("text"), str))
            if isinstance(content, str) and content:
                return StreamEvent("text", session_id=sid, model=model, text=content, subtype="assistant")
        if ev.get("type") == "session.resume_hint" and sid:
            return StreamEvent("result", session_id=sid, model=model)
        if isinstance(ev.get("result"), str):
            return StreamEvent("result", session_id=sid, model=model, text=ev["result"],
                               usage=ev["usage"] if isinstance(ev.get("usage"), dict) else {})
        if isinstance(ev.get("text"), str):
            return StreamEvent("text", session_id=sid, model=model, text=ev["text"])
        if sid or model:
            return StreamEvent("init", session_id=sid, model=model)
        return StreamEvent("other")

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        parts: list[str] = []
        served_model = sid = None
        usage: dict[str, Any] = {}
        is_err = exit_code != 0
        complete = False
        errors = [stderr]
        for line in stdout.splitlines():
            event = self.parse_event(line)
            if event is None:
                continue
            sid = event.session_id or sid
            served_model = event.model or served_model
            is_err |= event.is_error
            if event.is_error:
                errors.append(event.text or "")
            if event.kind == "text":
                if event.subtype == "assistant" and parts:
                    parts.append("\n")
                parts.append(event.text or "")
                complete = False
            elif event.kind == "result":
                if event.text is not None:
                    parts = [event.text]
                complete = True
            if event.usage:
                usage = event.usage
        full_text = "".join(parts).strip()
        err_kind = None
        if is_err:
            low = "\n".join(errors).lower()
            if re.search(r"\b(?:login|auth|authentication|unauthorized|401)\b|invalid api key", low):
                err_kind = "auth_expired"
            elif re.search(r"\b429\b", low) or "quota" in low or "rate limit" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"
        elif not complete or not full_text:
            err_kind = "no_result_event"
        return ParsedTurn(
            ok=err_kind is None, text=full_text, summary=truncate_summary(full_text or stderr or err_kind or ""),
            served_model=served_model, served_vendor=canonical_vendor(served_model),
            proof="reported" if served_model else "absent", error_kind=err_kind, usage=usage, session_id=sid,
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("kimi")
        if not exe:
            return AuthStatus("unknown", "kimi binary not found")
        env = dict(os.environ)
        if account_home:
            env[self.home_env_var] = account_home
        try:
            p = subprocess.run(
                [exe, "doctor"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10, env=env, **run_flags(),
            )
            return AuthStatus("unknown", "kimi config ok (login unverified)" if p.returncode == 0 else "kimi doctor failed")
        except Exception:
            return AuthStatus("unknown", "kimi probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        return []

"""Kimi Code CLI adapter (`kimi -p --output-format stream-json`, KIMI_SHARE_DIR)."""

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
    home_env_var = "KIMI_SHARE_DIR"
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
        if req.permission == "write":
            argv.append("-y")
        elif req.permission == "full":
            argv.append("--auto")
        if model:
            argv.extend(["-m", model])
        # Kimi accepts `-p -` or stdin; keep prompt off argv
        argv.extend(["-p", "-"])
        env: dict[str, str | None] = {}
        env[self.home_env_var] = req.account_home if req.account_home else None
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
        if ev.get("is_error") or ev.get("type") == "error":
            return StreamEvent("error", session_id=sid, model=model, is_error=True, error_kind="provider_error")
        if isinstance(ev.get("result"), str):
            return StreamEvent("result", session_id=sid, model=model, text=ev["result"])
        if isinstance(ev.get("text"), str):
            return StreamEvent("text", session_id=sid, model=model, text=ev["text"])
        if sid or model:
            return StreamEvent("init", session_id=sid, model=model)
        return StreamEvent("other")

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        parts: list[str] = []
        served_model: str | None = None
        sid: str | None = None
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
            if isinstance(ev.get("session_id"), str) and ev["session_id"]:
                sid = ev["session_id"]
            if isinstance(ev.get("model"), str) and ev["model"].strip():
                served_model = ev["model"].strip()
                proof = "reported"
            if isinstance(ev.get("text"), str):
                parts.append(ev["text"])
            elif isinstance(ev.get("result"), str):
                parts = [ev["result"]]
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if ev.get("is_error") or ev.get("type") == "error":
                is_err = True

        full_text = "".join(parts).strip() or stdout.strip() or stderr.strip()
        err_kind = None
        if is_err:
            low = f"{full_text}\n{stderr}".lower()
            if "login" in low or "auth" in low or "401" in low:
                err_kind = "auth_expired"
            elif "429" in low or "quota" in low or "rate limit" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"
        return ParsedTurn(
            ok=not is_err, text=full_text, summary=truncate_summary(full_text),
            served_model=served_model, served_vendor=canonical_vendor(served_model),
            proof=proof, error_kind=err_kind, usage=usage, session_id=sid,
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

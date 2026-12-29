"""OpenCode gateway adapter — strict sandbox env & served-vendor attribution."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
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


def _standalone(exe: str) -> bool:
    try:
        stat = os.stat(exe)
        return _supports_standalone(exe, stat.st_mtime_ns, stat.st_size)
    except (OSError, subprocess.TimeoutExpired):
        return False


@lru_cache(maxsize=16)
def _supports_standalone(exe: str, mtime_ns: int, size: int) -> bool:
    """OpenCode 2 replaces --pure/--dir and --variant with a private server and #variant."""
    proc = subprocess.run([exe, "run", "--help"], capture_output=True, timeout=6, **run_flags())
    if proc.returncode:
        raise OSError("OpenCode capability probe failed")
    help_text = proc.stdout + proc.stderr
    return b"--standalone" in help_text and b"--pure" not in help_text


def _permission_json(permission: str) -> str:
    if permission == "read-only":
        policy = {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow"}
    elif permission == "write":
        policy = {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow",
                  "list": "allow", "edit": "allow", "write": "allow", "bash": "allow"}
    elif permission == "full":
        policy = {"*": "allow"}
    else:
        raise ValueError(f"unsupported opencode permission tier: {permission!r}")
    return json.dumps(policy, separators=(",", ":"))


class OpenCodeAdapter:
    name = "opencode"
    supports_read_only = True
    isolation_level = "experimental"
    home_env_var = "XDG_CONFIG_HOME"
    steer_mode = "stop_resume"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("opencode") or "opencode"
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        sid = validate_resume_ref(req.resume_ref)
        standalone = _standalone(exe)
        argv = [exe, "run", "--format", "json"]
        argv.extend(["--standalone"] if standalone else ["--pure", "--dir", req.cwd])
        if standalone and effort:
            if not model:
                raise ValueError("OpenCode standalone requires a model to select a variant")
            model, effort = f"{model}#{effort}", None
        if sid:
            argv.extend(["-s", sid])
        if model:
            argv.extend(["--model", model])
        if effort:
            argv.extend(["--variant", effort])
        if req.permission in ("write", "full"):
            argv.append("--auto")

        env: dict[str, str | None] = {
            "OPENCODE_PERMISSION": _permission_json(req.permission),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_PURE": "1",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        }
        if standalone:
            # Agent-specific rules override global permissions. Select a fresh
            # primary agent so user-defined agents cannot reopen denied tools.
            name = "summon-" + secrets.token_hex(8)
            policy = json.loads(env["OPENCODE_PERMISSION"])
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps({
                "permission": policy,
                "agent": {name: {"mode": "primary", "permission": policy}},
            })
            argv.extend(["--agent", name])
        if req.account_home:
            base = Path(req.account_home)
            env["XDG_CONFIG_HOME"] = str(base / "config")
            env["XDG_DATA_HOME"] = str(base / "data")
            env["XDG_STATE_HOME"] = str(base / "state")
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
        sid = str(ev["sessionID"]) if isinstance(ev.get("sessionID"), str) and ev["sessionID"] else None
        part = ev.get("part") if isinstance(ev.get("part"), dict) else ev
        model = part.get("model") or ev.get("model") or part.get("modelID") or ev.get("modelID")
        model = str(model).strip() if isinstance(model, str) and model.strip() else None
        if ev.get("type") == "error":
            return StreamEvent("error", session_id=sid, model=model, is_error=True, error_kind="provider_error")
        if part.get("type") == "step-finish" and part.get("reason") == "stop":
            return StreamEvent("result", session_id=sid, model=model,
                               usage=part["tokens"] if isinstance(part.get("tokens"), dict) else {})
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            return StreamEvent("text", session_id=sid, model=model, text=part["text"])
        if sid or model:
            return StreamEvent("init", session_id=sid, model=model)
        return StreamEvent("other")

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        text_parts: list[str] = []
        served_model: str | None = None
        sid: str | None = None
        proof = "absent"
        usage: dict[str, Any] = {}
        is_err = exit_code != 0
        complete = False
        errors = [stderr]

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
            if not sid and isinstance(ev.get("sessionID"), str) and ev["sessionID"]:
                sid = ev["sessionID"]
            part = ev.get("part") if isinstance(ev.get("part"), dict) else ev
            if part.get("type") in ("step-start", "text", "tool", "step-finish"):
                complete = part["type"] == "step-finish" and part.get("reason") == "stop"
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            for key in ("model", "modelID"):
                val = part.get(key) or ev.get(key)
                if isinstance(val, str) and val.strip():
                    served_model = val.strip()
                    proof = "reported"
            if isinstance(part.get("tokens"), dict):
                usage = part["tokens"]
            if ev.get("type") == "error":
                is_err = True
                error = ev.get("error")
                if isinstance(error, dict):
                    data = error.get("data") if isinstance(error.get("data"), dict) else {}
                    errors.extend(str(v) for v in (error.get("name"), error.get("message"),
                                                   data.get("message"), data.get("statusCode")) if v)
                else:
                    errors.append(str(error or ev.get("message") or ""))

        full_text = "".join(text_parts).strip()
        err_kind = None
        if is_err:
            low = "\n".join(errors).lower()
            if re.search(r"\b(?:auth|authentication|unauthorized|401)\b|invalid api key|providerautherror", low):
                err_kind = "auth_expired"
            elif re.search(r"\b429\b", low) or "rate limit" in low or "quota" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"
        elif not complete or not full_text:
            err_kind = "no_result_event"
        return ParsedTurn(
            ok=err_kind is None, text=full_text, summary=truncate_summary(full_text or stderr or err_kind or ""),
            served_model=served_model, served_vendor=canonical_vendor(served_model),
            proof=proof, error_kind=err_kind, usage=usage, session_id=sid,
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("opencode")
        if not exe:
            return AuthStatus("unknown", "opencode binary not found")
        env = dict(os.environ)
        if account_home:
            base = Path(account_home)
            env["XDG_CONFIG_HOME"] = str(base / "config")
            env["XDG_DATA_HOME"] = str(base / "data")
            env["XDG_STATE_HOME"] = str(base / "state")
        try:
            p = subprocess.run(
                [exe, "auth", "list", "--standalone" if _standalone(exe) else "--pure"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10, env=env, **run_flags(),
            )
            low = p.stdout.lower()
            if p.returncode == 0 and ("credential" in low and "0 credential" not in low):
                return AuthStatus("authenticated", "opencode credentials configured")
            return AuthStatus("unknown", "no confirmed opencode credentials")
        except Exception:
            return AuthStatus("unknown", "opencode auth probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        return []

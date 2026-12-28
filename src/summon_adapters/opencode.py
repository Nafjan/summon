"""OpenCode gateway adapter — strict sandbox env & served-vendor attribution."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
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


def _permission_json(permission: str, cwd: str) -> str:
    """Build deny-by-default OPENCODE_PERMISSION JSON matching permission tier."""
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

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("opencode") or "opencode"
        argv = [exe, "run", "--format", "json", "--pure", "--dir", req.cwd]
        if req.model:
            argv.extend(["--model", req.model])
        if req.effort:
            argv.extend(["--variant", req.effort])
        if req.permission in ("write", "full"):
            argv.append("--auto")

        # Hardened child env: untrusted repo configs/plugins/skills cannot hijack execution
        env: dict[str, str] = {
            "OPENCODE_PERMISSION": _permission_json(req.permission, req.cwd),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_PURE": "1",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        }
        if req.account_home:
            base = Path(req.account_home)
            env["XDG_CONFIG_HOME"] = str(base / "config")
            env["XDG_DATA_HOME"] = str(base / "data")
            env["XDG_STATE_HOME"] = str(base / "state")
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
            part = ev.get("part") if isinstance(ev.get("part"), dict) else ev
            ptype = part.get("type")
            if ptype == "text" and isinstance(part.get("text"), str):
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

        full_text = "".join(text_parts).strip() or stdout.strip() or stderr.strip()
        err_kind = None
        if is_err:
            low = f"{full_text}\n{stderr}".lower()
            if "auth" in low or "api key" in low or "401" in low:
                err_kind = "auth_expired"
            elif "429" in low or "rate limit" in low or "quota" in low:
                err_kind = "rate_limited"
            else:
                err_kind = "provider_error"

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
                [exe, "auth", "list"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=10, env=env, **run_flags(),
            )
            if p.returncode == 0 and p.stdout.strip():
                return AuthStatus("authenticated", "opencode auth configured")
            return AuthStatus("unknown", "no confirmed opencode auth")
        except Exception:
            return AuthStatus("unknown", "opencode auth probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        # OpenCode wraps arbitrary upstream providers; quota depends on upstream.
        return []

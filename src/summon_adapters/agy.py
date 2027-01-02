"""Antigravity CLI (agy) adapter — `-p=` NDJSON stdin, conversation resume, usage JSON."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from summon_adapters.base import (
    AuthStatus, ParsedTurn, QuotaWindow, StreamEvent, TurnCommand, TurnRequest,
    canonical_vendor, parse_iso_ms, truncate_summary, validate_resume_ref, validate_selector,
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
    groups = (((obj.get("command") or {}).get("data") or {}).get("groups")) if isinstance(obj, dict) else None
    if isinstance(groups, list):
        for g in groups:
            gname = str(g.get("name") or "group").lower().split()[0]
            for b in g.get("buckets") or []:
                frac = b.get("remaining_fraction") if isinstance(b, dict) else None
                if isinstance(frac, (int, float)):
                    windows.append(QuotaWindow(
                        kind=f"{gname}:{b.get('window') or 'unknown'}", remaining_pct=round(float(frac) * 100.0, 2),
                        reset_at_ms=parse_iso_ms(b.get("reset_time")), source="agy_usage_json", observed_at_ms=ts,
                    ))
        return windows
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
                    kind=str(it.get("kind") or it.get("window") or "unknown"), remaining_pct=round(float(rem), 2),
                    reset_at_ms=parse_iso_ms(it.get("reset_time")), source="agy_usage_json", observed_at_ms=ts,
                ))
    return windows


_READ_ONLY_SETTINGS = json.dumps({
    "agentMode": "",
    "toolPermission": "request-review",
    "permissions": {
        "allow": [],
        "ask": [],
        "deny": ["write_file(*)", "command(*)", "mcp(*)", "execute_url(*)", "read_url(*)"],
    },
}, separators=(",", ":"))


class AgyAdapter:
    name = "agy"
    supports_read_only = True
    isolation_level = "experimental"
    home_env_var = "USERPROFILE" if os.name == "nt" else "HOME"
    steer_mode = "next_turn"

    def format_steer_input(self, text: str) -> str:
        return json.dumps({"event": "user", "message": {"role": "user", "content": text}}) + "\n"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("agy") or "agy"
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        sid = validate_resume_ref(req.resume_ref)
        argv = [exe, "--input-format", "stream-json", "--output-format", "stream-json", "--no-server"]
        if req.permission == "read-only":
            argv.extend(["--settings", _READ_ONLY_SETTINGS])
        elif req.permission == "write":
            argv.extend(["--mode", "auto"])
        elif req.permission == "full":
            argv.extend(["--mode", "accept-edits", "--dangerously-skip-permissions"])
        else:
            raise ValueError(f"unsupported agy permission tier: {req.permission!r}")
        if sid:
            argv.extend(["--conversation", sid])
        if model:
            argv.extend(["--model", model])
        if effort:
            argv.extend(["--effort", effort])
        argv.append("-p=")  # Report 2: `-p` before flags eats the next flag; `-p=` reads NDJSON stdin
        env: dict[str, str | None] = {}
        if req.account_home:
            env["HOME"] = req.account_home
            if os.name == "nt":
                env["USERPROFILE"] = req.account_home
        return TurnCommand(argv=argv, env=env, stdin_text=self.format_steer_input(req.prompt), keep_stdin_open=req.live_steer)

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
        if ev.get("event") == "step_update" and isinstance(ev.get("step_update"), dict):
            step = ev["step_update"]
            sid = step.get("conversation_id")
            state = str(step.get("state") or "").upper()
            stype = str(step.get("step_type") or "").lower()
            if stype == "tool" and state in ("ACTIVE", "DONE", "ERROR", "CANCELLED"):
                return StreamEvent("tool_start" if state == "ACTIVE" else "tool_end",
                                   session_id=sid, tool_name=str(step.get("tool_name") or "tool"))
            if stype == "agent_response" and state not in ("ERROR", "CANCELLED") and isinstance(step.get("text_delta"), str):
                return StreamEvent("text", session_id=sid, text=step.get("text_delta"))
            return StreamEvent("other", session_id=sid)
        if ev.get("event") == "init" and isinstance(ev.get("init"), dict):
            ev = {**ev, **ev["init"]}
            ev.pop("model", None)  # init.model echoes the request, not service evidence.
        nested = ev.get("event") == "result" and isinstance(ev.get("result"), dict)
        if nested:
            ev = {**ev, **ev["result"]}
        sid = ev.get("conversation_id") if isinstance(ev.get("conversation_id"), str) else None
        model = next((ev[k].strip() for k in ("served_model", "canonicalModel", "model")
                      if isinstance(ev.get(k), str) and ev[k].strip()), None)
        effort = ev.get("effort") if isinstance(ev.get("effort"), str) else None
        status = str(ev.get("status") or "").upper()
        if (ev.get("is_error") or ev.get("error") or ev.get("type") == "error"
                or (nested or status) and status != "SUCCESS"):
            return StreamEvent("result" if nested else "error", session_id=sid, model=model, is_error=True,
                               text=str(ev.get("error") or ev.get("response") or ""),
                               error_kind="interrupted" if status == "INTERRUPTED" else "provider_error")
        text = ev.get("response") if nested else ev.get("result", ev.get("response"))
        if isinstance(text, str):
            return StreamEvent("result", session_id=sid, model=model, effort=effort, text=text,
                               usage=ev["usage"] if isinstance(ev.get("usage"), dict) else {})
        if isinstance(ev.get("text"), str):
            return StreamEvent("text", session_id=sid, model=model, effort=effort, text=ev["text"])
        return StreamEvent("init" if sid or model or ev.get("event") == "init" else "other", session_id=sid, model=model, effort=effort)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        sid = model = effort = error = None
        result: StreamEvent | None = None
        for line in stdout.splitlines():
            event = self.parse_event(line)
            if event is None:
                continue
            sid = sid or event.session_id
            model = event.model or model
            effort = event.effort or effort
            if event.is_error:
                error = event
            elif event.kind == "result":
                result = event
            elif event.kind in ("text", "init", "tool_start", "tool_end", "other"):
                result = None
        terminal = error or result
        text = (terminal.text or "") if terminal else ""
        kind = None
        if exit_code or error or not text.strip():
            low = f"{error.text if error else ''}\n{stderr}".lower()
            if any(k in low for k in ("login", "auth", "401")):
                kind = "auth_expired"
            elif any(k in low for k in ("429", "quota")):
                kind = "rate_limited"
            else:
                kind = error.error_kind if error else "provider_error" if exit_code else "no_result_event"
        return ParsedTurn(ok=kind is None, text=text, summary=truncate_summary(text or stderr or kind or ""),
                          served_model=model, served_vendor=canonical_vendor(model), effort_served=effort,
                          proof="reported" if model else "absent", error_kind=kind,
                          usage=result.usage if result else {}, session_id=sid)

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
            p = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags())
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
            p = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags())
            return parse_agy_usage(p.stdout) if p.returncode == 0 else []
        except Exception:
            return []

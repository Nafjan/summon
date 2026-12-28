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


class AgyAdapter:
    name = "agy"
    supports_read_only = False
    isolation_level = "experimental"
    home_env_var = "USERPROFILE" if os.name == "nt" else "HOME"
    steer_mode = "next_turn"

    def format_steer_input(self, text: str) -> str:
        return json.dumps({"event": "user", "message": {"role": "user", "content": text}}) + "\n"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        if req.permission == "read-only":
            raise ValueError("agy has no enforced read-only sandbox; use --write in isolated worktree")
        exe = shutil.which("agy") or "agy"
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        sid = validate_resume_ref(req.resume_ref)
        argv = [
            exe, "--input-format", "stream-json", "--output-format", "stream-json",
            "--no-server", "--mode", "auto" if req.permission == "write" else "accept-edits",
        ]
        if sid:
            argv.extend(["--conversation", sid])
        if req.permission == "full":
            argv.append("--dangerously-skip-permissions")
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
        sid = str(ev["conversation_id"]) if isinstance(ev.get("conversation_id"), str) and ev["conversation_id"] else None
        model = None
        for k in ("served_model", "canonicalModel", "model"):
            if isinstance(ev.get(k), str) and ev[k].strip():
                model = ev[k].strip()
                break
        if ev.get("is_error") or ev.get("type") == "error" or str(ev.get("status") or "").upper() in ("ERROR", "INTERRUPTED"):
            return StreamEvent("error", session_id=sid, model=model, is_error=True, error_kind="interrupted" if "INTERRUPT" in str(ev.get("status") or "").upper() else "provider_error")
        if isinstance(ev.get("result"), str) or isinstance(ev.get("response"), str):
            return StreamEvent("result", session_id=sid, model=model, text=str(ev.get("result") or ev.get("response") or ""),
                               usage=ev["usage"] if isinstance(ev.get("usage"), dict) else {})
        if isinstance(ev.get("text"), str):
            return StreamEvent("text", session_id=sid, model=model, text=ev["text"])
        if sid or model:
            return StreamEvent("init", session_id=sid, model=model)
        return StreamEvent("other")

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        delta_parts: list[str] = []
        final_result: str | None = None
        served_model = sid = None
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
            if not sid and isinstance(ev.get("conversation_id"), str) and ev["conversation_id"]:
                sid = ev["conversation_id"]
            if ev.get("served_model"):
                served_model, proof = str(ev["served_model"]).strip(), "reported"
            elif served_model is None:
                for key in ("canonicalModel", "model"):
                    val = ev.get(key)
                    if isinstance(val, str) and val.strip():
                        served_model, proof = val.strip(), "reported"
                        break
            if isinstance(ev.get("result"), str):
                final_result = ev["result"]
            elif isinstance(ev.get("response"), str):
                final_result = ev["response"]
            elif isinstance(ev.get("text"), str):
                delta_parts.append(ev["text"])
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if ev.get("is_error") or ev.get("type") == "error" or str(ev.get("status") or "").upper() in ("ERROR", "INTERRUPTED"):
                is_err = True
        full_text = final_result if final_result is not None else ("".join(delta_parts).strip() or stdout.strip() or stderr.strip())
        err_kind = None
        if is_err:
            low = f"{full_text}\n{stderr}".lower()
            err_kind = "auth_expired" if any(k in low for k in ("login", "auth", "401")) else (
                "rate_limited" if any(k in low for k in ("429", "quota")) else "provider_error"
            )
        return ParsedTurn(ok=not is_err, text=full_text, summary=truncate_summary(full_text),
                          served_model=served_model, served_vendor=canonical_vendor(served_model),
                          proof=proof, error_kind=err_kind, usage=usage, session_id=sid)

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

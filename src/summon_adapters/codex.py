"""OpenAI Codex adapter (app-server live steer, sandboxed resume, non-blocking quota probe)."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from typing import Any

from summon_adapters.base import (
    AuthStatus, ParsedTurn, QuotaWindow, StreamEvent, TurnCommand, TurnRequest,
    canonical_vendor, parse_epoch_or_iso_ms, truncate_summary, validate_resume_ref, validate_selector,
)
from summon_core.proc import close_job, run_flags, spawn_contained, stop_tree


def _parse_rate_limits(payload: dict[str, Any], *, source: str = "codex_app_server") -> list[QuotaWindow]:
    ts = int(time.time() * 1000)
    root = payload.get("rateLimits") if isinstance(payload.get("rateLimits"), dict) else payload
    windows: list[QuotaWindow] = []
    for key, default_kind in (("primary", "5h"), ("secondary", "weekly")):
        bucket = root.get(key)
        if not isinstance(bucket, dict):
            continue
        used = bucket.get("usedPercent")
        rem = round(max(0.0, 100.0 - float(used)), 2) if used is not None else None
        mins = bucket.get("windowDurationMins")
        kind = default_kind if not isinstance(mins, (int, float)) else ("weekly" if mins >= 1440 else ("5h" if mins <= 360 else f"{int(mins)}m"))
        windows.append(QuotaWindow(kind=kind, remaining_pct=rem,
                                   reset_at_ms=parse_epoch_or_iso_ms(bucket.get("resetsAt") or bucket.get("resetAt")),
                                   source=source, observed_at_ms=ts))
    return windows


def _completed(ev: dict[str, Any]) -> bool:
    return str(ev.get("status", "completed")).lower() in ("completed", "success", "succeeded")


class CodexAdapter:
    name = "codex"
    supports_read_only = True
    isolation_level = "verified"
    home_env_var = "CODEX_HOME"
    steer_mode = "live"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        exe = shutil.which("codex") or "codex"
        model = validate_selector(req.model, "model")
        effort = validate_selector(req.effort, "effort")
        sid = validate_resume_ref(req.resume_ref)
        env: dict[str, str | None] = {self.home_env_var: req.account_home or None}
        if not req.policy.get("allow_openai_api_key"):
            env.update({"OPENAI_API_KEY": None, "CODEX_API_KEY": None})
        acct_cfg = ["-c", "cli_auth_credentials_store=file", "-c", "forced_login_method=chatgpt", "-c", "model_provider=openai"] if req.account_home else []
        if req.live_steer:
            return TurnCommand(argv=[exe, *acct_cfg, "app-server", "--listen", "stdio://"],
                               env=env, stdin_text=None, keep_stdin_open=True, transport="codex_app_server")
        argv = [exe, *acct_cfg]
        if model:
            argv.extend(["-m", model])
        if effort:
            argv.extend(["-c", f"model_reasoning_effort={effort}"])
        sandbox = "read-only" if req.permission == "read-only" else "workspace-write"
        if sid:
            # Preserve explicit sandbox permission on non-live exec resume (Seat 3 Crit #3)
            argv.extend(["exec", "resume", "--json", "--skip-git-repo-check"])
            argv.extend(["--dangerously-bypass-approvals-and-sandbox"] if req.permission == "full" else ["-c", f"sandbox_mode={sandbox}"])
            argv.extend([sid, "-"])
            return TurnCommand(argv=argv, env=env, stdin_text=req.prompt)
        argv.extend(["exec", "--json", "--skip-git-repo-check", "-C", req.cwd])
        if not req.resumable:
            argv.append("--ephemeral")
        argv.extend(["--dangerously-bypass-approvals-and-sandbox"] if req.permission == "full" else ["-s", sandbox])
        argv.append("-")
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
        etype = ev.get("type")
        sid = str(ev["thread_id"]) if isinstance(ev.get("thread_id"), str) and ev["thread_id"] else None
        model = ev.get("model") if isinstance(ev.get("model"), str) and ev["model"] else None
        effort = ev.get("effort") if isinstance(ev.get("effort"), str) and ev["effort"] else None
        if etype == "thread.started":
            return StreamEvent("init", session_id=sid, model=model, effort=effort)
        if etype == "turn_context":
            p = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
            return StreamEvent("init", session_id=sid, model=p.get("model") or model, effort=p.get("effort") or effort)
        if etype == "item.started" and isinstance(ev.get("item"), dict) and ev["item"].get("type") not in ("agent_message", "reasoning"):
            return StreamEvent("tool_start", session_id=sid, tool_name=str(ev["item"].get("type") or "tool"))
        if etype == "item.completed" and isinstance(ev.get("item"), dict):
            it = ev["item"]
            if it.get("type") == "agent_message":
                return StreamEvent("text", session_id=sid, text=str(it.get("text") or ""))
            if it.get("type") != "reasoning":
                return StreamEvent("tool_end", session_id=sid, tool_name=str(it.get("type") or "tool"))
        if etype == "turn.completed" and _completed(ev):
            return StreamEvent("result", session_id=sid, model=model, effort=effort, usage=ev["usage"] if isinstance(ev.get("usage"), dict) else {})
        if etype in ("turn.failed", "turn.completed", "error"):
            err_obj = ev.get("error")
            msg = str(err_obj.get("message") if isinstance(err_obj, dict) else (err_obj or ev.get("message") or "turn failed"))
            return StreamEvent("error", session_id=sid, text=msg, is_error=True, error_kind="provider_error")
        return StreamEvent("other", session_id=sid, model=model, effort=effort)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        last_text = err_msg = ""
        usage: dict[str, Any] = {}
        served_model = sid = effort_served = None
        proof = "absent"
        failed = seen_completed = False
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
            if not sid and isinstance(ev.get("thread_id"), str) and ev["thread_id"]:
                sid = ev["thread_id"]
            if isinstance(ev.get("model"), str) and ev["model"]:
                served_model, proof = ev["model"], "reported"
            etype = ev.get("type")
            if etype == "turn_context":
                p = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
                if isinstance(p.get("model"), str) and p["model"]:
                    served_model, proof = p["model"], "reported"
                if isinstance(p.get("effort"), str) and p["effort"]:
                    effort_served = p["effort"]
            elif etype == "turn.completed":
                seen_completed = True
                failed |= not _completed(ev)
                if isinstance(ev.get("effort"), str) and ev["effort"]:
                    effort_served = ev["effort"]
                if isinstance(ev.get("usage"), dict):
                    usage = ev["usage"]
            elif etype in ("turn.failed", "error"):
                failed = True
                err_obj = ev.get("error")
                err_msg = str(err_obj.get("message") if isinstance(err_obj, dict) else (err_obj or ev.get("message") or "turn failed"))
            elif etype == "item.completed" and isinstance(ev.get("item"), dict) and ev["item"].get("type") == "agent_message":
                last_text = str(ev["item"].get("text") or last_text)
        # Positive completion required: exit 0 without turn.completed fails closed
        if exit_code == 0 and not failed and not seen_completed:
            return ParsedTurn(ok=False, text=stderr.strip(), summary=truncate_summary(stderr.strip() or "missing turn.completed"),
                              served_model=served_model, served_vendor=canonical_vendor(served_model),
                              proof=proof, error_kind="no_result_event", usage=usage, session_id=sid, effort_served=effort_served)
        ok = (exit_code == 0) and (not failed)
        text = last_text if ok else (last_text or err_msg or stderr.strip())
        err_kind = None
        if not ok:
            low = f"{err_msg}\n{stderr}".lower()
            err_kind = "auth_expired" if any(k in low for k in ("auth", "login", "401")) else (
                "rate_limited" if any(k in low for k in ("429", "rate limit", "quota")) else "provider_error"
            )
        return ParsedTurn(ok=ok, text=text, summary=truncate_summary(text or err_msg or stderr),
                          served_model=served_model, served_vendor=canonical_vendor(served_model),
                          proof=proof, error_kind=err_kind, usage=usage, session_id=sid, effort_served=effort_served)

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        exe = shutil.which("codex")
        if not exe:
            return AuthStatus("unknown", "codex binary not found")
        env = dict(os.environ)
        env.pop(self.home_env_var, None)
        if account_home:
            env[self.home_env_var] = account_home
        try:
            p = subprocess.run([exe, "login", "status"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=15, env=env, **run_flags())
            low = f"{p.stdout}\n{p.stderr}".lower()
            if p.returncode == 0 and "logged in" in low and "not logged in" not in low:
                return AuthStatus("authenticated", "codex login status ok")
            return AuthStatus("unauthenticated", "codex login required")
        except Exception:
            return AuthStatus("unknown", "codex status probe failed")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        """Bounded, drained `account/rateLimits/read` over app-server (0 tokens)."""
        exe = shutil.which("codex")
        if not exe:
            return []
        env: dict[str, str | None] = {"OPENAI_API_KEY": None, "CODEX_API_KEY": None, self.home_env_var: account_home or None}
        argv = [exe, *(["-c", "cli_auth_credentials_store=file", "-c", "forced_login_method=chatgpt", "-c", "model_provider=openai"] if account_home else []), "app-server"]
        cp = None
        out_q: queue.Queue[str | None] = queue.Queue()
        try:
            cp = spawn_contained(argv, env=env, stdin_pipe=True)
            def _pump(pipe, push: bool) -> None:
                try:
                    for raw in iter(pipe.readline, b""):
                        if push:
                            out_q.put(raw.decode("utf-8", errors="replace"))
                except Exception:
                    pass
                finally:
                    if push:
                        out_q.put(None)
            threading.Thread(target=_pump, args=(cp.proc.stdout, True), daemon=True).start()
            threading.Thread(target=_pump, args=(cp.proc.stderr, False), daemon=True).start()
            def _send(obj: dict[str, Any]) -> None:
                assert cp and cp.proc.stdin
                cp.proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
                cp.proc.stdin.flush()
            def _recv(target_id: int, timeout_s: float = 8.0) -> dict[str, Any] | None:
                end = time.monotonic() + timeout_s
                while (rem := end - time.monotonic()) > 0:
                    try:
                        ln = out_q.get(timeout=min(0.25, rem))
                    except queue.Empty:
                        continue
                    if ln is None:
                        return None
                    s = ln.strip()
                    if s.startswith("{"):
                        try:
                            msg = json.loads(s)
                            if msg.get("id") == target_id:
                                return msg
                        except ValueError:
                            continue
                return None
            _send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "summon", "version": "4.0"}}})
            if not _recv(1):
                return []
            _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            _send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
            rl = _recv(2)
            if rl and isinstance(rl.get("result"), dict):
                return _parse_rate_limits(rl["result"])
        except Exception:
            return []
        finally:
            if cp is not None:
                stop_tree(cp, grace_s=1.0)
                close_job(cp)
        return []

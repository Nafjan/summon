"""Empirical 3-step CLI capability canary -> ~/.agents/capabilities.json (no runner import)."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from summon_adapters import get_adapter
from summon_adapters.base import TurnRequest, adapter_steer_mode
from summon_core.proc import close_job, is_process_alive, run_flags, spawn_contained, stop_tree
from summon_core.store import atomic_write_text, now_ms

DEFAULT_CAPABILITIES_FILE = Path.home() / ".agents" / "capabilities.json"


def capabilities_path(override: Path | str | None = None) -> Path:
    raw = override or os.environ.get("SUMMON_CAPABILITIES_FILE") or DEFAULT_CAPABILITIES_FILE
    return Path(raw).expanduser().resolve()


def load_capabilities(path: Path | str | None = None) -> dict[str, Any]:
    fp = capabilities_path(path)
    if not fp.exists():
        return {"schema": "summon.capabilities/v1", "clis": {}}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"schema": "summon.capabilities/v1", "clis": {}}
    except (OSError, ValueError):
        return {"schema": "summon.capabilities/v1", "clis": {}}


def _cli_version(cli: str) -> str:
    exe = shutil.which(cli)
    if not exe:
        return "missing"
    try:
        p = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=6, **run_flags())
        lines = (p.stdout or p.stderr).strip().splitlines()
        return lines[0][:80] if lines else "unknown"
    except Exception:
        return "unknown"


def _run_turn(adapter: Any, req: TurnRequest, timeout_s: float = 45.0) -> Any:
    cmd = adapter.build_command(req)
    env = dict(os.environ)
    env.update(cmd.env)
    cp = spawn_contained(cmd.argv, cwd=req.cwd, env=env, stdin_pipe=cmd.stdin_text is not None)
    try:
        out_b, err_b = cp.proc.communicate(
            input=(cmd.stdin_text.encode("utf-8") if cmd.stdin_text is not None else None),
            timeout=timeout_s,
        )
        return adapter.parse_output(
            (out_b or b"").decode("utf-8", errors="replace"),
            (err_b or b"").decode("utf-8", errors="replace"),
            int(cp.proc.returncode or 0),
        )
    finally:
        stop_tree(cp, grace_s=0.5)
        close_job(cp)


def _test_child_dies_on_stop() -> bool:
    """Spawn parent->grandchild sleeper with bounded PID read, stop tree, verify dead."""
    script = (
        "import subprocess,sys,time;"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
        "print(p.pid,flush=True);time.sleep(60)"
    )
    cp = None
    try:
        cp = spawn_contained([sys.executable, "-c", script], stdin_pipe=False)
        pid_q: queue.Queue[str | None] = queue.Queue()
        def _rd() -> None:
            try:
                ln = cp.proc.stdout.readline() if cp.proc.stdout else b""
                pid_q.put(ln.decode("utf-8", errors="replace").strip() or None)
            except Exception:
                pid_q.put(None)
        threading.Thread(target=_rd, daemon=True).start()
        raw_pid = pid_q.get(timeout=5.0)
        if not raw_pid or not raw_pid.isdigit():
            return False
        gc_pid = int(raw_pid)
        time.sleep(0.1)
        stop_tree(cp, grace_s=1.0)
        time.sleep(0.2)
        return not is_process_alive(gc_pid, None)
    except Exception:
        return False
    finally:
        if cp is not None:
            stop_tree(cp, grace_s=0.5)
            close_job(cp)


def run_cli_canary(
    cli: str,
    *,
    account_home: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    apply: bool = False,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Preview (dry-run) or execute the 3-step Report 2 CLI capability canary."""
    adapter = get_adapter(cli)
    version = _cli_version(cli)
    if not apply:
        return {
            "ok": True, "dry_run": True, "cli": adapter.name, "version": version,
            "summary": f"dry-run canary for {adapter.name} ({version}): pass --apply to run 2 tiny turns + child-stop test",
            "steps": ["1. Remember 7731 (capture session_id & model)", "2. Resume with model+effort (verify 7731)", "3. Verify child process dies on stop_tree"],
        }

    child_dies = _test_child_dies_on_stop()
    perm = "read-only" if adapter.supports_read_only else "write"
    try:
        with tempfile.TemporaryDirectory(prefix=f"summon-canary-{adapter.name}-") as td:
            r1 = _run_turn(adapter, TurnRequest(
                prompt="Remember the number 7731. Reply only OK.",
                cwd=td, permission=perm, model=model, effort=effort,
                account_home=account_home, resumable=True,
            ))
            sid = r1.session_id
            r2 = _run_turn(adapter, TurnRequest(
                prompt="Which number did I ask you to remember? Reply only the digits.",
                cwd=td, permission=perm, model=model or r1.served_model, effort=effort,
                account_home=account_home, resume_ref=sid, resumable=True,
            )) if (r1.ok and sid) else None
    except Exception as exc:
        return {"ok": False, "dry_run": False, "error": str(exc)[:180],
                "summary": f"canary {adapter.name}@{version} failed: {str(exc)[:120]}"}

    same_id = (r2.session_id == sid) if (r2 and sid and r2.session_id) else False
    expected_model = model or r1.served_model
    if r1.ok and r2 and r2.ok and expected_model and (r1.served_model or r2.served_model):
        keeps_model = bool(r1.served_model == expected_model and r2.served_model == expected_model)
    else:
        keeps_model = None
    keeps_effort = (
        bool((r1.effort_served in (None, effort)) and r2.effort_served == effort)
        if (effort and r1.ok and r2 and r2.ok and (r1.effort_served or r2.effort_served))
        else None
    )
    entry = {
        "cli": adapter.name,
        "version": version,
        "tested_at_ms": now_ms(),
        "steer_mode": adapter_steer_mode(adapter),
        "steer_mode_source": "adapter_metadata",
        "live_steer_tested": False,
        "turn1_ok": bool(r1.ok),
        "id_captured": bool(sid),
        "resume_same_id": same_id,
        "resume_keeps_memory": bool(r2 and r2.ok and "7731" in (r2.text or "")),
        "keeps_model": keeps_model,
        "keeps_effort": keeps_effort,
        "turn1_model": r1.served_model,
        "turn1_model_proof": r1.proof,
        "turn2_model": r2.served_model if r2 else None,
        "turn2_model_proof": r2.proof if r2 else "untested",
        "model_proven": bool(r1.ok and r1.proof == "reported" and r2 and r2.ok and r2.proof == "reported"),
        "effort_proven": (
            bool(r1.ok and r2 and r2.ok and r1.effort_served == effort and r2.effort_served == effort)
            if effort else None
        ),
        "quota_observed": bool(r1.rate_limits or (r2 and r2.rate_limits)),
        "auth_expiry_observed": bool(
            r1.credential_expires_at_ms is not None or (r2 and r2.credential_expires_at_ms is not None)
        ),
        "child_dies_on_stop": child_dies,
    }
    passed = bool(
        entry["turn1_ok"] and entry["id_captured"] and entry["resume_keeps_memory"]
        and entry["child_dies_on_stop"] and same_id
        and (entry["keeps_model"] is not False) and (entry["keeps_effort"] is not False)
    )
    store_data = load_capabilities(out_path)
    store_data.setdefault("clis", {})[f"{adapter.name}@{version}"] = entry
    dest = capabilities_path(out_path)
    atomic_write_text(dest, json.dumps(store_data, indent=2) + "\n")
    return {
        "ok": passed, "dry_run": False, "path": str(dest), "capability": entry,
        "summary": f"canary {adapter.name}@{version}: ok={passed} id={entry['id_captured']} mem={entry['resume_keeps_memory']} child_stop={child_dies}",
    }

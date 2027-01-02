"""Read-only loopback phone/web cockpit server (mode=ro SQLite, strict Host/CSP)."""

from __future__ import annotations

import html
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from summon_core.capacity import (
    count_eligible_accounts,
    failure_hotspots,
    inspect_account_model_state,
    probe_machine,
)
from summon_core.contract import cockpit_lines, open_store, task_status_record
from summon_core.store import now_ms

_HOST_AUTH_RE = re.compile(r"^(?:\[[0-9a-f:]+\]|[a-z0-9.-]+)(?::\d{1,5})?$")
_QUIET_STALL_MS = 5 * 60 * 1000
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_TASK_HTML_RE = re.compile(r"^/task/(\d+)$")
_TASK_JSON_RE = re.compile(r"^/task/(\d+)\.json$")
_PUBLIC_TASK_KEYS = (
    "id", "goal", "state", "phase", "age_s", "tool", "child_alive",
    "cli", "model", "served", "effort", "steer_mode", "head",
    "dirty_files", "unread_mail", "due", "date_moves", "eligible_accounts", "why",
)


def _read_snapshot(state_root: Path, *, show_conversations: bool = False) -> dict[str, Any]:
    db_file = state_root / "summon.db"
    mach = probe_machine(state_root)
    mem = mach.get("memory") or {}
    if not db_file.exists():
        return {
            "schema": "summon.v2",
            "conversations_enabled": bool(show_conversations),
            "lines": [
                "DECISIONS  0 required",
                "AT RISK    0 failed",
                "UNREAD     0/10 · oldest 0 min",
                "CLAIMS     0 STALE · 0 valid",
                "CAPACITY   store not initialized yet",
            ],
            "signals": {
                "last_event_age_s": None, "quiet_stalls": 0, "stuck_queue": 0,
                "review_backlog": 0, "merge_queue": 0, "done_15m": 0,
                "open_breakers": 0, "accounts": [],
            },
            "resources": {
                "os": mach.get("os"), "cpus": mach.get("cpus"),
                "ram_free_mb": mem.get("free_mb"), "ram_total_mb": mem.get("total_mb"),
                "pids_headroom": mem.get("pids_headroom"),
                "sqlite_version": None, "wal_reset_safe": None,
            },
            "tasks": [],
            "hotspots": [],
            "holds": [],
        }
    ts = now_ms()
    with open_store(state_root, read_only=True) as store:
        lines = cockpit_lines(store, include_details=bool(show_conversations))
        last_ev = store.query_one("SELECT MAX(at) AS m FROM event")
        last_age_s = max(0, (ts - int(last_ev["m"])) // 1000) if (last_ev and last_ev["m"]) else None
        stalls = store.query_one(
            """SELECT COUNT(*) AS c FROM attempt a JOIN task t ON t.id = a.task
               WHERE t.state = 'running' AND a.ended IS NULL AND COALESCE(a.last_event_at, a.started) < ?""",
            (ts - _QUIET_STALL_MS,),
        )
        queued_rows = store.query("SELECT id, spec_json, due, state FROM task WHERE state = 'queued'")
        stuck = 0
        for q in queued_rows:
            if count_eligible_accounts(store, {"state": q["state"], "spec": json.loads(q["spec_json"]), "due": q["due"], "after": []}) == 0:
                stuck += 1
        rev_bl = store.query_one("SELECT COUNT(*) AS c FROM task WHERE state IN ('ready','unverified')")
        done_15m = store.query_one(
            "SELECT COUNT(*) AS c FROM attempt WHERE ended IS NOT NULL AND ended >= ? AND error IS NULL",
            (ts - 15 * 60_000,),
        )
        breakers = store.query_one(
            "SELECT COUNT(*) AS c FROM hold WHERE kind = 'cooldown' AND active = 1 AND (until_ms IS NULL OR until_ms > ?)",
            (ts,),
        )
        accts = []
        for idx, a in enumerate(store.list_accounts(), start=1):
            mstate = inspect_account_model_state(a)
            accts.append({
                "alias": a["alias"] if show_conversations else f"acct-{idx}",
                "cli": a["cli"],
                "auth": a["auth"],
                "slots": int(a.get("slots") or 1),
                "expiry": int(a["auth_expires_ms"]) if a.get("auth_expires_ms") else "unknown",
                "quota_resets_ms": [int(w["reset_at_ms"]) for w in a["quota"] if w.get("reset_at_ms")],
                "quota": [
                    {
                        "kind": w.get("kind"),
                        "remaining_pct": w.get("remaining_pct"),
                        "reset_at_ms": int(w["reset_at_ms"]) if w.get("reset_at_ms") else None,
                    }
                    for w in a["quota"]
                ],
                "model_warnings": mstate["model_warnings"],
            })
        task_rows = store.query(
            """SELECT * FROM task
               ORDER BY CASE state
                 WHEN 'running' THEN 0 WHEN 'held' THEN 1 WHEN 'unknown' THEN 2
                 WHEN 'failed' THEN 3 WHEN 'ready' THEN 4 WHEN 'unverified' THEN 5
                 WHEN 'queued' THEN 6 WHEN 'done' THEN 7 ELSE 8 END, id DESC LIMIT 100"""
        )
        tasks_out = []
        _SAFE_WHY_PREFIXES = (
            "check failed", "no --check", "blocked_on", "MANUAL_REQUIRED",
            "gate receipt", "merged into", "cleanup_unverified", "containment_unavailable",
            "cancelled", "interrupted",
        )
        _ERR_TOK_RE = re.compile(r"^[a-z0-9_.-]{1,40}$")
        for r in task_rows:
            rec = task_status_record(store, r)
            if not show_conversations:
                spec = json.loads(r["spec_json"]) if r["spec_json"] else {}
                rec["goal"] = str(spec.get("title") or f"task t-{int(r['id'])}")[:64]
                raw_why = str(rec.get("why") or "")
                att_e = store.query_one("SELECT error FROM attempt WHERE task = ? ORDER BY id DESC LIMIT 1", (int(r["id"]),))
                err_tok = str(att_e["error"] or "") if att_e else ""
                if err_tok and _ERR_TOK_RE.fullmatch(err_tok):
                    rec["why"] = err_tok
                elif raw_why.startswith(_SAFE_WHY_PREFIXES):
                    rec["why"] = raw_why.split(":", 1)[0][:40]
                else:
                    rec.pop("why", None)
                rec = {k: rec[k] for k in _PUBLIC_TASK_KEYS if k in rec}
            tasks_out.append(rec)
        try:
            hotspots = failure_hotspots(store, window_min=60, limit=5)
            if not show_conversations:
                hotspots = [{**h, "error_sig": ""} for h in hotspots]
        except Exception:
            hotspots = []
        hold_rows = store.query(
            "SELECT id, kind, target, reason, until_ms FROM hold WHERE active = 1 AND (until_ms IS NULL OR until_ms > ?) ORDER BY id DESC LIMIT 20",
            (ts,),
        )
        holds = [
            dict(h) if show_conversations else {"id": int(h["id"]), "kind": str(h["kind"]), "until_ms": h["until_ms"]}
            for h in hold_rows
        ]
        return {
            "schema": "summon.v2",
            "conversations_enabled": bool(show_conversations),
            "lines": lines,
            "signals": {
                "last_event_age_s": last_age_s,
                "quiet_stalls": int((stalls["c"] if stalls else 0) or 0),
                "stuck_queue": stuck,
                "review_backlog": int((rev_bl["c"] if rev_bl else 0) or 0),
                "merge_queue": int((rev_bl["c"] if rev_bl else 0) or 0),
                "done_15m": int((done_15m["c"] if done_15m else 0) or 0),
                "open_breakers": int((breakers["c"] if breakers else 0) or 0),
                "accounts": accts,
            },
            "resources": {
                "os": mach.get("os"), "cpus": mach.get("cpus"),
                "ram_free_mb": mem.get("free_mb"), "ram_total_mb": mem.get("total_mb"),
                "pids_headroom": mem.get("pids_headroom"),
                "sqlite_version": store.sqlite_version, "wal_reset_safe": store.wal_reset_safe,
            },
            "tasks": tasks_out,
            "hotspots": hotspots,
            "holds": holds,
        }


def _read_task_conversation(state_root: Path, task_id: int) -> dict[str, Any] | None:
    db_file = state_root / "summon.db"
    if not db_file.exists():
        return None
    with open_store(state_root, read_only=True) as store:
        row = store.query_one("SELECT * FROM task WHERE id = ?", (int(task_id),))
        if not row:
            return None
        spec = json.loads(row["spec_json"]) if row["spec_json"] else {}
        rec = task_status_record(store, row)
        dialogue = store.list_dialogue(int(task_id), limit=200)
        return {
            "id": f"t-{int(task_id)}",
            "task": int(task_id),
            "title": str(spec.get("title") or rec.get("goal") or f"task t-{int(task_id)}")[:80],
            "state": str(row["state"]),
            "phase": rec.get("phase"),
            "cli": rec.get("cli"),
            "account": rec.get("account"),
            "model": rec.get("served") or rec.get("model"),
            "dialogue": dialogue,
        }


def _page_css() -> str:
    return (
        "body{font:14px/1.5 ui-monospace,monospace;background:#0f172a;color:#e2e8f0;padding:18px;max-width:1040px;margin:auto}"
        "h1{font-size:16px;color:#93c5fd;margin:0 0 12px}h2{font-size:13px;color:#93c5fd;margin:18px 0 8px;text-transform:uppercase;letter-spacing:.04em}"
        "a{color:#7dd3fc;text-decoration:none}a:hover{text-decoration:underline}"
        "pre{background:#1e293b;padding:8px 10px;border-radius:8px;white-space:pre-wrap;margin:6px 0;font-size:13px}"
        ".grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:10px 0}"
        ".card{background:#1e293b;padding:8px 10px;border-radius:8px;display:flex;flex-direction:column;font-size:12px;color:#94a3b8}"
        ".card b{color:#f8fafc;font-size:15px;margin-top:2px}"
        "table{width:100%;border-collapse:collapse;background:#1e293b;border-radius:8px;overflow:hidden;font-size:12px}"
        "th,td{padding:6px 8px;text-align:left;border-bottom:1px solid #334155;vertical-align:top}th{color:#94a3b8;font-weight:600}"
        ".bar{background:#334155;height:8px;border-radius:4px;overflow:hidden;margin:6px 0}.fill{background:#38bdf8;height:100%}"
        ".msg{background:#1e293b;padding:10px 12px;border-radius:8px;margin:8px 0;border-left:3px solid #64748b}"
        ".msg.user{border-left-color:#38bdf8}.msg.operator{border-left-color:#f59e0b}.msg.assistant{border-left-color:#34d399}"
        ".role{font-size:11px;color:#94a3b8;text-transform:uppercase;margin-bottom:4px}.txt{white-space:pre-wrap;word-break:break-word}"
        ".note{color:#94a3b8;font-size:12px;margin-top:14px}"
    )


def _render_html(snap: dict[str, Any]) -> bytes:
    esc = html.escape
    sig = snap["signals"]
    res = snap.get("resources") or {}
    conv_on = bool(snap.get("conversations_enabled"))
    age_s = "n/a" if sig["last_event_age_s"] is None else f"{sig['last_event_age_s']}s ago"
    strip = (
        f"<div class='grid'>"
        f"<div class='card'><span>Last event</span><b>{esc(age_s)}</b></div>"
        f"<div class='card'><span>Quiet stalls</span><b>{sig['quiet_stalls']}</b></div>"
        f"<div class='card'><span>Stuck queue</span><b>{sig['stuck_queue']}</b></div>"
        f"<div class='card'><span>Review/merge</span><b>{sig['review_backlog']}</b></div>"
        f"<div class='card'><span>Done 15m</span><b>{sig['done_15m']}</b></div>"
        f"<div class='card'><span>Breakers</span><b>{sig['open_breakers']}</b></div>"
        f"</div>"
    )
    rf, rt = res.get("ram_free_mb"), res.get("ram_total_mb")
    used_pct = int(round(((rt - rf) / rt) * 100)) if (isinstance(rf, (int, float)) and isinstance(rt, (int, float)) and rt > 0) else 0
    ram_txt = f"{rf}MB free / {rt}MB total ({used_pct}% used)" if (rf is not None and rt is not None) else "RAM unknown"
    pids_txt = f" · PIDs headroom {res['pids_headroom']}" if res.get("pids_headroom") is not None else ""
    res_block = (
        f"<h2>Resources</h2><div class='card'><span>{esc(str(res.get('os') or 'os?'))} · "
        f"{esc(str(res.get('cpus') or '?'))} CPU · SQLite {esc(str(res.get('sqlite_version') or '?'))}"
        f"{esc(pids_txt)}</span><b>{esc(ram_txt)}</b>"
        f"<div class='bar'><div class='fill' style='width:{min(100, max(0, used_pct))}%'></div></div></div>"
    )
    acct_rows = []
    for a in sig.get("accounts") or []:
        q_txt = ", ".join(
            f"{w.get('kind')}:{w.get('remaining_pct')}%" if w.get("remaining_pct") is not None else str(w.get("kind") or "q")
            for w in (a.get("quota") or [])
        ) or "n/a"
        warn_txt = "; ".join(str(w) for w in (a.get("model_warnings") or []))
        acct_rows.append(
            f"<tr><td>{esc(str(a.get('alias')))}</td><td>{esc(str(a.get('cli')))}</td>"
            f"<td>{esc(str(a.get('auth')))}</td><td>{esc(str(a.get('slots', '-')))}</td>"
            f"<td>{esc(q_txt)}</td><td>{esc(warn_txt)}</td></tr>"
        )
    acct_html = (
        "<h2>Accounts</h2><table><tr><th>Alias</th><th>CLI</th><th>Auth</th><th>Slots</th><th>Quota</th><th>Warnings</th></tr>"
        + ("".join(acct_rows) if acct_rows else "<tr><td colspan='6'>no accounts registered</td></tr>")
        + "</table>"
    )
    task_rows = []
    for t in snap.get("tasks") or []:
        tid_s = str(t.get("id") or "")
        tid_num = tid_s.removeprefix("t-")
        id_cell = f"<a href='/task/{esc(tid_num)}'>{esc(tid_s)}</a>" if (conv_on and tid_num.isdigit()) else esc(tid_s)
        who = "/".join(str(x) for x in (t.get("cli"), t.get("account"), t.get("served") or t.get("model")) if x) or "-"
        alive_txt = "-" if "child_alive" not in t else ("yes" if t["child_alive"] else "no")
        age_txt = f"{t['age_s']}s" if "age_s" in t else "-"
        du_txt = f"d={t.get('dirty_files', 0)} m={t.get('unread_mail', 0)}"
        task_rows.append(
            f"<tr><td>{id_cell}</td><td>{esc(str(t.get('goal') or ''))}</td>"
            f"<td>{esc(str(t.get('state') or ''))}/{esc(str(t.get('phase') or ''))}</td>"
            f"<td>{esc(str(t.get('tool') or '-'))}</td><td>{esc(age_txt)}</td><td>{esc(alive_txt)}</td>"
            f"<td>{esc(who)}</td><td>{esc(du_txt)}</td><td>{esc(str(t.get('why') or ''))}</td></tr>"
        )
    tasks_html = (
        "<h2>Agents &amp; Tasks</h2><table><tr><th>ID</th><th>Title</th><th>State/Phase</th>"
        "<th>Tool</th><th>Age</th><th>Alive</th><th>CLI/Acct/Model</th><th>Dirty/Mail</th><th>Why</th></tr>"
        + ("".join(task_rows) if task_rows else "<tr><td colspan='9'>no tasks yet</td></tr>")
        + "</table>"
    )
    hs_html = ""
    if snap.get("hotspots"):
        hs_rows = "".join(
            f"<tr><td>{esc(str(h.get('cli')))}</td><td>{esc(str(h.get('error_kind')))}</td>"
            f"<td>{esc(str(h.get('cnt')))}</td><td>{esc(str(h.get('error_sig') or ''))}</td></tr>"
            for h in snap["hotspots"]
        )
        hs_html = f"<h2>Hotspots (60m)</h2><table><tr><th>CLI</th><th>Error</th><th>Count</th><th>Signature</th></tr>{hs_rows}</table>"
    hold_html = ""
    if snap.get("holds"):
        h_rows = "".join(
            f"<tr><td>#{esc(str(h.get('id')))}</td><td>{esc(str(h.get('kind')))}</td>"
            f"<td>{esc(str(h.get('target')))}</td><td>{esc(str(h.get('reason') or ''))}</td></tr>"
            for h in snap["holds"]
        )
        hold_html = f"<h2>Active Holds</h2><table><tr><th>ID</th><th>Kind</th><th>Target</th><th>Reason</th></tr>{h_rows}</table>"
    rows = "\n".join(f"<pre>{esc(line)}</pre>" for line in snap["lines"])
    note = (
        "Read-only snapshot (auto-refresh 5s). Clean conversations enabled on loopback (tool noise stripped, secrets redacted)."
        if conv_on
        else "Read-only snapshot (auto-refresh 5s). No controls, tokens, prompts, or transcripts."
    )
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='refresh' content='5'>"
        "<title>Summon Status (Read-Only)</title>"
        f"<style>{_page_css()}</style></head>"
        f"<body><h1>Summon v4 Cockpit (read-only)</h1>{strip}{res_block}{acct_html}{tasks_html}{hs_html}{hold_html}"
        f"<h2>Summary</h2>{rows}<div class='note'>{esc(note)}</div></body></html>"
    )
    return body.encode("utf-8")


def _render_conversation_html(conv: dict[str, Any]) -> bytes:
    esc = html.escape
    refresh = "<meta http-equiv='refresh' content='5'>" if conv.get("state") == "running" else ""
    msgs = []
    for m in conv.get("dialogue") or []:
        role = str(m.get("role") or "assistant")
        if role not in ("user", "operator", "assistant"):
            role = "assistant"
        msgs.append(f"<div class='msg {role}'><div class='role'>{esc(role)}</div><div class='txt'>{esc(str(m.get('text') or ''))}</div></div>")
    body_msgs = "".join(msgs) if msgs else "<div class='note'>No clean conversation entries recorded yet.</div>"
    meta = " · ".join(str(x) for x in (conv.get("state"), conv.get("phase"), conv.get("cli"), conv.get("account"), conv.get("model")) if x)
    doc = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>{refresh}"
        f"<title>{esc(str(conv['id']))} Conversation</title><style>{_page_css()}</style></head>"
        f"<body><a href='/'>&larr; Cockpit</a><h1>{esc(str(conv['id']))}: {esc(str(conv['title']))}</h1>"
        f"<div class='note'>{esc(meta)}</div>{body_msgs}"
        "<div class='note'>Tool calls and terminal noise omitted; secrets best-effort redacted.</div></body></html>"
    )
    return doc.encode("utf-8")


def _parse_host_ok(raw_hosts: list[str], allowed_hosts: set[str], listener_port: int) -> bool:
    if len(raw_hosts) != 1:
        return False
    raw = raw_hosts[0].strip().lower()
    if not raw or not _HOST_AUTH_RE.fullmatch(raw):
        return False
    if raw.startswith("["):
        h, _, rest = raw.partition("]")
        hostname = h + "]"
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
            if int(rest[1:]) != listener_port:
                return False
    elif ":" in raw:
        hostname, _, port_s = raw.rpartition(":")
        if not port_s.isdigit() or int(port_s) != listener_port:
            return False
    else:
        hostname = raw
    return hostname in allowed_hosts


def build_server(
    state_root: Path, host: str = "127.0.0.1", port: int = 8787, *,
    show_conversations: bool = False,
) -> ThreadingHTTPServer:
    if show_conversations and host.strip().lower() not in _LOOPBACK_HOSTS:
        raise ValueError("show_conversations requires loopback bind address")
    allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]", host.lower()}
    if ":" in host and not host.startswith("["):
        allowed_hosts.add(f"[{host.lower()}]")

    class Handler(BaseHTTPRequestHandler):
        timeout = 5.0

        def _send(self, code: int, body: bytes, ctype: str, *, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _host_ok(self) -> bool:
            raw_hosts = self.headers.get_all("Host") or []
            bound_port = int(self.server.server_address[1])
            return _parse_host_ok(raw_hosts, allowed_hosts, bound_port)

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                self._send(403, b"forbidden host\n", "text/plain; charset=utf-8")
                return
            route = self.path.split("?", 1)[0]
            if route == "/status.json":
                snap = _read_snapshot(state_root, show_conversations=show_conversations)
                self._send(200, json.dumps(snap).encode("utf-8"), "application/json; charset=utf-8")
                return
            if route in ("/", "/index.html"):
                snap = _read_snapshot(state_root, show_conversations=show_conversations)
                self._send(200, _render_html(snap), "text/html; charset=utf-8")
                return
            if show_conversations:
                mj = _TASK_JSON_RE.fullmatch(route)
                if mj:
                    conv = _read_task_conversation(state_root, int(mj.group(1)))
                    if conv is None:
                        self._send(404, b"not found\n", "text/plain; charset=utf-8")
                    else:
                        self._send(200, json.dumps(conv).encode("utf-8"), "application/json; charset=utf-8")
                    return
                mh = _TASK_HTML_RE.fullmatch(route)
                if mh:
                    conv = _read_task_conversation(state_root, int(mh.group(1)))
                    if conv is None:
                        self._send(404, b"not found\n", "text/plain; charset=utf-8")
                    else:
                        self._send(200, _render_conversation_html(conv), "text/html; charset=utf-8")
                    return
            self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            if code == 501:
                self._send(405, b"read-only server\n", "text/plain; charset=utf-8",
                           extra_headers={"Allow": "GET, HEAD"})
                return
            super().send_error(code, message, explain)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, int(port)), Handler)


def serve_readonly(
    state_root: Path, host: str = "127.0.0.1", port: int = 8787, *,
    show_conversations: bool = False,
) -> None:
    if host in ("0.0.0.0", "::"):
        print("Warning: binding read-only status to all interfaces.")
    srv = build_server(state_root, host, port, show_conversations=show_conversations)
    print(f"Summon read-only status: http://{host}:{srv.server_address[1]}/ (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

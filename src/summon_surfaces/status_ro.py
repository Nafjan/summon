"""Read-only loopback phone/web cockpit server (mode=ro SQLite, strict Host/CSP, zero log access)."""

from __future__ import annotations

import html
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from summon_core.capacity import count_eligible_accounts
from summon_core.contract import cockpit_lines, open_store
from summon_core.store import now_ms

_HOST_AUTH_RE = re.compile(r"^(?:\[[0-9a-f:]+\]|[a-z0-9.-]+)(?::\d{1,5})?$")
_QUIET_STALL_MS = 5 * 60 * 1000


def _read_snapshot(state_root: Path) -> dict[str, Any]:
    db_file = state_root / "summon.db"
    if not db_file.exists():
        return {
            "schema": "summon.v2",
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
        }
    ts = now_ms()
    with open_store(state_root, read_only=True) as store:
        lines = cockpit_lines(store)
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
        accts = [
            {
                "alias": a["alias"],
                "cli": a["cli"],
                "auth": a["auth"],
                "expiry": int(a["auth_expires_ms"]) if a.get("auth_expires_ms") else "unknown",
                "quota_resets_ms": [int(w["reset_at_ms"]) for w in a["quota"] if w.get("reset_at_ms")],
            }
            for a in store.list_accounts()
        ]
        return {
            "schema": "summon.v2",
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
        }


def _render_html(snap: dict[str, Any]) -> bytes:
    rows = "\n".join(f"<pre>{html.escape(line)}</pre>" for line in snap["lines"])
    sig = snap["signals"]
    age_s = "n/a" if sig["last_event_age_s"] is None else f"{sig['last_event_age_s']}s ago"
    strip = (
        f"<div class='grid'>"
        f"<div class='card'><span>Last event</span><b>{html.escape(age_s)}</b></div>"
        f"<div class='card'><span>Quiet stalls</span><b>{sig['quiet_stalls']}</b></div>"
        f"<div class='card'><span>Stuck queue</span><b>{sig['stuck_queue']}</b></div>"
        f"<div class='card'><span>Review/merge</span><b>{sig['review_backlog']}</b></div>"
        f"<div class='card'><span>Done 15m</span><b>{sig['done_15m']}</b></div>"
        f"<div class='card'><span>Breakers</span><b>{sig['open_breakers']}</b></div>"
        f"</div>"
    )
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='refresh' content='5'>"
        "<title>Summon Status (Read-Only)</title>"
        "<style>body{font:15px/1.5 ui-monospace,monospace;background:#0f172a;color:#e2e8f0;padding:18px;max-width:720px;margin:auto}"
        "h1{font-size:16px;color:#93c5fd;margin:0 0 12px}pre{background:#1e293b;padding:10px 12px;border-radius:8px;white-space:pre-wrap;margin:8px 0}"
        ".grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:10px 0}"
        ".card{background:#1e293b;padding:8px 10px;border-radius:8px;display:flex;flex-direction:column;font-size:12px;color:#94a3b8}"
        ".card b{color:#f8fafc;font-size:15px;margin-top:2px}.note{color:#94a3b8;font-size:12px;margin-top:14px}</style></head>"
        f"<body><h1>Summon v4 Cockpit (read-only)</h1>{strip}{rows}"
        "<div class='note'>Read-only snapshot (auto-refresh 5s). No controls, tokens, prompts, or transcripts.</div></body></html>"
    )
    return body.encode("utf-8")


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


def build_server(state_root: Path, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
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
                snap = _read_snapshot(state_root)
                self._send(200, json.dumps(snap).encode("utf-8"), "application/json; charset=utf-8")
            elif route in ("/", "/index.html"):
                self._send(200, _render_html(_read_snapshot(state_root)), "text/html; charset=utf-8")
            else:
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


def serve_readonly(state_root: Path, host: str = "127.0.0.1", port: int = 8787) -> None:
    if host in ("0.0.0.0", "::"):
        print("Warning: binding read-only status to all interfaces.")
    srv = build_server(state_root, host, port)
    print(f"Summon read-only status: http://{host}:{srv.server_address[1]}/ (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

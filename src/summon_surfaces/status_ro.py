"""Read-only loopback phone/web cockpit server (zero mutating routes)."""

from __future__ import annotations

import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from summon_core.contract import cockpit_lines, open_store


def _render_html(lines: list[str]) -> bytes:
    rows = "\n".join(f"<pre>{html.escape(line)}</pre>" for line in lines)
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Summon Status (Read-Only)</title>"
        "<style>body{font:15px/1.5 ui-monospace,monospace;background:#0f172a;color:#e2e8f0;padding:18px;max-width:680px;margin:auto}"
        "h1{font-size:16px;color:#93c5fd;margin:0 0 12px}pre{background:#1e293b;padding:10px 12px;border-radius:8px;white-space:pre-wrap;margin:8px 0}"
        ".note{color:#94a3b8;font-size:12px;margin-top:14px}</style></head>"
        f"<body><h1>Summon v4 Cockpit (read-only)</h1>{rows}"
        "<div class='note'>Read-only snapshot. No execution controls, tokens, or transcripts.</div></body></html>"
    )
    return body.encode("utf-8")


def build_server(state_root: Path, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
    """Create a strictly GET/HEAD-only HTTP server over the SQLite cockpit view."""
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            with open_store(state_root) as store:
                lines = cockpit_lines(store)
            if self.path.startswith("/status.json"):
                self._send(200, json.dumps({"schema": "summon.v2", "lines": lines}).encode("utf-8"),
                           "application/json; charset=utf-8")
            elif self.path in ("/", "/index.html"):
                self._send(200, _render_html(lines), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def handle_one_request(self) -> None:
            super().handle_one_request()

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            if code == 501:
                self._send(405, b"read-only server\n", "text/plain; charset=utf-8")
                return
            super().send_error(code, message, explain)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, int(port)), Handler)


def serve_readonly(state_root: Path, host: str = "127.0.0.1", port: int = 8787) -> None:
    srv = build_server(state_root, host, port)
    print(f"Summon read-only status: http://{host}:{srv.server_address[1]}/ (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

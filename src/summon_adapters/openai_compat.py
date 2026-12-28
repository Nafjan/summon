"""OpenAI-compatible HTTP adapter (Ollama, LM Studio, OpenRouter, ModelArk, vLLM).

Runs inside a tiny stdlib subprocess so it automatically inherits Summon's timeout,
liveness clock, and Job Object/pgroup containment. Default-denies paid remote APIs
unless `policy.allow_payg=True`.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from summon_adapters.base import (
    AuthStatus,
    ParsedTurn,
    QuotaWindow,
    TurnCommand,
    TurnRequest,
    canonical_vendor,
    truncate_summary,
    validate_selector,
)

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_local_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in _LOCAL_HOSTS


class OpenAICompatAdapter:
    name = "openai-compat"
    supports_read_only = True  # text-only: zero filesystem/tool access
    isolation_level = "verified"
    home_env_var = None
    steer_mode = "none"

    def build_command(self, req: TurnRequest) -> TurnCommand:
        base_url = str(req.policy.get("base_url") or os.environ.get("SUMMON_OAI_BASE_URL") or "http://127.0.0.1:11434/v1").rstrip("/")
        is_local = _is_local_url(base_url)
        if not is_local and req.policy.get("allow_payg") is not True:
            raise ValueError(f"remote openai-compat endpoint {base_url!r} requires explicit policy.allow_payg=True")
        model = validate_selector(req.model or req.policy.get("model"), "model")
        if not model:
            raise ValueError("openai-compat requires an explicit --model")
        key_env = str(req.policy.get("api_key_env") or "OPENAI_API_KEY") if not is_local else ""
        payload = json.dumps({"base_url": base_url, "model": model, "key_env": key_env, "prompt": req.prompt})
        return TurnCommand(argv=[sys.executable, "-m", "summon_adapters.openai_compat"], stdin_text=payload)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        try:
            data = json.loads(stdout.strip())
        except ValueError:
            raw = stdout.strip() or stderr.strip()
            return ParsedTurn(ok=False, text=raw, summary=truncate_summary(raw), error_kind="provider_error")
        if data.get("error"):
            err = str(data["error"])
            low = err.lower()
            kind = "auth_expired" if ("401" in low or "auth" in low) else ("rate_limited" if "429" in low else "provider_error")
            return ParsedTurn(ok=False, text=err, summary=truncate_summary(err), error_kind=kind)
        text = str(data.get("text") or "")
        model = data.get("model")
        return ParsedTurn(
            ok=exit_code == 0, text=text, summary=truncate_summary(text),
            served_model=str(model) if model else None,
            served_vendor=canonical_vendor(str(model)) if model else None,
            proof="reported" if model else "absent",
            usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        return AuthStatus("unknown", "endpoint-dependent")

    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]:
        return []


def _worker_main() -> int:
    req = json.loads(sys.stdin.read())
    url = f"{req['base_url']}/chat/completions"
    body = json.dumps({"model": req["model"], "messages": [{"role": "user", "content": req["prompt"]}]}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    key_env = req.get("key_env") or ""
    api_key = os.environ.get(key_env) if key_env else None
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    http_req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(http_req, timeout=120) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        out = {"text": msg, "model": raw.get("model"), "usage": raw.get("usage") or {}}
        sys.stdout.write(json.dumps(out))
        return 0
    except urllib.error.HTTPError as exc:
        sys.stdout.write(json.dumps({"error": f"HTTP {exc.code}: {exc.reason}"}))
        return 1
    except Exception as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(_worker_main())

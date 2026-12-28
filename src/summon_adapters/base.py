"""Shared adapter protocol, dataclasses, selector validation, stream events, and vendor map."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

SELECTOR_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}$")


@dataclass
class TurnRequest:
    prompt: str
    cwd: str
    permission: str = "read-only"  # "read-only" | "write" | "full"
    model: str | None = None
    effort: str | None = None
    account_alias: str = "default"
    account_home: str | None = None
    policy: dict[str, Any] = field(default_factory=dict)
    resume_ref: str | None = None
    resumable: bool = False
    live_steer: bool = False


@dataclass
class TurnCommand:
    argv: list[str]
    env: dict[str, str | None] = field(default_factory=dict)
    stdin_text: str | None = None
    keep_stdin_open: bool = False
    transport: str = "cli"  # "cli" | "codex_app_server"


@dataclass
class QuotaWindow:
    kind: str  # "5h" | "weekly" | "credits" | "unknown"
    remaining_pct: float | None
    reset_at_ms: int | None = None
    source: str = "unknown"
    observed_at_ms: int = 0
    burn_pct_per_hour: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "remaining_pct": self.remaining_pct,
            "reset_at_ms": self.reset_at_ms,
            "source": self.source,
            "observed_at_ms": self.observed_at_ms,
            "burn_pct_per_hour": self.burn_pct_per_hour,
        }


@dataclass
class StreamEvent:
    kind: str = "other"  # init|thinking|tool_start|tool_end|text|result|rate_limit|error|control_ack|other
    session_id: str | None = None
    model: str | None = None
    effort: str | None = None
    tool_name: str | None = None
    text: str | None = None
    is_error: bool = False
    error_kind: str | None = None
    subtype: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    rate_limits: list[QuotaWindow] = field(default_factory=list)
    credential_expires_at_ms: int | None = None


@dataclass
class ParsedTurn:
    ok: bool
    text: str
    summary: str
    served_model: str | None = None
    served_vendor: str | None = None
    proof: str = "absent"  # "reported" | "inferred" | "absent"
    error_kind: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    effort_served: str | None = None
    rate_limits: list[QuotaWindow] = field(default_factory=list)
    credential_expires_at_ms: int | None = None


@dataclass
class AuthStatus:
    status: str  # "authenticated" | "expired" | "unauthenticated" | "unknown"
    detail: str = ""
    expires_at_ms: int | None = None


def validate_selector(value: str | None, label: str = "model") -> str | None:
    """Validate model/effort tokens strictly to prevent .CMD shell metacharacter injection."""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if not SELECTOR_RE.fullmatch(s):
        raise ValueError(f"invalid {label} selector {value!r}")
    return s


def validate_resume_ref(raw: str | None) -> str | None:
    """Refuse empty/whitespace session IDs so CLIs never silently open a brand-new session."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("resume_ref must be a non-empty session id")
    return validate_selector(raw, "resume_ref")


def parse_iso_ms(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def parse_epoch_or_iso_ms(raw: Any) -> int | None:
    if isinstance(raw, (int, float)):
        return int(raw * 1000) if raw < 10_000_000_000 else int(raw)
    if isinstance(raw, str):
        return parse_iso_ms(raw)
    return None


def canonical_vendor(model_id: str | None) -> str | None:
    """Map known model families to their true vendor (returns None when unknown)."""
    if not model_id:
        return None
    leaf = model_id.strip().lower().rsplit("/", 1)[-1]
    if not leaf:
        return None
    tokens = set(re.split(r"[^a-z0-9]+", leaf))
    if tokens & {"claude", "opus", "sonnet", "haiku", "fable"}:
        return "anthropic"
    if (tokens & {"gpt", "codex", "astra", "luna", "terra", "chatgpt", "o1", "o3", "o4"}) or re.search(r"(^|-)sol($|-|\d)", leaf):
        return "openai"
    if (tokens & {"gemini", "helium", "carbon", "hydrogen", "argon"}) or re.search(r"(^|-)neon($|-|\d)", leaf):
        return "google"
    if "deepseek" in tokens:
        return "deepseek"
    if tokens & {"glm", "chatglm"}:
        return "zhipu"
    if tokens & {"kimi", "moonshot"}:
        return "moonshot"
    if "qwen" in tokens or re.search(r"(^|[^a-z])qwen\d", leaf):
        return "alibaba"
    if "llama" in tokens or re.search(r"(^|[^a-z])llama\d", leaf):
        return "meta"
    if "mistral" in tokens or "mixtral" in tokens:
        return "mistral"
    return None


def truncate_summary(text: str, limit: int = 300) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def adapter_steer_mode(adapter: Any) -> str:
    return str(getattr(adapter, "steer_mode", "none") or "none")


def adapter_parse_event(adapter: Any, line: str) -> StreamEvent | None:
    fn = getattr(adapter, "parse_event", None)
    return fn(line) if callable(fn) else None


def adapter_steer_input(adapter: Any, text: str) -> str | None:
    fn = getattr(adapter, "format_steer_input", None)
    return fn(text) if callable(fn) else None


def adapter_interrupt_input(adapter: Any, req_id: str) -> str | None:
    fn = getattr(adapter, "format_interrupt_input", None)
    return fn(req_id) if callable(fn) else None


@runtime_checkable
class Adapter(Protocol):
    name: str
    supports_read_only: bool
    isolation_level: str  # "verified" | "experimental" | "single_account"
    home_env_var: str | None

    def build_command(self, req: TurnRequest) -> TurnCommand: ...
    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn: ...
    def probe_auth(self, account_home: str | None = None) -> AuthStatus: ...
    def probe_quota(self, account_home: str | None = None) -> list[QuotaWindow]: ...

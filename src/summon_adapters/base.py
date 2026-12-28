"""Shared adapter protocol, dataclasses, selector validation, and canonical vendor map."""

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


@dataclass
class TurnCommand:
    argv: list[str]
    env: dict[str, str | None] = field(default_factory=dict)
    stdin_text: str | None = None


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


@dataclass
class AuthStatus:
    status: str  # "authenticated" | "expired" | "unauthenticated" | "unknown"
    detail: str = ""
    expires_at_ms: int | None = None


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


def validate_selector(value: str | None, label: str = "model") -> str | None:
    """Validate model/effort tokens strictly to prevent .CMD shell metacharacter injection."""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if not SELECTOR_RE.fullmatch(s):
        raise ValueError(f"invalid {label} selector {value!r}")
    return s


def parse_iso_ms(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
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

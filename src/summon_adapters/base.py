"""Shared adapter protocol, dataclasses, and canonical served-vendor mapping."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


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
    env: dict[str, str] = field(default_factory=dict)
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


def canonical_vendor(model_id: str | None) -> str | None:
    """Map a model ID (even behind a router/proxy prefix) to its true model vendor."""
    if not model_id:
        return None
    raw = model_id.strip().lower()
    if not raw:
        return None
    # Strip routing prefixes like "openrouter/anthropic/claude-..." or "coding-plan/deepseek-..."
    leaf = raw.rsplit("/", 1)[-1]
    if any(k in leaf for k in ("claude", "opus", "sonnet", "haiku", "fable")):
        return "anthropic"
    if any(k in leaf for k in ("gpt", "codex", "astra", "sol", "luna", "terra")) or leaf.startswith(("o1", "o3", "o4")):
        return "openai"
    if any(k in leaf for k in ("gemini", "helium", "neon", "carbon", "hydrogen", "argon")):
        return "google"
    if "deepseek" in leaf:
        return "deepseek"
    if "glm" in leaf or "chatglm" in leaf:
        return "zhipu"
    if "kimi" in leaf or "moonshot" in leaf:
        return "moonshot"
    if "qwen" in leaf:
        return "alibaba"
    if "llama" in leaf:
        return "meta"
    return raw.split("/", 1)[0] if "/" in raw else None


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

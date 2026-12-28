from __future__ import annotations

import json

import pytest

from summon_adapters import get_adapter, list_adapters, register_adapter
from summon_adapters.base import AuthStatus, ParsedTurn, TurnCommand, TurnRequest, canonical_vendor
from summon_adapters.codex import _parse_rate_limits


def test_builtin_four_adapters_present() -> None:
    names = {a["name"] for a in list_adapters()}
    assert {"claude", "codex", "agy", "opencode"}.issubset(names)


def test_claude_adapter_stdin_provenance_and_auth_expiry() -> None:
    ad = get_adapter("claude")
    cmd = ad.build_command(TurnRequest(prompt="secret prompt", cwd=".", permission="read-only", account_home="C:/c1"))
    assert "secret prompt" not in " ".join(cmd.argv)
    assert cmd.stdin_text == "secret prompt"
    assert cmd.env["CLAUDE_CONFIG_DIR"] == "C:/c1"

    ok_json = json.dumps({
        "result": "done",
        "is_error": False,
        "total_cost_usd": 0.42,
        "modelUsage": {"claude-opus-5-5": {"canonicalModel": "claude-opus-5-5", "outputTokens": 100}},
    })
    p = ad.parse_output(ok_json, "", 0)
    assert p.ok and p.proof == "reported" and p.served_vendor == "anthropic" and p.served_model == "claude-opus-5-5"

    err_json = json.dumps({"result": "Failed to authenticate: this login reached its time limit", "is_error": True})
    pe = ad.parse_output(err_json, "", 1)
    assert not pe.ok and pe.error_kind == "auth_expired"


def test_codex_dual_window_and_inferred_honesty() -> None:
    ad = get_adapter("codex")
    cmd = ad.build_command(TurnRequest(prompt="hello", cwd=".", permission="read-only", account_home="C:/x1"))
    assert cmd.argv[-1] == "-" and cmd.stdin_text == "hello"
    assert cmd.env["OPENAI_API_KEY"] is None

    # No model field in JSONL -> proof stays absent (never fabricated!)
    jsonl = "\n".join([
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}),
        json.dumps({"type": "turn.completed", "usage": {"total_tokens": 5}}),
    ])
    p = ad.parse_output(jsonl, "", 0)
    assert p.ok and p.proof == "absent" and p.served_model is None

    wins = _parse_rate_limits({
        "rateLimits": {
            "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 1900000000},
            "secondary": {"usedPercent": 25, "windowDurationMins": 10080, "resetsAt": 1900500000},
        }
    })
    assert len(wins) == 2
    assert wins[0].kind == "5h" and wins[0].remaining_pct == 60.0
    assert wins[1].kind == "weekly" and wins[1].remaining_pct == 75.0


def test_agy_served_vendor_and_honest_readonly_refusal() -> None:
    ad = get_adapter("agy")
    assert ad.supports_read_only is False
    with pytest.raises(ValueError, match="no enforced read-only"):
        ad.build_command(TurnRequest(prompt="hi", cwd=".", permission="read-only"))

    # If AGY serves Claude, vendor MUST be anthropic (not google)
    p_claude = ad.parse_output(json.dumps({"model": "claude-opus-5-5-high", "text": "PASS"}), "", 0)
    assert p_claude.served_vendor == "anthropic" and p_claude.proof == "reported"

    p_gem = ad.parse_output(json.dumps({"model": "gemini-4-neon-xhigh", "text": "PASS"}), "", 0)
    assert p_gem.served_vendor == "google"


def test_opencode_hardened_env_and_canonical_vendor() -> None:
    ad = get_adapter("opencode")
    cmd = ad.build_command(TurnRequest(prompt="audit", cwd="/repo", permission="read-only",
                                       model="coding-plan/deepseek-v4-pro", account_home="/acct"))
    assert cmd.env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert cmd.env["OPENCODE_PURE"] == "1"
    assert cmd.env["OPENCODE_DISABLE_EXTERNAL_SKILLS"] == "1"
    assert json.loads(cmd.env["OPENCODE_PERMISSION"])["*"] == "deny"
    assert cmd.stdin_text == "audit"
    assert canonical_vendor("coding-plan/deepseek-v4-pro") == "deepseek"
    assert canonical_vendor("zai-coding-plan/glm-5.3-flash") == "zhipu"
    assert canonical_vendor("openrouter/anthropic/claude-sonnet-5") == "anthropic"


def test_custom_third_party_adapter_plugin() -> None:
    class _Dummy:
        name = "custom-cli"
        supports_read_only = True
        isolation_level = "experimental"
        home_env_var = None

        def build_command(self, req: TurnRequest) -> TurnCommand:
            return TurnCommand(argv=["echo", "ok"], stdin_text=req.prompt)

        def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
            return ParsedTurn(True, stdout, stdout)

        def probe_auth(self, account_home: str | None = None) -> AuthStatus:
            return AuthStatus("unknown")

        def probe_quota(self, account_home: str | None = None):
            return []

    register_adapter(_Dummy())
    assert get_adapter("custom-cli").name == "custom-cli"

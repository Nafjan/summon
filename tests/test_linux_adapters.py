"""Offline regressions for the Linux CLI adapters."""

from __future__ import annotations

import json
import signal

import pytest

from summon_adapters import get_adapter
from summon_adapters.base import TurnRequest


BUILT_INS = ("claude", "codex", "agy", "opencode", "kimi")


@pytest.mark.parametrize("cli", BUILT_INS)
@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("", ""),
        ("Unknown model", ""),
        ("", "Unknown model"),
    ],
    ids=["empty-stream", "model-error-stdout", "model-error-stderr"],
)
def test_exit_zero_requires_completion(cli: str, stdout: str, stderr: str) -> None:
    turn = get_adapter(cli).parse_output(stdout, stderr, 0)
    assert turn.ok is False
    assert turn.error_kind
    assert turn.served_model is None
    assert turn.proof == "absent"


@pytest.mark.parametrize(
    ("cli", "event", "session_key"),
    [
        ("claude", {"type": "system", "subtype": "init"}, "session_id"),
        ("codex", {"type": "thread.started"}, "thread_id"),
        ("agy", {"text": "partial"}, "conversation_id"),
        ("opencode", {"part": {"type": "text", "text": "partial"}}, "sessionID"),
        ("kimi", {"text": "partial"}, "session_id"),
    ],
)
def test_partial_stream_keeps_session_and_reported_model(
    cli: str, event: dict, session_key: str
) -> None:
    event = {**event, session_key: "example-session", "model": "example-model"}
    turn = get_adapter(cli).parse_output(json.dumps(event), "", 0)
    assert turn.ok is False
    assert turn.session_id == "example-session"
    assert turn.served_model == "example-model"
    assert turn.proof == "reported"


@pytest.mark.parametrize(
    ("cli", "event"),
    [
        ("claude", {
            "type": "result",
            "subtype": "success",
            "terminal_reason": "interrupted",
            "result": "partial",
        }),
        ("codex", {"type": "turn.completed", "status": "interrupted"}),
        ("agy", {"status": "INTERRUPTED", "result": "partial"}),
        ("opencode", {"type": "error", "error": {"name": "MessageAbortedError"}}),
        ("kimi", {"type": "error", "message": "Interrupted"}),
    ],
)
def test_interrupted_stream_fails_even_when_process_exits_zero(cli: str, event: dict) -> None:
    adapter = get_adapter(cli)
    line = json.dumps(event)
    turn = adapter.parse_output(line, "", 0)
    assert turn.ok is False
    assert turn.error_kind
    streamed = adapter.parse_event(line)
    assert streamed is not None and streamed.is_error


@pytest.mark.parametrize("cli", BUILT_INS)
def test_process_sigint_fails(cli: str) -> None:
    turn = get_adapter(cli).parse_output("", "", -signal.SIGINT)
    assert turn.ok is False
    assert turn.error_kind


def test_claude_observes_credential_expiry_and_quota_in_stream() -> None:
    adapter = get_adapter("claude")
    init = adapter.parse_event(json.dumps({
        "type": "system",
        "subtype": "init",
        "credential_expires_at": 1_900_000_000,
    }))
    assert init is not None
    assert init.credential_expires_at_ms == 1_900_000_000_000

    rate_event = adapter.parse_event(json.dumps({
        "type": "rate_limit_event",
        "credential_expires_at": 1_900_000_000,
        "rate_limit_info": {
            "rateLimitType": "weekly",
            "utilization": 0.25,
            "resetsAt": 1_900_001_000,
        },
    }))
    assert rate_event is not None
    assert rate_event.kind == "rate_limit"
    assert rate_event.credential_expires_at_ms == 1_900_000_000_000
    window, = rate_event.rate_limits
    assert window.kind == "weekly"
    assert window.remaining_pct == 75.0
    assert window.reset_at_ms == 1_900_001_000_000


def test_claude_model_choice_is_inferred_when_same_vendor_models_both_report_usage() -> None:
    line = json.dumps({
        "type": "result",
        "subtype": "success",
        "result": "done",
        "modelUsage": {
            "claude-a": {"outputTokens": 2},
            "claude-b": {"outputTokens": 10},
        },
    })
    turn = get_adapter("claude").parse_output(line, "", 0)
    assert turn.ok
    assert turn.served_model == "claude-b"
    assert turn.served_vendor == "anthropic"
    assert turn.proof == "inferred"


@pytest.mark.parametrize("status", ["SUCCESS", "ERROR", "INTERRUPTED"])
def test_agy_nested_result(status: str) -> None:
    successful = status == "SUCCESS"
    line = json.dumps({
        "event": "result",
        "result": {
            "status": status,
            "conversation_id": "example-session",
            "response": "done" if successful else "",
            "error": "" if successful else "Turn did not complete.",
            "usage": {"total_tokens": 3},
        },
    })
    adapter = get_adapter("agy")
    event = adapter.parse_event(line)
    assert event is not None
    assert event.kind == "result"
    assert event.session_id == "example-session"
    assert event.is_error == (not successful)
    turn = adapter.parse_output(line, "", 0)
    assert turn.ok is successful
    assert turn.session_id == "example-session"
    assert turn.served_model is None
    assert turn.proof == "absent"
    if successful:
        assert event.text == turn.text == "done"
        assert turn.usage == {"total_tokens": 3}
    else:
        assert turn.error_kind


def test_agy_step_after_success_requires_another_result() -> None:
    messages = [
        {
            "event": "result",
            "result": {"status": "SUCCESS", "conversation_id": "example-session", "response": "done"},
        },
        {"event": "step_update", "step_update": {"conversation_id": "example-session"}},
    ]
    turn = get_adapter("agy").parse_output("\n".join(map(json.dumps, messages)), "", 0)
    assert turn.ok is False
    assert turn.error_kind == "no_result_event"


def test_codex_reports_effort_from_terminal_event() -> None:
    line = json.dumps({
        "type": "turn.completed",
        "thread_id": "example-session",
        "model": "example-model",
        "effort": "low",
    })
    adapter = get_adapter("codex")
    event = adapter.parse_event(line)
    assert event is not None and event.kind == "result"
    assert event.effort == "low"
    turn = adapter.parse_output(line, "", 0)
    assert turn.ok
    assert turn.session_id == "example-session"
    assert turn.served_model == "example-model"
    assert turn.proof == "reported"
    assert turn.effort_served == "low"
    assert adapter.parse_output(line, "", -signal.SIGINT).ok is False


@pytest.mark.parametrize("reason", ["stop", "tool-calls"])
def test_opencode_step_finish(reason: str) -> None:
    text = {"type": "text", "sessionID": "example-session", "part": {"type": "text", "text": "done"}}
    finish = {
        "type": "step_finish",
        "sessionID": "example-session",
        "part": {"type": "step-finish", "reason": reason, "tokens": {"total": 3}},
    }
    adapter = get_adapter("opencode")
    turn = adapter.parse_output("\n".join(map(json.dumps, (text, finish))), "", 0)
    assert turn.ok == (reason == "stop")
    assert turn.session_id == "example-session"
    assert turn.served_model is None
    assert turn.proof == "absent"
    if turn.ok:
        assert turn.text == "done"
        assert turn.usage == {"total": 3}
        event = adapter.parse_event(json.dumps(finish))
        assert event is not None and event.kind == "result"
    else:
        assert turn.error_kind


def test_kimi_session_resume_hint_keeps_metadata_out_of_answer() -> None:
    messages = [
        {"role": "assistant", "content": "done"},
        {"role": "meta", "type": "session.resume_hint", "session_id": "example-session", "content": "other"},
    ]
    adapter = get_adapter("kimi")
    turn = adapter.parse_output("\n".join(map(json.dumps, messages)), "", 0)
    assert turn.ok
    assert turn.text == "done"
    assert turn.session_id == "example-session"
    assert turn.served_model is None
    assert turn.proof == "absent"
    event = adapter.parse_event(json.dumps(messages[-1]))
    assert event is not None and event.session_id == "example-session"
    assert not event.text


def test_opencode_standalone_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("summon_adapters.opencode._standalone", lambda _: True)
    command = get_adapter("opencode").build_command(
        TurnRequest(prompt="test", cwd=".", model="provider/model", effort="low")
    )
    args = command.argv
    assert "--standalone" in args
    assert not {"--pure", "--dir", "--variant"}.intersection(args)
    assert args[args.index("--model") + 1] == "provider/model#low"


def test_kimi_uses_stdin_and_isolated_state() -> None:
    command = get_adapter("kimi").build_command(
        TurnRequest(prompt="test", cwd=".", permission="write", account_home="example-home")
    )
    assert "-p" in command.argv
    assert "--stdin" in command.argv
    assert not {"-y", "--auto"}.intersection(command.argv)
    assert command.stdin_text == "test"
    assert command.env["KIMI_CODE_HOME"] == "example-home"


def test_codex_resume_keeps_read_only_and_requested_selectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("summon_adapters.codex.shutil.which", lambda _: None)
    command = get_adapter("codex").build_command(
        TurnRequest(
            prompt="test",
            cwd=".",
            permission="read-only",
            model="example-model",
            effort="low",
            resume_ref="example-session",
        )
    )
    args = command.argv
    assert args[args.index("exec") + 1] == "resume"
    assert args[args.index("-m") + 1] == "example-model"
    assert "model_reasoning_effort=low" in args
    assert "sandbox_mode=read-only" in args or (
        "-s" in args and args[args.index("-s") + 1] == "read-only"
    )
    assert "--skip-git-repo-check" in args
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert args[-2:] == ["example-session", "-"]
    assert command.stdin_text == "test"

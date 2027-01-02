from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from summon_adapters.base import AuthStatus, ParsedTurn, TurnCommand, TurnRequest
from summon_core.capacity import check_model_pin_freshness, probe_cli_default_model
from summon_core.contract import dispatch_verb, execute_task, import_wave_jsonl, open_store
from summon_setup.accounts import check_accounts


class _StubCodexAdapter:
    name = "codex"
    supports_read_only = True
    isolation_level = "verified"
    home_env_var = "CODEX_HOME"

    def __init__(self) -> None:
        self.seen_models: list[str | None] = []

    def build_command(self, req: TurnRequest) -> TurnCommand:
        self.seen_models.append(req.model)
        return TurnCommand(argv=[sys.executable, "-c", "print('ok')"], env={}, stdin_text=None)

    def parse_output(self, stdout: str, stderr: str, exit_code: int) -> ParsedTurn:
        served = self.seen_models[-1] or "gpt-6.3-astra"
        return ParsedTurn(
            ok=exit_code == 0,
            text=stdout.strip(),
            summary=stdout.strip() or "ok",
            served_model=served,
            served_vendor="openai",
            proof="reported",
        )

    def probe_auth(self, account_home: str | None = None) -> AuthStatus:
        return AuthStatus("authenticated", "stub ok")

    def probe_quota(self, account_home: str | None = None) -> list:
        return []


def test_probe_cli_default_model_codex_claude_opencode_kimi_and_errors(tmp_path: Path) -> None:
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
    res_codex = probe_cli_default_model("codex", str(codex_dir))
    assert res_codex["model"] == "gpt-6.3-astra"
    assert res_codex["source"].endswith("config.toml")

    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text(json.dumps({"model": "claude-opus-5-5"}), encoding="utf-8")
    res_claude = probe_cli_default_model("claude", str(claude_dir))
    assert res_claude["model"] == "claude-opus-5-5"

    oc_dir = tmp_path / "opencode"
    oc_dir.mkdir()
    (oc_dir / "opencode.json").write_text(json.dumps({"model": "deepseek/deepseek-v4-pro"}), encoding="utf-8")
    res_oc = probe_cli_default_model("opencode", str(oc_dir))
    assert res_oc["model"] == "deepseek/deepseek-v4-pro"

    kimi_dir = tmp_path / "kimi"
    kimi_dir.mkdir()
    (kimi_dir / "config.toml").write_text('default_model = "kimi-code/k3.1-pro"\n', encoding="utf-8")
    res_kimi = probe_cli_default_model("kimi", str(kimi_dir))
    assert res_kimi["model"] == "kimi-code/k3.1-pro"

    # Malformed / whitespace / multiline / missing / unknown CLI fail closed to None
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "settings.json").write_text("{not json", encoding="utf-8")
    assert probe_cli_default_model("claude", str(bad_dir)) == {"model": None, "source": None}
    (bad_dir / "settings.json").write_text(json.dumps({"model": "bad model\nline2"}), encoding="utf-8")
    assert probe_cli_default_model("claude", str(bad_dir)) == {"model": None, "source": None}
    assert probe_cli_default_model("codex", str(tmp_path / "missing")) == {"model": None, "source": None}
    assert probe_cli_default_model("unknown-cli", str(codex_dir)) == {"model": None, "source": None}


def test_check_model_pin_freshness_drift_stale_and_undated() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    assert check_model_pin_freshness("gpt-6.3-astra", "2026-12-20", cli="codex", cli_default="gpt-6.3-astra", now_utc=now) == []

    drift = check_model_pin_freshness("gpt-6-astra", "2026-12-20", cli="codex", cli_default="gpt-6.3-astra", now_utc=now)
    assert len(drift) == 1 and drift[0].startswith("model_override:")

    stale = check_model_pin_freshness("gpt-6-astra", "2026-10-01", cli="codex", cli_default="gpt-6.3-astra", max_age_days=30, now_utc=now)
    assert any(w.startswith("model_override:") for w in stale)
    assert any(w.startswith("pin_stale:") and "gpt-6.3-astra" in w for w in stale)

    undated = check_model_pin_freshness("gpt-6.3-astra", None, cli="codex", cli_default="gpt-6.3-astra", require_date=True, now_utc=now)
    assert len(undated) == 1 and undated[0].startswith("pin_undated:")

    invalid = check_model_pin_freshness("gpt-6.3-astra", "not-a-date", cli="codex", cli_default="gpt-6.3-astra", now_utc=now)
    assert len(invalid) == 1 and invalid[0].startswith("pin_undated:") and "invalid pinned_at" in invalid[0]


def test_execute_task_warns_on_cli_default_override_and_stale_preset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _StubCodexAdapter()
    monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _name: stub)
    monkeypatch.setattr("summon_core.runner.get_adapter", lambda _name: stub)

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
    state_root = tmp_path / ".summon"

    with open_store(state_root) as store:
        store.upsert_account("codex-test", "codex", str(codex_home), slots=2, auth="authenticated")

        # Run 1: omit --model -> inherits native CLI default, zero warnings
        t1 = store.add_task({"prompt": "hi", "cwd": str(tmp_path), "cli": "codex", "account": "codex-test"})
        r1 = execute_task(store, t1, state_root, repo_cwd=tmp_path)
        assert r1["ok"] is True
        assert stub.seen_models[-1] is None
        assert r1["cli_default_model"] == "gpt-6.3-astra"
        assert "warnings" not in r1

        # Run 2: explicit stale override -> warns, logs event, surfaces in checkpoint
        t2 = store.add_task({"prompt": "hi", "cwd": str(tmp_path), "cli": "codex", "account": "codex-test", "model": "gpt-6-astra"})
        r2 = execute_task(store, t2, state_root, repo_cwd=tmp_path)
        assert r2["ok"] is True
        assert r2["asked_model"] == "gpt-6-astra"
        assert r2["cli_default_model"] == "gpt-6.3-astra"
        assert any(w.startswith("model_override:") for w in r2["warnings"])
        ev = store.query_one("SELECT data_json FROM event WHERE task = ? AND kind = 'model.pin_warning'", (t2,))
        assert ev is not None
        cp = store.render_checkpoint(t2)
        assert "Model warnings:" in cp and "model_override:" in cp

        # Run 3: wave JSONL preset with stale pinned_at
        wave = tmp_path / "wave.jsonl"
        wave.write_text(
            json.dumps({
                "id": "w1",
                "prompt": "check",
                "cli": "codex",
                "account": "codex-test",
                "model": "gpt-6-astra",
                "pinned_at": "2026-01-01",
                "model_source": "preset",
            }) + "\n",
            encoding="utf-8",
        )
        [t3] = import_wave_jsonl(store, wave, tmp_path)
        r3 = execute_task(store, t3, state_root, repo_cwd=tmp_path)
        assert r3["ok"] is True
        assert any(w.startswith("model_override:") for w in r3["warnings"])
        assert any(w.startswith("pin_stale:") for w in r3["warnings"])


def test_capacity_and_accounts_surface_default_and_pin_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _StubCodexAdapter()
    monkeypatch.setattr("summon_setup.accounts.get_adapter", lambda _name: stub)
    monkeypatch.setattr("summon_core.capacity.get_adapter", lambda _name: stub)

    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")
    codex_home_2 = tmp_path / "codex-home-2"
    codex_home_2.mkdir()
    (codex_home_2 / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

    reg = tmp_path / "summon-accounts.json"
    reg.write_text(
        json.dumps({
            "schema": "summon.accounts/v1",
            "accounts": {
                "c1": {
                    "alias": "c1",
                    "cli": "codex",
                    "home": str(codex_home),
                    "slots": 2,
                    "policy": {"pinned_model": "gpt-6-astra", "pinned_at": "2026-01-01"},
                },
                "c2": {
                    "alias": "c2",
                    "cli": "codex",
                    "home": str(codex_home_2),
                    "slots": 2,
                    "policy": {"pinned_model": "gpt-6.3-astra"},
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("SUMMON_ACCOUNTS_FILE", str(reg))

    rows = check_accounts(probe_quota=False, path=reg)
    by_alias = {r["alias"]: r for r in rows}
    assert by_alias["c1"]["cli_default_model"] == "gpt-6.3-astra"
    assert any(w.startswith("pin_stale:") for w in by_alias["c1"]["model_warnings"])
    assert any(w.startswith("pin_undated:") for w in by_alias["c2"]["model_warnings"])

    cap = dispatch_verb("capacity", {"cwd": str(tmp_path)}, state_root=tmp_path / ".summon")
    assert cap["ok"] is True
    assert any("pin_stale:" in w for w in cap["model_warnings"])
    assert any("pin_undated:" in w for w in cap["model_warnings"])
    cap_accts = {a["alias"]: a for a in cap["accounts"]}
    assert cap_accts["c1"]["cli_default_model"] == "gpt-6.3-astra"


def test_ci_gate_rejects_hardcoded_model_pin_in_skill_docs(tmp_path: Path) -> None:
    gate_path = Path(__file__).resolve().parents[1] / "tools" / "ci_gates.py"
    spec = importlib.util.spec_from_file_location("ci_gates", gate_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    bad1 = tmp_path / "bad1.md"
    bad1.write_text("Default seat uses `gpt-6-astra`.\n", encoding="utf-8")
    bad2 = tmp_path / "bad2.md"
    bad2.write_text("Always call `claude-opus-5` for architecture.\n", encoding="utf-8")
    clean = tmp_path / "clean.md"
    clean.write_text("Omit `--model` to inherit each CLI's native default.\n", encoding="utf-8")

    errs = mod.check_docs_no_hardcoded_model_pins([bad1, bad2, clean])
    assert any("gpt-6-astra" in e for e in errs)
    assert any("claude-opus-5" in e for e in errs)
    assert not any("clean.md" in e for e in errs)


def test_probe_cli_default_model_py310_toml_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("summon_core.capacity.tomllib", None)

    codex_dir = tmp_path / "codex310"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        '# comment\nmodel = "gpt-6.3-astra" # inline\n[profiles.fast]\nmodel = "ignored"\n',
        encoding="utf-8",
    )
    assert probe_cli_default_model("codex", str(codex_dir))["model"] == "gpt-6.3-astra"

    kimi_dir = tmp_path / "kimi310"
    kimi_dir.mkdir()
    (kimi_dir / "config.toml").write_text(
        "default_model = 'kimi-code/k3.1-pro' # single quoted\n",
        encoding="utf-8",
    )
    assert probe_cli_default_model("kimi", str(kimi_dir))["model"] == "kimi-code/k3.1-pro"

    bad_dir = tmp_path / "bad310"
    bad_dir.mkdir()
    (bad_dir / "config.toml").write_text('model = "unterminated\n', encoding="utf-8")
    assert probe_cli_default_model("codex", str(bad_dir)) == {"model": None, "source": None}


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.parametrize(
    "toml_body,expected",
    [
        ('model = "demo-fast"\nnotify = [\n  "demo-notify",\n]\n', "demo-fast"),
        ('notify = [\n  "demo-notify",\n]\nmodel = "demo-fast"\n', "demo-fast"),
        ('model = """demo-fast"""\n', "demo-fast"),
        ('model = "demo-fast"\nmodel_context_window = 0x10000\n', "demo-fast"),
        ('model = false\n', None),
    ],
)
def test_capacity_toml_multiline_and_non_string_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_fallback: bool, toml_body: str, expected: str | None,
) -> None:
    if use_fallback:
        monkeypatch.setattr("summon_core.capacity.tomllib", None)
    codex_dir = tmp_path / f"cx-{use_fallback}-{hash(toml_body) & 0xFFFF}"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(toml_body, encoding="utf-8")
    reg = tmp_path / "accts.json"
    reg.write_text(json.dumps({
        "schema": "summon.accounts/v1",
        "accounts": {
            "cx": {
                "alias": "cx", "cli": "codex", "home": str(codex_dir), "slots": 1,
                "policy": {"pinned_model": "demo-slow", "pinned_at": "2026-12-28"},
            }
        },
    }), encoding="utf-8")
    monkeypatch.setenv("SUMMON_ACCOUNTS_FILE", str(reg))
    cap = dispatch_verb("capacity", {"cwd": str(tmp_path)}, state_root=tmp_path / ".summon")
    assert cap["ok"] is True
    acct = {a["alias"]: a for a in cap["accounts"]}["cx"]
    assert acct["cli_default_model"] == expected
    if expected == "demo-fast":
        assert any("model_override:" in w for w in acct["model_warnings"])
    else:
        assert not any("model_override:" in w for w in acct["model_warnings"])

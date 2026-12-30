from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_host_accounts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent host ~/.agents/summon-accounts.json from leaking into unit tests."""
    monkeypatch.setenv("SUMMON_ACCOUNTS_FILE", str(tmp_path / "host-accounts-unused.json"))


@pytest.fixture(autouse=True)
def _stub_free_ram(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests deterministic regardless of host free RAM."""
    monkeypatch.setattr(
        "summon_core.capacity.probe_memory_mb",
        lambda: {"total_mb": 32768, "free_mb": 16384, "source": "test_stub"},
    )


@pytest.fixture
def verified_containment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model verified Linux scope containment in unrelated offline tests when no user bus is present."""
    import sys
    from summon_core import proc_linux

    if sys.platform != "linux" or proc_linux.probe():
        return
    monkeypatch.setattr(proc_linux, "probe", lambda: True)
    monkeypatch.setattr(proc_linux, "wrap", lambda argv, unit, grace_s=2.0: list(argv))
    monkeypatch.setattr(proc_linux, "stop_scope", lambda unit, grace_s=2.0: True)
    monkeypatch.setattr(proc_linux, "unit_dead", lambda unit: True)

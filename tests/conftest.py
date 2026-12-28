from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _stub_free_ram(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests deterministic regardless of host free RAM."""
    monkeypatch.setattr(
        "summon_core.capacity.probe_memory_mb",
        lambda: {"total_mb": 32768, "free_mb": 16384, "source": "test_stub"},
    )

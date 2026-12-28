from __future__ import annotations

from pathlib import Path

import pytest

from summon_core.capacity import add_quota_brake, add_safety_hold, admit, forecast_window
from summon_core.lease import pick_next_queued
from summon_core.store import Store, now_ms


def test_wip_backpressure_blocks_makers_not_reviewers(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("a1", "claude", "default", auth="authenticated")
        for i in range(10):
            tid = st.add_task({"prompt": f"m{i}", "role": "maker"})
            st.set_task_state(tid, "ready")

        maker = st.get_task(st.add_task({"prompt": "m11", "role": "maker"}))
        reviewer = st.get_task(st.add_task({"prompt": "r1", "role": "review"}))
        assert admit(st, maker, free_ram_mb=8000).action == "wait"
        assert admit(st, reviewer, free_ram_mb=8000).action == "admit"


def test_aging_priority_and_every_4th_slot_fairness(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        old_ord = st.add_task({"prompt": "ordinary"}, priority=0)
        st._conn.execute("UPDATE task SET created = ? WHERE id = ?", (now_ms() - 120 * 60 * 1000, old_ord))
        urgent = st.add_task({"prompt": "urgent"}, priority=5)
        q0 = pick_next_queued(st, dispatch_index=0)
        assert q0[0]["id"] == old_ord  # aged +8 beats priority 5!
        # Even if urgent is much higher, index 3 (4th slot) gives ordinary a turn
        st._conn.execute("UPDATE task SET priority = 50 WHERE id = ?", (urgent,))
        q3 = pick_next_queued(st, dispatch_index=3)
        assert q3[0]["id"] == old_ord


def test_dual_window_forecast_and_two_type_holds(tmp_path: Path) -> None:
    now = now_ms()
    fc = forecast_window(
        {"kind": "weekly", "remaining_pct": 30, "burn_pct_per_hour": 5, "reset_at_ms": now + 24 * 3600 * 1000},
        reserve_pct=20,
        needed_until_ms=now + 10 * 3600 * 1000,
    )
    assert fc["status"] == "shortfall"
    assert forecast_window({"kind": "5h", "remaining_pct": None})["status"] == "unknown"

    with Store(tmp_path / "s.db") as st:
        st.upsert_account("a1", "claude", "p1", auth="authenticated")
        st.upsert_account("a2", "claude", "p2", auth="authenticated")
        # Discretionary brake MUST name substitute route
        with pytest.raises(ValueError, match="substitute_route"):
            add_quota_brake(st, "a1", "save quota", now + 3600_000, None)
        add_quota_brake(st, "a1", "save quota", now + 3600_000, "a2")
        # Safety hold allowed WITHOUT substitute
        add_safety_hold(st, "a2", "budget ceiling", "operator", now + 3600_000)

        t = st.get_task(st.add_task({"prompt": "hi", "account": "a1"}))
        d = admit(st, t, free_ram_mb=8000)
        assert d.action == "hold" and "MANUAL_REQUIRED" in d.reason


def test_exact_model_and_paid_consent_hold(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as st:
        st.upsert_account("c1", "claude", "p1", auth="expired")
        st.upsert_account("c2", "codex", "p2", auth="authenticated")
        exact = st.get_task(st.add_task({"prompt": "hi", "account": "c1", "exact_model": True}))
        assert admit(st, exact, free_ram_mb=8000).action == "hold"

        class_task = st.get_task(st.add_task({"prompt": "hi", "account": "c1"}))
        d = admit(st, class_task, free_ram_mb=8000)
        assert d.action == "admit" and d.fallback_used is True and d.account == "c2"

        paid = st.get_task(st.add_task({"prompt": "hi", "requires_paid": True, "paid_consent": False}))
        assert admit(st, paid, free_ram_mb=8000).action == "hold"

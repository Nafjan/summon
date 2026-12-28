"""Evidence-honest subscription & API-mix advisor (refuses stale >30-day prices)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from summon_core.capacity import cost_per_verified_outcome
from summon_core.lease import wip_counts
from summon_core.store import Store

CATALOG_PATH = Path(__file__).resolve().parent / "catalog.json"


def _age_days(iso_ts: str | None) -> float | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    except ValueError:
        return None


def advise(
    *,
    workload: str = "coding",
    budget_usd: float | None = None,
    store_path: Path | None = None,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    """Recommend plan mixes honestly: integration bottleneck first, zero stale prices."""
    cat_fp = catalog_path or CATALOG_PATH
    cat = json.loads(cat_fp.read_text(encoding="utf-8"))
    age = _age_days(cat.get("verified_at"))
    max_age = float(cat.get("max_age_days") or 30)
    stale = age is None or age > max_age

    warnings: list[str] = []
    if stale:
        warnings.append(f"catalog pricing is stale ({age:.0f}d > {max_age:.0f}d); refusing price quotes" if age is not None else "catalog timestamp missing; refusing price quotes")

    bottleneck = None
    measured: list[dict[str, Any]] = []
    if store_path and store_path.exists():
        with Store(store_path, read_only=True) as st:
            wc = wip_counts(st)
            if wc["unread_and_reserved"] >= 8 or wc["oldest_unread_min"] >= 120:
                bottleneck = (
                    f"integration_backlog (unread={wc['unread_and_reserved']}, oldest={wc['oldest_unread_min']}m): "
                    "clear reviews/merges before buying more subscription capacity."
                )
                warnings.insert(0, bottleneck)
            measured = cost_per_verified_outcome(st)

    verified_total = sum(int(m.get("verified_tasks") or 0) for m in measured)
    if verified_total < 5:
        warnings.append(
            f"insufficient local receipts ({verified_total} verified tasks < 5); recommendations are hypotheses only."
        )

    profiles = [p for p in (cat.get("profiles") or []) if p.get("workload") == workload]
    if not profiles:
        profiles = list(cat.get("profiles") or [])[:2]

    options = []
    for p in profiles:
        price = None if stale else p.get("monthly_price_usd")
        if budget_usd is not None and price is not None and price > budget_usd:
            continue
        options.append({
            "id": p["id"],
            "summary": p["summary"],
            "billing_mode": p["billing_mode"],
            "monthly_price_usd": price,
            "confidence": p.get("confidence", "hypothesis"),
        })

    return {
        "ok": True,
        "workload": workload,
        "budget_usd": budget_usd,
        "catalog_stale": stale,
        "catalog_age_days": round(age, 1) if age is not None else None,
        "bottleneck": bottleneck,
        "measured_routes": measured,
        "warnings": warnings,
        "options": options,
        "checked_at": int(time.time()),
    }

"""Progressive-disclosure topic loader (`summon guide [topic]`) — trusted package dir only."""

from __future__ import annotations

import sys
from pathlib import Path

GUIDES: dict[str, str] = {
    "fleet": "Level 2-3 waves, WIP backpressure, aging queue, independent review",
    "steer": "Live steering decision tree, dirty-worktree rules, resume vs fresh",
    "troubleshoot": "7-step self-help order, Symptom->Fix matrix, crash/reboot recovery",
    "orchestrate": "Compaction hygiene, due-queries, ruling invalidation, conductors",
    "accounts": "Multi-account isolation, free quota probes, auth-expiry handling",
    "council": "Multi-vendor council recipe over N run tasks + 1 --after synthesis",
    "adapters": "Built-in 6 adapters + pluggable entry-point contract (<=250 LOC)",
}


def _guides_dir() -> Path:
    # Check package source tree first, then installed wheel share/summon/guides (never untrusted cwd!)
    src_dir = Path(__file__).resolve().parents[2] / "skills" / "summon" / "guides"
    if src_dir.is_dir():
        return src_dir
    return Path(sys.prefix) / "share" / "summon" / "guides"


def get_guide(topic: str | None = None) -> dict[str, object]:
    if not topic:
        return {"ok": True, "topics": GUIDES}
    key = topic.strip().lower()
    if key not in GUIDES:
        return {"ok": False, "summary": f"unknown guide {topic!r}; choose: {', '.join(sorted(GUIDES))}"}
    fp = _guides_dir() / f"{key}.md"
    if not fp.exists():
        return {"ok": False, "summary": f"guide file missing: {fp.name}"}
    return {"ok": True, "topic": key, "content": fp.read_text(encoding="utf-8")}

"""Progressive-disclosure topic loader (`summon guide [topic]`)."""

from __future__ import annotations

from pathlib import Path

GUIDES: dict[str, str] = {
    "fleet": "Level 2-3 waves, WIP backpressure, aging queue, independent review",
    "accounts": "Multi-account isolation, free quota probes, auth-expiry handling",
    "council": "Multi-vendor council recipe over N run tasks + 1 --after synthesis",
    "adapters": "Built-in 4 adapters + pluggable entry-point contract (<=250 LOC)",
}


def _guides_dir() -> Path:
    # Works both from repo checkout and editable/installed package layouts
    candidates = [
        Path(__file__).resolve().parents[2] / "skills" / "summon" / "guides",
        Path.cwd() / "skills" / "summon" / "guides",
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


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

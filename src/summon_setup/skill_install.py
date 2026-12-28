"""Zero-drift pointer skill installer (<4 KB per host, zero src/ or tests/ copied)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from summon_core.store import atomic_write_text

HOST_DIRS = {
    "agents": ".agents/skills/summon",
    "claude": ".claude/skills/summon",
    "codex": ".codex/skills/summon",
    "cursor": ".cursor/skills/summon",
    "agy": ".gemini/config/skills/summon",
}


def _repo_skill_src() -> Path:
    src = Path(__file__).resolve().parents[2] / "skills" / "summon"
    if (src / "SKILL.md").exists():
        return src
    return Path(sys.prefix) / "share" / "summon"


def install_pointer_skill(
    target: str = "agents",
    *,
    home_dir: Path | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Copy ONLY SKILL.md + guides/*.md (<10 KB total, 0 tests, 0 scripts)."""
    src = _repo_skill_src()
    if not (src / "SKILL.md").exists():
        return {"ok": False, "summary": f"missing source SKILL.md at {src}"}

    base = (home_dir or Path.home()).resolve()
    names = list(HOST_DIRS.keys()) if target == "all" else [target]
    for n in names:
        if n not in HOST_DIRS:
            return {"ok": False, "summary": f"unknown target {n!r} (valid: {', '.join(HOST_DIRS)}, all)"}

    files_to_copy: list[Path] = [src / "SKILL.md"]
    gdir = src / "guides"
    if gdir.is_dir():
        files_to_copy.extend(sorted(gdir.glob("*.md")))
    total_bytes = sum(f.stat().st_size for f in files_to_copy)

    dests = [base / HOST_DIRS[n] for n in names]
    if apply:
        for dest in dests:
            if dest.is_symlink():
                continue
            (dest / "guides").mkdir(parents=True, exist_ok=True)
            for f in files_to_copy:
                rel = f.relative_to(src)
                atomic_write_text(dest / rel, f.read_text(encoding="utf-8"))

    return {
        "ok": True,
        "dry_run": not apply,
        "targets": [str(d) for d in dests],
        "files": len(files_to_copy),
        "total_bytes": total_bytes,
        "summary": f"{'installed' if apply else 'would install'} {len(files_to_copy)} pointer file(s) ({total_bytes}B) to {len(dests)} host(s)",
    }

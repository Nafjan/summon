"""CI ratchet gates: ring LOC caps, AST import boundaries, context footprint, schema parity."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RING_CAPS = {
    "summon_core": 8000,
    "summon_adapters": 2000,
    "summon_setup": 3000,
    "summon_surfaces": 2000,
}
TOTAL_CAP = 13000
ADAPTER_FILE_CAP = 250
SKILL_MAX_LINES = 40
SKILL_MAX_BYTES = 2000
GUIDE_MAX_LINES = 55


def count_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _imports_in_file(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    return mods


def run_gates() -> tuple[bool, list[str], dict[str, int]]:
    errors: list[str] = []
    ring_loc: dict[str, int] = {}

    # 1. Zero test_*.py inside src/ or skills/
    for scan_dir in (ROOT / "src", ROOT / "skills"):
        if scan_dir.exists():
            for tf in scan_dir.rglob("test_*.py"):
                errors.append(f"forbidden test file inside {scan_dir.name}/: {tf.relative_to(ROOT)}")

    # 2. Physical LOC caps per ring & per adapter
    total = 0
    for ring, cap in RING_CAPS.items():
        rdir = ROOT / "src" / ring
        loc = 0
        if rdir.exists():
            for py in sorted(rdir.rglob("*.py")):
                n = count_lines(py)
                loc += n
                if ring == "summon_adapters" and py.name not in ("__init__.py", "base.py") and n > ADAPTER_FILE_CAP:
                    errors.append(f"adapter {py.name} has {n} LOC > {ADAPTER_FILE_CAP}")
        ring_loc[ring] = loc
        total += loc
        if loc > cap:
            errors.append(f"ring {ring} has {loc} LOC > cap {cap}")
    ring_loc["total"] = total
    if total > TOTAL_CAP:
        errors.append(f"total production LOC {total} > cap {TOTAL_CAP}")

    # 3. AST import boundaries
    for py in (ROOT / "src" / "summon_core").rglob("*.py"):
        for mod in _imports_in_file(py):
            if mod.startswith(("summon_setup", "summon_surfaces")):
                errors.append(f"boundary violation: {py.relative_to(ROOT)} imports {mod}")

    for py in (ROOT / "src" / "summon_setup").rglob("*.py"):
        for mod in _imports_in_file(py):
            if mod == "summon_core.runner" or mod.startswith("summon_core.runner."):
                errors.append(f"zero-cost violation: {py.relative_to(ROOT)} imports {mod}")

    for py in (ROOT / "src" / "summon_surfaces").rglob("*.py"):
        for mod in _imports_in_file(py):
            if mod.startswith("summon_adapters"):
                errors.append(f"boundary violation: {py.relative_to(ROOT)} imports {mod}")

    # 4. Strictly read-only status_ro.py (no mutating HTTP method handlers)
    status_ro = ROOT / "src" / "summon_surfaces" / "status_ro.py"
    if status_ro.exists():
        tree = ast.parse(status_ro.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in ("do_POST", "do_PUT", "do_DELETE", "do_PATCH"):
                errors.append(f"status_ro.py defines mutating handler {node.name}")

    # 5. Context-window efficiency gates
    skill_md = ROOT / "skills" / "summon" / "SKILL.md"
    if not skill_md.exists():
        errors.append("missing skills/summon/SKILL.md")
    else:
        slines = count_lines(skill_md)
        sbytes = len(skill_md.read_bytes())
        if slines > SKILL_MAX_LINES:
            errors.append(f"SKILL.md has {slines} lines > {SKILL_MAX_LINES}")
        if sbytes > SKILL_MAX_BYTES:
            errors.append(f"SKILL.md has {sbytes} bytes > {SKILL_MAX_BYTES}")

    for g in (ROOT / "skills" / "summon" / "guides").glob("*.md"):
        gl = count_lines(g)
        if gl > GUIDE_MAX_LINES:
            errors.append(f"guide {g.name} has {gl} lines > {GUIDE_MAX_LINES}")

    # 6. Single-schema parity check (CLI + MCP vs contract/v2.schema.json)
    schema = json.loads((ROOT / "contract" / "v2.schema.json").read_text(encoding="utf-8"))
    sys.path.insert(0, str(ROOT / "src"))
    from summon_surfaces.cli import build_parser
    from summon_surfaces.mcp_server import TOOLS

    parser = build_parser()
    sub_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
    cli_cmds = set(sub_actions[0].choices.keys()) if sub_actions else set()
    expected_cmds = set(schema["core_verbs"]) | set(schema["outer_commands"])
    if cli_cmds != expected_cmds:
        errors.append(f"CLI mismatch: got {sorted(cli_cmds)} vs expected {sorted(expected_cmds)}")

    mcp_names = [t["name"] for t in TOOLS]
    if set(mcp_names) != set(schema["mcp_tools"]):
        errors.append(f"MCP mismatch: got {mcp_names} vs expected {schema['mcp_tools']}")

    mcp_bytes = len(json.dumps(TOOLS).encode("utf-8"))
    if mcp_bytes >= 2500:
        errors.append(f"MCP tools/list payload is {mcp_bytes} bytes >= 2500 byte budget")
    ring_loc["mcp_tools_bytes"] = mcp_bytes

    return (len(errors) == 0), errors, ring_loc


def main() -> int:
    ok, errors, stats = run_gates()
    print(json.dumps({"ok": ok, "stats": stats, "errors": errors}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

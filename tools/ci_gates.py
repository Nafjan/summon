"""CI ratchet gates: ring LOC caps, full import boundaries, context budget, schema parity."""

from __future__ import annotations

import ast
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

VERSIONED_MODEL_RE = re.compile(
    r"\b(?:gpt-\d[\w.-]*|claude-(?:opus|sonnet|haiku|fable)-[\w.-]+|gemini-\d[\w.-]*|deepseek-v\d[\w.-]*|glm-\d[\w.-]*|kimi-k\d[\w.-]*|k\d+\.\d+-pro)\b",
    re.IGNORECASE,
)

RING_CAPS = {
    "summon_core": 9500,
    "summon_adapters": 2000,
    "summon_setup": 3000,
    "summon_surfaces": 2000,
}
TOTAL_CAP = 15000
ADAPTER_FILE_CAP = 250
SKILL_MAX_LINES = 40
SKILL_MAX_BYTES = 2000
GUIDE_MAX_LINES = 55
GUIDE_MAX_BYTES = 2000
MCP_RESPONSE_MAX_BYTES = 2500


def count_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def check_docs_no_hardcoded_model_pins(paths: list[Path]) -> list[str]:
    errs: list[str] = []
    for p in paths:
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8")
        for m in VERSIONED_MODEL_RE.finditer(text):
            label = p.relative_to(ROOT) if p.is_relative_to(ROOT) else p.name
            errs.append(f"hardcoded versioned model pin {m.group(0)!r} in {label}")
    return errs


def _imports_in_file(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                mods.append(base)
            for alias in node.names:
                mods.append(f"{base}.{alias.name}" if base else alias.name)
    return mods


def run_gates() -> tuple[bool, list[str], dict[str, int]]:
    errors: list[str] = []
    ring_loc: dict[str, int] = {}

    for scan_dir in (ROOT / "src", ROOT / "skills"):
        if scan_dir.exists():
            for tf in scan_dir.rglob("test_*.py"):
                errors.append(f"forbidden test file inside {scan_dir.name}/: {tf.relative_to(ROOT)}")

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

    # Strengthened AST import boundaries (handles `from pkg import mod` too!)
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

    # status_ro.py must be strictly read-only (no mutating handlers, opens read_only=True)
    status_ro = ROOT / "src" / "summon_surfaces" / "status_ro.py"
    if status_ro.exists():
        src_ro = status_ro.read_text(encoding="utf-8")
        tree = ast.parse(src_ro)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in ("do_POST", "do_PUT", "do_DELETE", "do_PATCH"):
                errors.append(f"status_ro.py defines mutating handler {node.name}")
        if "read_only=True" not in src_ro:
            errors.append("status_ro.py must open store with read_only=True")
        if "logs/" in src_ro or "open(" in src_ro or "/logs" in src_ro:
            errors.append("status_ro.py must never serve or open log files")

    # Only proc.py may import OS containment backends proc_linux / proc_darwin
    for py in (ROOT / "src" / "summon_core").rglob("*.py"):
        if py.name == "proc.py":
            continue
        for mod in _imports_in_file(py):
            if mod.startswith(("summon_core.proc_linux", "summon_core.proc_darwin")):
                errors.append(f"boundary violation: {py.relative_to(ROOT)} imports {mod} (use proc.py facade)")

    # Context-window footprint gates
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
        gb = len(g.read_bytes())
        if gl > GUIDE_MAX_LINES:
            errors.append(f"guide {g.name} has {gl} lines > {GUIDE_MAX_LINES}")
        if gb > GUIDE_MAX_BYTES:
            errors.append(f"guide {g.name} has {gb} bytes > {GUIDE_MAX_BYTES}")

    doc_paths = [skill_md, *sorted((ROOT / "skills" / "summon" / "guides").glob("*.md"))]
    errors.extend(check_docs_no_hardcoded_model_pins(doc_paths))

    catalog_path = ROOT / "src" / "summon_setup" / "catalog.json"
    if catalog_path.exists():
        cat = json.loads(catalog_path.read_text(encoding="utf-8"))
        va = cat.get("verified_at")
        if not isinstance(va, str) or not va.strip():
            errors.append("catalog.json missing non-empty verified_at timestamp")
        else:
            try:
                datetime.fromisoformat(va.strip().replace("Z", "+00:00"))
            except ValueError:
                errors.append(f"catalog.json invalid verified_at timestamp: {va!r}")
        for prof in cat.get("profiles") or []:
            if isinstance(prof, dict) and prof.get("pinned_model") and not prof.get("pinned_at"):
                errors.append(f"catalog.json profile {prof.get('id')!r} sets pinned_model without pinned_at")

    # Single-schema parity check (CLI + MCP tools/list full serialized response!)
    schema = json.loads((ROOT / "contract" / "v2.schema.json").read_text(encoding="utf-8"))
    sys.path.insert(0, str(ROOT / "src"))
    from summon_surfaces.cli import build_parser
    from summon_surfaces.mcp_server import handle_rpc

    parser = build_parser()
    sub_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
    cli_cmds = set(sub_actions[0].choices.keys()) if sub_actions else set()
    expected_cmds = set(schema["core_verbs"]) | set(schema["outer_commands"])
    if len(schema["outer_commands"]) != 4:
        errors.append(f"outer_commands ratchet violated: {len(schema['outer_commands'])} != 4")
    if cli_cmds != expected_cmds:
        errors.append(f"CLI mismatch: got {sorted(cli_cmds)} vs expected {sorted(expected_cmds)}")

    resp = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    mcp_names = [t["name"] for t in resp["result"]["tools"]]
    if set(mcp_names) != set(schema["mcp_tools"]):
        errors.append(f"MCP mismatch: got {mcp_names} vs expected {schema['mcp_tools']}")

    from summon_surfaces.mcp_server import serialize_rpc
    mcp_bytes = len(serialize_rpc(resp).encode("utf-8"))
    if mcp_bytes >= MCP_RESPONSE_MAX_BYTES:
        errors.append(f"MCP tools/list serialized response is {mcp_bytes} bytes >= {MCP_RESPONSE_MAX_BYTES}")
    ring_loc["mcp_tools_list_bytes"] = mcp_bytes

    return (len(errors) == 0), errors, ring_loc


def main() -> int:
    ok, errors, stats = run_gates()
    print(json.dumps({"ok": ok, "stats": stats, "errors": errors}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

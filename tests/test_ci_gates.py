from __future__ import annotations

import importlib.util
from pathlib import Path


def test_ci_gates_pass() -> None:
    gate_path = Path(__file__).resolve().parents[1] / "tools" / "ci_gates.py"
    spec = importlib.util.spec_from_file_location("ci_gates", gate_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ok, errors, stats = mod.run_gates()
    assert ok, f"CI gates failed: {errors} (stats={stats})"

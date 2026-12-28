"""Open pluggable adapter registry (4 built-ins + importlib.metadata entry points)."""

from __future__ import annotations

from importlib import metadata
from typing import Callable

from summon_adapters.base import Adapter

ENTRY_POINT_GROUP = "summon.adapters"

_REGISTRY: dict[str, Adapter] = {}
_INITIALIZED = False


def register_adapter(adapter: Adapter) -> None:
    """Register a custom or third-party adapter at runtime."""
    name = adapter.name.strip().lower()
    if not name:
        raise ValueError("adapter name must be non-empty")
    _REGISTRY[name] = adapter


def _load_builtins() -> None:
    from summon_adapters.agy import AgyAdapter
    from summon_adapters.claude import ClaudeAdapter
    from summon_adapters.codex import CodexAdapter
    from summon_adapters.opencode import OpenCodeAdapter

    for cls in (ClaudeAdapter, CodexAdapter, AgyAdapter, OpenCodeAdapter):
        inst = cls()
        _REGISTRY.setdefault(inst.name, inst)


def _load_entry_points() -> None:
    try:
        eps = metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:
        return
    for ep in eps:
        if ep.name.lower() in _REGISTRY:
            continue
        try:
            factory: Callable[[], Adapter] = ep.load()
            inst = factory() if callable(factory) else factory
            if isinstance(inst, Adapter):
                register_adapter(inst)
        except Exception:
            # Never break core startup because an optional third-party adapter failed
            continue


def ensure_loaded() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    _INITIALIZED = True
    _load_builtins()
    _load_entry_points()


def get_adapter(name: str) -> Adapter:
    ensure_loaded()
    key = name.strip().lower()
    if key not in _REGISTRY:
        avail = ", ".join(sorted(_REGISTRY))
        raise KeyError(f"unknown adapter {name!r} (available: {avail})")
    return _REGISTRY[key]


def list_adapters() -> list[dict[str, object]]:
    ensure_loaded()
    return [
        {
            "name": a.name,
            "supports_read_only": a.supports_read_only,
            "isolation_level": a.isolation_level,
            "home_env_var": a.home_env_var,
        }
        for a in sorted(_REGISTRY.values(), key=lambda x: x.name)
    ]


__all__ = [
    "Adapter",
    "ENTRY_POINT_GROUP",
    "register_adapter",
    "get_adapter",
    "list_adapters",
]

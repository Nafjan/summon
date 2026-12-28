"""Ring 1: zero-cost environment setup, CLI discovery, and account registry.

STRICT BOUNDARY: summon_setup NEVER imports summon_core.runner (enforced by CI AST gate),
so discovery and health checks can never accidentally trigger a paid inference call.
"""

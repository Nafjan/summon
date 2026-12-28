# Summon v4 (Alpha)

Lightweight, cross-vendor AI agent dispatcher and verifiable fleet kernel. Zero runtime dependencies (Python 3.10+ stdlib only). Built fresh on branch `v4`; v3.9.0 remains untouched on `main`.

## Design Principles

1. **Store owns truth.** One local SQLite WAL database (`task`, `attempt`, `message`, `lease`, `gate_receipt`, `claim`, `event`, `account`). Checkpoints are generated views (≤ 8 KB), never append-logs.
2. **Runs, not residents.** Headless turns with stdin/file prompt delivery, OS process-tree containment (Windows Job Object / POSIX process group), and silence clocks.
3. **Gate runs the check.** "Done" is an exit code on an exact commit SHA written by Summon — never agent prose.
4. **Integration sets the speed.** Atomic pre-dispatch WIP backpressure and aging priority keep makers from outrunning review and merge.
5. **Context-window lean.** `SKILL.md` is ≤ 35 lines; detailed topics load on demand via `summon guide <topic>`; outputs are compact by default (`summary` ≤ 300 chars + `log_path`).

## Ring Architecture

| Ring | Package | Responsibility | Hard CI Cap |
|---|---|---|---:|
| **Ring 0** | `src/summon_core/` | 6 primitives: `store`, `proc`/`runner`, `lease`, `capacity`, `mail`, `gate` | ≤ 8,000 LOC |
| **Adapters** | `src/summon_adapters/` | Built-in `claude`, `codex`, `agy`, `opencode` + `summon.adapters` entry points | ≤ 2,000 LOC (≤ 250 each) |
| **Ring 1** | `src/summon_setup/` | Zero-cost discovery & multi-account isolation (never imports `runner`) | ≤ 3,000 LOC |
| **Ring 2** | `src/summon_surfaces/` | Thin `cli`, `guide`, lean `mcp_server`, read-only `status_ro` | ≤ 2,000 LOC |

## 6 Core Verbs

```bash
summon run "Why does the import test fail?"
summon run --write "Fix the import test" --check "pytest -q tests/import"
summon task add build --write --check "pytest -q" --brief build.md
summon task add review --after build --not-vendor-of build --brief review.md
summon run --all
summon send 1 "Check the real entry point"
summon gate 1 --check "pytest -q"
summon capacity
summon status
```

## Progressive Disclosure

- `summon guide` — list short topic cards
- `summon guide fleet` — Level 2–3 waves, WIP backpressure, independent review
- `summon guide accounts` — multi-account isolation, free quota probes, auth expiry
- `summon guide council` — multi-vendor council recipe over `task` + `--after`
- `summon guide adapters` — built-in 4 adapters and pluggable entry-point contract
- `summon setup --dry-run` — zero-cost environment, CLI, and SQLite discovery
- `summon mcp` — ultra-lean stdio MCP server (`tools/list` < 2.5 KB)
- `summon status --serve-ro --bind 127.0.0.1:8787` — read-only phone/web cockpit

## Development

```bash
pip install -e .
python tools/ci_gates.py
pytest -q tests/
```

Legacy v3.9.0 lives on branch `main`.

---
name: summon
description: Lightweight cross-vendor AI dispatcher & verifiable fleet kernel (claude, codex, agy, opencode + plugins).
---

# Summon v4

Use the `summon` CLI directly (compact output by default; `--json` for structured envelopes; `--stdin` or `--prompt-file` for long prompts).

## Core 6 Verbs
- `summon run "question"` — read-only, best eligible account
- `summon run --write "task" --check "pytest -q"` — isolated worktree + Summon-verified exit code
- `summon task add <title> --write --check "<cmd>" [--after ID] [--not-vendor V]`
- `summon run --all [--max N]` — execute queued wave with WIP backpressure & aging
- `summon send <task_id> "<=500 chars>"` — addressed mail delivered on next turn
- `summon gate <task_id> --check "<cmd>"` | `--merge` | `--claim-id ID`
- `summon capacity` | `summon status [--show ID --full] [--serve-ro]`

## Outer Commands
- `summon setup [--dry-run] [--install CLI]` — zero-cost discovery & install preview
- `summon accounts list|add|check [--probe-quota]` — isolated multi-account registry
- `summon mcp` — lean stdio MCP server

## Progressive Disclosure (Load Only When Needed)
Do NOT preload guides. Fetch one card only when relevant:
- `summon guide fleet` — waves, WIP limits, independent review
- `summon guide accounts` — isolation, free quota probes, auth expiry
- `summon guide council` — multi-vendor council recipe over `task` + `--after`
- `summon guide adapters` — built-ins (`claude`, `codex`, `agy`, `opencode`) + custom entry points

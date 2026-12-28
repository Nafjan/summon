---
name: summon
description: Lightweight cross-vendor AI dispatcher & verifiable fleet kernel (claude, codex, agy, opencode + plugins).
---

# Summon v4

Use `summon` CLI directly (compact output; `--json` for envelopes; `--stdin` or `--prompt-file` for long prompts). Omit `--model` to inherit each CLI's native default.

## Core 6 Verbs
- `summon run [--write --check "<cmd>"] [--resumable] [--live-steer] "task"`
- `summon task add|import|list|stop|cancel|assign|hold|release|reply|accept|due`
- `summon run --all [--max N]` — queued wave with WIP cap & aging
- `summon send <id> "<=500 chars>" [--now]` — next-turn mail or live mid-turn steer
- `summon gate <id> --check "<cmd>"` | `--merge` | `--claim-id ID`
- `summon capacity` | `summon status [--since N] [--show ID --events N] [--watch ID] [--serve-ro]`

## Outer Commands
- `summon setup [--dry-run] [--install CLI] [--canary CLI --apply]`
- `summon accounts list|add|check [--probe-quota]`
- `summon mcp` — ultra-lean stdio MCP server

## Progressive Disclosure (Load One Card Only When Needed)
- `summon guide steer` — steering tree, `next_actions`, resume vs fresh, dirty trees
- `summon guide troubleshoot` — 7-step self-help, Symptom->Fix, crash/reboot recovery
- `summon guide orchestrate` — compaction hygiene, due-queries, review loops, conductors
- `summon guide fleet` — waves, WIP limits, independent review
- `summon guide accounts` — isolation, free quota probes, model freshness
- `summon guide council` — multi-vendor council recipe
- `summon guide adapters` — built-ins + pluggable entry points

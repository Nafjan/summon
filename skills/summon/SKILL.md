---
name: summon
description: Lightweight cross-vendor AI dispatcher & verifiable fleet kernel (claude, codex, agy, opencode + plugins).
---

# Summon v4

Use `summon` CLI directly (`--json --brief` sparse output; `--stdin`/`--prompt-file` long prompts). Omit `--model` to inherit CLI defaults.

## Core 6 Verbs
- `summon run [--write --check "<cmd>"] [--resumable] [--live-steer] "task"`
- `summon task add|import|list|stop|cancel|assign|hold|release|reply|accept|due`
- `summon run --all [--max N]` — queued wave (WIP cap & aging)
- `summon send <id> "<=500 chars>" [--now]` — mail or live steer
- `summon gate <id> --check "<cmd>"` | `--merge` | `--claim-id ID`
- `summon capacity` | `summon status [--since N] [--show ID] [--watch ID] [--serve-ro [--conversations]]`

## Routing & Scaling
- **Native-first:** Use host native subagents for same-host models when no cross-vendor check, account pool, worktree gate, or `summon status` tracking is needed.
- **Models:** Omit `--model` for live defaults; match `--effort`/tier to risk; check `summon accounts check` before explicit IDs.
- **Auto-scale:** 1 agent (small/coupled); auto 2–5 (or 6–15 disjoint slices + `--check` + RAM); ask >15, shared edits, or PAYG spend.

## Outer & Guides (Load One Card Only)
- `summon setup [--dry-run] [--install CLI] [--canary CLI --apply]` | `summon accounts list|add|check` | `summon mcp`
- `summon guide steer|troubleshoot|orchestrate|fleet|accounts|council|adapters`

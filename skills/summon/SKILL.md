---
name: summon
description: Lightweight cross-vendor AI dispatcher & verifiable fleet kernel (claude, codex, agy, opencode + plugins).
---

# Summon v4

Use `summon` CLI directly (compact output; `--json --brief` for sparse envelopes; `--stdin` or `--prompt-file` for long prompts). Omit `--model` to inherit each CLI's native default.

## Core 6 Verbs
- `summon run [--write --check "<cmd>"] [--resumable] [--live-steer] "task"`
- `summon task add|import|list|stop|cancel|assign|hold|release|reply|accept|due`
- `summon run --all [--max N]` — queued wave with WIP cap & aging
- `summon send <id> "<=500 chars>" [--now]` — next-turn mail or live mid-turn steer
- `summon gate <id> --check "<cmd>"` | `--merge` | `--claim-id ID`
- `summon capacity` | `summon status [--since N] [--show ID] [--watch ID] [--serve-ro [--conversations]]`

## Routing & Scaling
- **Native-first:** Use your host's native subagent for same-host models when no cross-vendor independence, multi-account pool, worktree gate, or unified `summon status` tracking is needed.
- **Models:** Omit `--model` to inherit live defaults; match `--effort`/tier to risk and check `summon accounts check` before passing explicit IDs.
- **Auto-scaling:** Stay 1 agent for small/coupled work; auto-fan-out 2–5 (or 6–15 disjoint batch slices with `--check` and RAM headroom); ask before >15 agents, overlapping edits, or paid overflow.

## Outer Commands & Progressive Disclosure (Load One Card Only)
- `summon setup [--dry-run] [--install CLI] [--canary CLI --apply]` | `summon accounts list|add|check` | `summon mcp`
- `summon guide steer|troubleshoot|orchestrate|fleet|accounts|council|adapters`

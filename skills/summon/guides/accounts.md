# Accounts (Multi-Account & Quotas)

Credentials stay in vendor dirs — never SQLite or repos.

## Commands (0 Inference)
```bash
summon accounts add claude-a --cli claude --home ~/.claude-a --slots 2
summon accounts add codex-a --cli codex --home ~/.codex-a --slots 3
summon accounts check --probe-quota
summon setup --dry-run
```

## Model & Route Hints
- CLI-only prompt (`claude`, `codex`, `agy`): omit `--model` to inherit live defaults; run `summon accounts check` (0 credits) first.
- **Family->route (no version pins):** Google (`Neon`/`Hydrogen`/`Carbon`/`Helium`/`Argon`) -> native AGY or `agy`; OpenAI (`Astra`/`Luna`/`Terra`/`Sol`) -> `codex`; Anthropic (`Fable`/`Opus`/`Sonnet`/`Haiku`) -> `claude`; Moonshot (`Kimi`) -> `kimi`.
- **Effort:** low/medium for routine bulk; flagship default + high/xhigh for architecture, debugging, or final review.

## Isolation & Safety
- **Verified:** `claude` (`CLAUDE_CONFIG_DIR`), `codex` (`CODEX_HOME` + file store). **Experimental:** `agy` (home binding), `opencode` (XDG dirs).
- **Overlap blocked:** No shared homes across aliases (OAuth refresh safety); symlinks, junctions, and in-tree paths rejected.
- **Quota/auth:** Codex probes `app-server` 5h+weekly (`unknown`, never `100%`). Expired auth holds the *account*, not the task.
- **Freshness:** `setup`/`capacity` warns on drifted or >30d stale pins.

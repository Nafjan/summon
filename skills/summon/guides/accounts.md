# Accounts Guide (Multi-Account & Quotas)

Credentials stay in each vendor's own directory — never in SQLite or repos.

## Commands (Zero Inference Calls)
```bash
summon accounts add claude-a --cli claude --home ~/.claude-a --slots 2
summon accounts add codex-a --cli codex --home ~/.codex-a --slots 3
summon accounts check --probe-quota
summon setup --dry-run
```

## Sensible Model & Route Selection
- When the user names only CLIs (`claude`, `codex`, `agy`), omit `--model` to inherit each CLI's live default; run `summon accounts check` (0 credits) to inspect active accounts and defaults.
- **Family to route (no hardcoded version pins):** Google (`Neon`/`Hydrogen`/`Carbon`/`Helium`/`Argon`) -> native AGY subagent (or `agy --write`); OpenAI (`Astra`/`Luna`/`Terra`/`Sol`) -> `codex`; Anthropic (`Fable`/`Opus`/`Sonnet`/`Haiku`) -> `claude`; Moonshot (`Kimi`) -> `kimi`.
- **Match effort/tier to risk:** use low/medium or lighter defaults for routine bulk work; flagship default + high/xhigh effort for architecture, debugging, or final review.

## Isolation & Safety Rules
- **Verified (v1):** `claude` (`CLAUDE_CONFIG_DIR`), `codex` (`CODEX_HOME` + file credential store).
- **Experimental (verify per OS):** `agy` (explicit home binding), `opencode` (private XDG dirs).
- **Overlap blocked:** Two aliases cannot share the same home directory (prevents OAuth refresh-token invalidation). Symlinks, junctions, and in-tree paths are rejected.
- **Free quota probes:** Codex uses unpinned `codex app-server` (`account/rateLimits/read`), tracking **both** 5h and weekly windows per account. Unknown stays `unknown`, never `100%`.
- **Auth expiry:** Expired logins hold the *account*, not the task (safe class tasks fall back cleanly).
- **Model freshness:** Omit `--model` to inherit each CLI's native default. `setup`/`capacity` warns if a pinned model drifts or goes stale (>30d).

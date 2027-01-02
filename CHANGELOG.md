# Changelog

All notable changes to Summon are documented in this file.

## [4.0.0] - 2027-01-02

Complete ground-up rebuild of Summon as a dependency-free cross-vendor AI dispatcher and verifiable fleet kernel. Legacy v3.9.0 is preserved at tag `v3.9.0` and branch `v3-legacy`.

### Added
- **Ring-isolated stdlib architecture** (Python 3.10+, zero runtime dependencies, CI budget `<= 15,000` LOC across 4 rings: `summon_core <= 9,500`, `summon_adapters <= 2,000`, `summon_setup <= 3,000`, `summon_surfaces <= 2,000`).
- **6 core verbs** (`run`, `task`, `send`, `gate`, `capacity`, `status`) + **4 outer commands** (`setup`, `accounts`, `guide`, `mcp`).
- **SQLite single source of truth** (schema rev 5 — WAL with `synchronous=FULL` on eligible SQLite ≥ 3.51.3, `DELETE` fallback on older builds) storing tasks, attempts, messages, leases, gate receipts, claims, events, accounts, and clean operator/agent `dialogue`.
- **OS process-tree containment**: Windows Job Objects, Linux `systemd-run --user --scope` with `/proc` death verification (fail-closed when containment is required), and POSIX process groups on macOS.
- **6 built-in adapters + plugin entry points** (`summon.adapters`): `claude`, `codex`, `agy`, `opencode`, `kimi`, and `openai-compat`.
- **Enforced read-only `agy`** via session-only `--settings` deny rules (`write_file(*)`, `command(*)`, `mcp(*)`, `execute_url(*)`, `read_url(*)`), leaving user settings untouched.
- **Multi-account isolation & zero-cost onboarding**: `accounts add|list|check|reauth`, overlap/symlink/in-tree guards, `codex app-server` dual-window (5h + weekly) quota probes, `agy usage --json`, `claude auth status`, consent-gated `setup --install` / `--install-skill` (argv-only, no `curl|sh`), `setup --canary --apply`, `setup --advise`, `setup --doctor`, and model-pin freshness warnings.
- **Fleet scheduling & live steering**: WIP backpressure (`max_unread_results=10`), aging priority (+1 per 15m waiting; every 4th slot oldest ordinary job), live mid-turn/next-turn steering (`send --now`), two-type holds (quota brakes with substitute route vs. `MANUAL_REQUIRED`), and served-vendor independence (`--not-vendor` / `--not-vendor-of`).
- **Verification gates & fault bisection**: exact commit-SHA `gate_receipt` records, `gate --merge`, `gate --fault` bisection, and `ruling_rev` invalidation on `task reply`.
- **Read-only cockpit (`status --serve-ro`)**: strict CSP, loopback-only opt-in `--conversations` view (clean user/operator/assistant dialogue without raw tool logs), resource/account/hotspot panels, and zero raw log access.
- **Context-window lean surfaces**: `< 10 KB` progressive-disclosure pointer skill (`SKILL.md < 2 KB`, topic cards via `summon guide`), sparse `--json --brief` envelopes, and ultra-lean stdio MCP server (`tools/list < 2.5 KB`).
- **Release hygiene**: MIT `LICENSE`, cross-OS GitHub Actions CI matrix (`ubuntu-latest`, `windows-latest`, `macos-latest` on Python 3.10 & 3.13), and updated `assets/banner.svg`.

### Fixed
- Atomic pre-write session & `cleanup_unverified` persistence in `runner.py` and `live_codex.py` closes the 2-connection session reservation race before lease/pin writes.
- Linear-time secret redaction in `digest.py`: truncates before scanning, bounds regex quantifiers, catches quoted JSON secrets and truncated PEM keys, protects secrets straddling the cutoff, and leaves ordinary prose after `"basic"`/`"token"` and names like `"disk-usage-report"` intact.
- POSIX `0700` dirs (`store`, `logs`, `w`) and `0600` files (`summon.db`, `-wal`, `-shm`, attempt & gate `.log` files), including tightening existing stores on writable open.
- Strict public allowlist on ordinary `/status.json` (`--conversations` off) hides session refs, worktree paths, raw account aliases, and hold targets; added `SUMMON_STORE_DIALOGUE=0` opt-out for dialogue storage.
- Excluded Codex stderr fallback on message-less success and Agy `step_update` events lacking explicit `agent_response` type / non-error state from assistant dialogue.
- Python 3.10 TOML fallback in `capacity.py` now parses multiline strings (`"""`/`'''`) and hexadecimal/octal/binary integer literals (`0x10000`).
- `accounts reauth` for `agy` now emits `agy login` (instead of `agy auth login`).
- `tests/conftest.py` isolates `SUMMON_ACCOUNTS_FILE` so host account registries cannot leak into unit tests.
- Windows `process_birth_token()` no longer falls through to `os.kill(pid, 0)`.

### Breaking Changes (from v3.9.0)
- Replaced legacy v3 script layout (`skills/summon/scripts/*`) with the packaged `summon` CLI and 4-ring `src/` layout.
- Replaced flat JSON/log run directories with a single SQLite WAL store (`.summon/summon.db`).
- Removed hard-pinned agent model definitions in favor of inheriting each CLI's live default with freshness checks.

## [3.9.0] - Legacy

Preserved at Git tag `v3.9.0` and branch `v3-legacy` for existing v3 workflows.

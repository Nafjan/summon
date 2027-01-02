<p align="center">
  <img src="assets/banner.svg" alt="summon v4 — cross-vendor AI dispatcher and verifiable fleet kernel" width="880">
</p>

<h1 align="center">Summon v4</h1>

<p align="center"><b>Cross-vendor AI dispatcher &amp; verifiable fleet kernel.</b><br>Zero runtime dependencies · 6 core verbs · SQLite WAL truth · OS-contained waves.</p>

<p align="center">
  <a href="https://github.com/Nafjan/summon/actions/workflows/ci.yml"><img src="https://github.com/Nafjan/summon/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/deps-stdlib_only-brightgreen.svg" alt="stdlib only">
  <img src="https://img.shields.io/badge/adapters-6_%2B_plugins-8B5CF6.svg" alt="6 adapters + plugins">
  <img src="https://img.shields.io/badge/mcp_tools%2Flist-%3C_2.5_KB-22D3EE.svg" alt="MCP tools/list < 2.5 KB">
</p>

---

## Why Summon v4

Summon v4 is a ground-up rebuild designed to scale cleanly from **one read-only question** to a **multi-vendor council** to **parallel OS-contained agent waves** — without inflating the calling agent's context window.

- **Store owns truth.** One local SQLite database (`.summon/summon.db`, schema rev 5 — WAL with `synchronous=FULL` on SQLite ≥ 3.51.3, `DELETE` fallback on older builds) tracks tasks, attempts, messages, leases, gate receipts, claims, events, accounts, and clean operator/agent `dialogue`.
- **Runs, not residents.** Headless turns deliver prompts via stdin or `--prompt-file`, run inside OS process-tree containment (Windows Job Objects, Linux `systemd-run --user --scope`, POSIX process groups on macOS), and enforce silence clocks.
- **Gate runs the check.** "Done" is an exit code recorded by Summon against an exact commit SHA — never agent prose.
- **Integration sets the speed.** Atomic pre-dispatch WIP backpressure (`max_unread_results=10`) and aging fairness keep makers from outrunning review and merge.
- **Context-window lean.** The entire pointer skill is **&lt; 10 KB** (`SKILL.md` &lt; 2 KB); topic cards load on demand via `summon guide <topic>`; MCP `tools/list` is **&lt; 2.5 KB** on the wire.
- **Zero version drift.** Omit `--model` to inherit each CLI's live default; Summon warns on drifted or stale (&gt;30d) pins.

---

## Architecture

```mermaid
flowchart LR
    H["Host CLI / IDE / MCP\n(Claude, Codex, AGY, Cursor, Terminal)"]
    S["Ring 2: Surfaces\ncli · guide · mcp (&lt;2.5 KB) · status_ro"]
    C["Ring 0: Core Kernel\nstore (WAL) · proc/runner · lease\ncapacity · mail · gate"]
    A["Adapters + Entry Points\nclaude · codex · agy · opencode\nkimi · openai-compat · plugins"]
    O["Ring 1: Setup\ndetect · accounts · installer\ncanary · advisor · doctor"]
    D["Read-Only Cockpit\n127.0.0.1:8787\nopt-in --conversations"]

    H --> S
    S --> C
    S --> O
    C --> A
    C -. read-only .-> D
```

| Ring | Package | Responsibility | Hard CI Cap |
|---|---|---|---:|
| **Ring 0** | `src/summon_core/` | 6 primitives: `store`, `proc`/`runner`, `lease`, `capacity`, `mail`, `gate` | ≤ 9,500 LOC |
| **Adapters** | `src/summon_adapters/` | 6 built-in adapters + `summon.adapters` entry points | ≤ 2,000 LOC (≤ 250 each) |
| **Ring 1** | `src/summon_setup/` | Zero-cost discovery, multi-account registry, consent-gated installer (never imports `runner`) | ≤ 3,000 LOC |
| **Ring 2** | `src/summon_surfaces/` | Thin `cli`, `guide`, stdio `mcp_server`, strictly read-only `status_ro` | ≤ 2,000 LOC |

Total codebase is enforced by `tools/ci_gates.py` at **≤ 15,000 LOC** with zero external runtime dependencies.

---

## Quickstart (3 Steps)

### 1. Install

```bash
pip install git+https://github.com/Nafjan/summon.git@v4.0.0
```

For local development:

```bash
git clone --branch v4.0.0 https://github.com/Nafjan/summon.git
cd summon
pip install -e .
```

### 2. Discover your environment & install the pointer skill (0 credits)

```bash
summon setup --dry-run
summon setup --install-skill all --apply
```

Once `v4` is on `main`, you can also install the skill via `npx skills add Nafjan/summon`.

### 3. Run your first tasks

```bash
# Single read-only turn (inherits CLI default model)
summon run --cli claude "Why does the import test fail?"

# Enforced read-only turn on agy (session-only --settings deny rules)
summon run --cli agy "Review src/auth.py for edge cases"

# Isolated writable worktree turn with an executable verification gate
summon run --write --check "pytest -q tests/test_auth.py" "Fix the token expiry bug"

# Queued build + independent cross-vendor review wave
summon task add build --write --check "pytest -q" --prompt-file build.md
summon task add review --role review --after 1 --not-vendor-of 1 --prompt-file review.md
summon run --all --max 4
```

> **Linux requirement:** Write, resumable, live-steer, and session tasks require an active `systemd --user` manager with cgroup v2 (`systemd-run --user --scope`). Summon fails closed when containment is required and unavailable.

---

## Built-In Adapters & Enforced Read-Only

| Adapter | Read-Only Enforced | Isolation Level | Free Auth / Quota Probe |
|---|---|---|---|
| `claude` | Yes (`--tools` + `--permission-mode plan`) | `verified` | `claude auth status` (`loginExpiresAt`) |
| `codex` | Yes (`-s read-only`) | `verified` | `codex app-server` (5h + weekly windows) |
| `agy` | Yes (session `--settings` deny rules) | `experimental` | `agy usage --json` (5h + weekly windows) |
| `opencode` | Yes (deny-by-default `OPENCODE_PERMISSION`) | `experimental` | `opencode auth list --pure` |
| `kimi` | No (`--write` isolated worktree only) | `experimental` | `kimi doctor` (login unverified) |
| `openai-compat` | Yes (text-only HTTP child) | `verified` | Endpoint-dependent (`allow_payg` guard) |

> **Why `agy` uses `--settings` instead of `--mode plan`:** On current `agy` releases, `--mode plan` prepends a `/plan` prompt prefix but does not block file edits or shell commands when global settings use `always-proceed`. Summon passes a session-only `--settings` JSON object (never saved to disk) that denies `write_file(*)`, `command(*)`, `mcp(*)`, `execute_url(*)`, and `read_url(*)` while allowing workspace reads — and fails closed on older binaries that do not support `--settings`.

### Adding Custom Adapters (≤ 250 LOC)

Implement the `Adapter` protocol from `summon_adapters.base` (`build_command`, `parse_output`, `probe_auth`, `probe_quota`) and register it via `pyproject.toml`:

```toml
[project.entry-points."summon.adapters"]
my_cli = "my_pkg.adapter:create_adapter"
```

Required invariants: deliver prompts via `stdin_text`, validate selectors with `validate_selector()`, compute `served_vendor` with `canonical_vendor(served_model)`, and set `proof="reported"` only when the provider explicitly reports the served model.

---

## Command Reference

Summon exposes **6 core verbs** and **4 outer commands** (checked for CLI/MCP parity in `tools/ci_gates.py`).

### Core 6 Verbs

| Command | Key Flags | Purpose |
|---|---|---|
| `summon run` | `--prompt-file`, `--stdin`, `--write`, `--check CMD`, `--red-first`, `--cli`, `--account`, `--model`, `--effort`, `--exact-model`, `--role`, `--not-vendor`, `--not-vendor-of ID`, `--after ID`, `--parent ID`, `--resumable`, `--live-steer`, `--resume-ref`, `--due-min`, `--all`, `--max N`, `--full`, `--json` | Run a single turn or execute a queued wave (`--all`) |
| `summon task` | Actions: `add`, `import`, `list`, `ack`, `requeue`, `stop`, `cancel`, `assign`, `hold`, `release`, `reply`, `accept`, `reconcile`, `due` (`--fresh`, `--resume`, `--quota-brake`, `--substitute`, `--until-min`, `--owner`, `--approve-once`, `--due-min`, `--priority`) | Manage task graph, holds, rulings, and lifecycle |
| `summon send <id> "<body>"` | `--sender`, `--now`, `--cwd`, `--json` | Send ≤ 500-char mail (or live/next-turn steer with `--now`) |
| `summon gate [id]` | `--check CMD`, `--merge`, `--target BRANCH`, `--require-review`, `--fault CMD`, `--good SHA`, `--claim-id ID`, `--json` | Run verification gates, merge gated worktrees, bisect faults, or inspect claims |
| `summon capacity` | `--cwd`, `--json` | Report RAM headroom, account slots, WIP usage, and SQLite WAL safety |
| `summon status` | `--show ID`, `--events N`, `--since SEQ`, `--watch ID`, `--full`, `--brief`, `--serve-ro`, `--conversations`, `--bind HOST:PORT`, `--json` | Exception-first cockpit, event cursor diff, live log watch, or read-only web UI |

### Outer 4 Commands

| Command | Key Flags | Purpose |
|---|---|---|
| `summon setup` | `--dry-run`, `--doctor`, `--probe-quota`, `--canary CLI`, `--account`, `--model`, `--effort`, `--install CLI`, `--install-skill {agents,claude,codex,cursor,agy,all}`, `--apply`, `--yes`, `--advise`, `--workload`, `--budget`, `--json` | Zero-cost discovery, diagnostics, consent-gated installs (argv-only, no `curl\|sh`), canaries, and advisor |
| `summon accounts` | `list` \| `add ALIAS --cli CLI --home DIR [--slots N]` \| `check [--probe-quota]` \| `reauth ALIAS` | Manage isolated multi-account directories (blocks overlaps, symlinks, junctions, and in-tree homes) |
| `summon guide [topic]` | `steer`, `troubleshoot`, `orchestrate`, `fleet`, `accounts`, `council`, `adapters` | Load one short topic card on demand |
| `summon mcp` | — | Start the ultra-lean concurrent stdio JSON-RPC MCP server (`tools/list` &lt; 2.5 KB) |

---

## Multi-Account Onboarding & Isolation

```bash
# Register isolated credential homes (never stored in SQLite or repos)
summon accounts add claude-personal --cli claude --home ~/.claude-personal --slots 2
summon accounts add codex-work --cli codex --home ~/.codex-work --slots 3

# Zero-cost auth, model-default, and quota check
summon accounts check --probe-quota

# Print the exact isolated re-auth command (dry-run; never reads tokens)
summon accounts reauth agy-default

# Consent-gated CLI install preview (add --apply --yes to execute)
summon setup --install codex
```

---

## Fleet Operations, Live Steering & Gates

- **Auto-scaling guidance:** Stay **1 agent** for small/coupled work; **2–5** for disjoint slices, maker + reviewer, or councils; **6–15** only for disjoint batch slices with `--check` and RAM headroom; ask before **&gt;15** agents, shared architecture edits, or paid overflow.
- **WIP backpressure & aging:** Makers pause when unread + reserved results hit `max_unread_results=10`, keeping reviewers and mergers fed. Waiting priority increases `+1` every 15 minutes; every 4th slot picks the oldest ordinary job.
- **Served-vendor independence:** `--not-vendor` and `--not-vendor-of` inspect the *reported* served model vendor, never just the CLI name (e.g., `agy` serving Claude resolves to `anthropic`).
- **Two-type holds:** Quota brakes require a `--substitute` route; security, auth, pin, and spend holds halt with `MANUAL_REQUIRED`.
- **Steering & recovery:** `summon send <id> "<note>" --now` steers live (`claude`) or queues next-turn (`agy`). Use `summon task stop <id> --fresh` after repeated faults, compactions, or model changes.
- **Gate & ruling integrity:** `summon task reply` bumps `ruling_rev`, invalidating prior `PASS` verdicts until `summon gate` re-runs on the exact commit SHA.

---

## Read-Only Dashboard & Conversations

```bash
# Cockpit with RAM, account slots, tasks, hotspots, and active holds
summon status --serve-ro --bind 127.0.0.1:8787

# Opt-in loopback-only clean conversation viewer (no tool noise or raw logs)
summon status --serve-ro --conversations --bind 127.0.0.1:8787
```

`status_ro.py` is statically enforced by `tools/ci_gates.py` to open SQLite with `read_only=True`, define zero mutating HTTP handlers, enforce strict CSP, restrict ordinary `/status.json` responses to an explicit public allowlist (no session refs, worktree paths, raw account aliases, or hold targets), and never open or serve raw log files. Clean dialogue rows are stored locally inside `.summon/summon.db` (owner-only `0700` dirs / `0600` DB & logs on POSIX) so `--conversations` can render them; set `SUMMON_STORE_DIALOGUE=0` to disable dialogue recording completely.

---

## Context-Window Efficiency & MCP

- `skills/summon/SKILL.md` is **≤ 40 lines / 2,000 bytes**; the entire 8-file pointer skill is **&lt; 10 KB**.
- `summon status --json --brief` strips null envelope keys for lean polling.
- `summon mcp` exposes the 6 core verbs + `summon_guide` with a serialized `tools/list` payload strictly **&lt; 2,500 bytes**.

---

## Platform & Containment Matrix

| Platform | Containment Backend | Status |
|---|---|---|
| **Windows** | Win32 Job Objects (`KILL_ON_JOB_CLOSE`) | Verified |
| **Linux** | `systemd-run --user --scope` (cgroup v2) + `/proc` death verification | Verified |
| **macOS** | POSIX process groups (`setsid` / `killpg`) | Best-effort (CI-tested) |

---

## Migrating from v3.9.0

Legacy v3.9.0 remains preserved at tag **`v3.9.0`** and branch **`v3-legacy`**.

| v3.9.0 | v4.0.0 |
|---|---|
| `skills/summon/scripts/run_subagent.py` | `summon run` (installed CLI or `summon mcp`) |
| Flat per-run JSON/log directories | Single SQLite WAL store (`.summon/summon.db`) |
| Bundled reference manual in skill dir | `< 10 KB` pointer skill + `summon guide <topic>` |
| Pinned agent model definitions | Inherit each CLI's live default + freshness warnings |

---

## Development & CI

```bash
pip install -e . "pytest>=8,<9"
python tools/ci_gates.py
python -m pytest -q
```

GitHub Actions (`.github/workflows/ci.yml`) runs both `tools/ci_gates.py` and `pytest -q` across `ubuntu-latest`, `windows-latest`, and `macos-latest` on Python `3.10` and `3.13`.

## License

[MIT](LICENSE) — Copyright (c) 2026 Yousef AlNafjan.

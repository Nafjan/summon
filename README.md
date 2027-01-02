<p align="center">
  <img src="assets/banner.svg" alt="summon v4 — cross-vendor AI dispatcher and verifiable fleet kernel" width="880">
</p>

<h1 align="center">Summon v4</h1>

<p align="center">
  <b>Use all of your AI coding CLIs together — from one tool, with your existing subscriptions, and verified proof instead of guesswork.</b><br>
  Zero runtime dependencies · 6 core verbs · Isolated git worktrees · Test gates · Read-only cockpit.
</p>

<p align="center">
  <a href="https://github.com/Nafjan/summon/actions/workflows/ci.yml"><img src="https://github.com/Nafjan/summon/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/Nafjan/summon/releases/tag/v4.0.0"><img src="https://img.shields.io/badge/release-v4.0.0-7C3AED.svg" alt="Release v4.0.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/deps-stdlib_only-brightgreen.svg" alt="stdlib only">
  <img src="https://img.shields.io/badge/adapters-6_%2B_plugins-8B5CF6.svg" alt="6 adapters + plugins">
  <img src="https://img.shields.io/badge/mcp_tools%2Flist-%3C_2.5_KB-22D3EE.svg" alt="MCP tools/list < 2.5 KB">
</p>

<p align="center">
  <a href="#what-you-actually-get">Why Summon</a> ·
  <a href="#60-second-setup">60-Second Setup</a> ·
  <a href="#real-world-workflows">Real Workflows</a> ·
  <a href="#multi-account-pooling-quotas--zero-drift-models">Multi-Account</a> ·
  <a href="#live-read-only-cockpit--privacy">Live Cockpit</a> ·
  <a href="#supported-clis-local-models--plugins">Adapters</a> ·
  <a href="#command-cheat-sheet">CLI Reference</a> ·
  <a href="#architecture--safety-guarantees">Architecture</a>
</p>

---

## What You Actually Get

If you pay for Claude Code, Codex, Antigravity (`agy`), OpenCode, Kimi — or run local models via Ollama/LM Studio/vLLM — they normally live in separate tabs with no shared state, no cross-checking, and no way to safely run several at once. **Summon turns them into one coordinated team:**

- **Use every subscription you already pay for (zero markup).** Summon launches the native CLI binaries already logged in on your machine (`claude`, `codex`, `agy`, `opencode`, `kimi`, `openai-compat`, plus custom plugins). No proxy server, no token markup.
- **Scale from one question to parallel verified waves with the same 6 commands.** Start with a 10-second read-only second opinion, run a 3-vendor council, or dispatch a queue of isolated coding agents with dependencies (`--after`) and live steering.
- **True cross-vendor independence.** `--not-vendor-of <id>` checks the *reported served model vendor*, not just the CLI wrapper — so if `agy` happens to serve a Claude model, Summon still treats it as `anthropic`.
- **Proof, not prose.** Writable tasks (`--write`) run in isolated git worktrees. Summon itself runs your `--check` command on the exact clean commit SHA and records a receipt before `summon gate <id> --merge` allows a merge.
- **Multi-account pooling & free quota visibility.** Register separate personal/work homes, check auth and dual-window quotas (5h + weekly) with **0 model tokens**, auto-cooldown rate-limited accounts, and never get stuck on stale hardcoded model pins.
- **Teaches your AI IDE without bloating context.** The entire pointer skill is **&lt; 10 KB** (`SKILL.md` &lt; 2 KB); topic cards load on demand via `summon guide`. The stdio MCP server (`summon mcp`) sends **&lt; 2.5 KB** on `tools/list`.
- **Live visibility & OS-contained safety.** Watch everything in a read-only browser cockpit (`127.0.0.1:8787`) with optional clean conversations. Every worker runs under OS process-tree containment (Windows Job Objects, Linux `systemd-run --user --scope`, macOS process groups) so stopping a task kills its whole tree.

```mermaid
flowchart LR
    U["Your Terminal or AI IDE\n(Claude, Codex, AGY, Cursor)"]
    M["One Question\nRead-only 2nd opinion"]
    C["Multi-Vendor Council\nParallel seats + synthesis"]
    W["Parallel Wave\nIsolated git worktrees"]
    G["Gate & Review\nExact SHA --check\n+ different served vendor"]
    O["Verified Commit\n+ Read-Only Cockpit"]

    U --> M
    U --> C
    U --> W
    W --> G
    C --> O
    M --> O
    G --> O
```

---

## 60-Second Setup

### Step 1 — Install Summon (zero dependencies, Python 3.10+)

```bash
pip install git+https://github.com/Nafjan/summon.git@v4.0.0
```

Or track the latest `main` release:

```bash
pip install git+https://github.com/Nafjan/summon.git
```

For local development:

```bash
git clone --branch v4.0.0 https://github.com/Nafjan/summon.git
cd summon
pip install -e .
```

### Step 2 — Discover your CLIs & teach your host AI (0 credits)

```bash
# Scan machine RAM, SQLite safety, and installed CLIs without spending a single token
summon setup --dry-run

# Install the tiny <10 KB pointer skill into Claude, Codex, Cursor, Antigravity & ~/.agents
summon setup --install-skill all --apply
```

Example `summon setup --dry-run` output:

```text
Machine: windows 16c · RAM 18432MB free
SQLite:  3.51.3 (wal_reset_safe=True)
CLIs:    claude, codex, agy, opencode  (0 model calls, 0 credits)
Hint:    run `summon accounts add` to isolate multiple accounts or `summon setup --advise`
```

Prefer `npx` for skill installation? That works directly on `main`:

```bash
npx skills add Nafjan/summon
```

**Optional — add Summon as an MCP server** (for MCP-enabled hosts like Claude Code, Codex, Cursor, or Antigravity):

```json
{
  "mcpServers": {
    "summon": {
      "command": "summon",
      "args": ["mcp"]
    }
  }
}
```

### Step 3 — Start using it (2 ways)

#### A. Hands-free from your AI agent *(recommended)*

Once the skill or MCP server is installed, just ask in plain English inside Claude Code, Codex, Antigravity, or Cursor:

- *"Ask Codex and `agy` read-only to review `src/auth.py` and compare what they catch."*
- *"Run a 3-vendor council on whether to split the queue service, then synthesize agreements and disagreements."*
- *"Build the retry fix in an isolated worktree with `pytest -q tests/test_retry.py`, have a different vendor review the commit, and stop before merging."*
- *"Check `summon capacity` and tell me which accounts have quota left."*

#### B. Directly from your terminal

Jump into the 5 progressive recipes in [Real-World Workflows](#real-world-workflows) below.

### Native Subagents vs. Summon

| Situation | Best Tool |
|---|---|
| Quick search/read using a model already inside your current IDE | Host's **native subagent** |
| Asking a **different vendor** (`codex` from Claude, `agy` from Codex, etc.) | **Summon** |
| Pooling multiple personal/work accounts with quota checks | **Summon** |
| Editable work in an isolated worktree gated by an exact-SHA `--check` | **Summon** |
| Parallel multi-agent waves tracked in SQLite + live cockpit | **Summon** |

---

## Real-World Workflows

### Recipe 1 — Instant Second Opinion (Read-Only)

Omit `--model` and Summon automatically inherits each CLI's live default.

```bash
# Ask Claude a read-only question
summon run --cli claude "Why does the import test fail on clean checkouts?"

# Ask Codex read-only
summon run --cli codex "List edge cases in our token refresh logic."

# Enforced read-only on agy (session-only --settings deny rules; leaves your settings intact)
summon run --cli agy "Review src/auth.py for race conditions."
```

### Recipe 2 — Multi-Vendor Council (3 Independent Seats + Synthesis)

Get independent viewpoints on the same prompt without leaking peers' answers to each other, then synthesize.

```bash
summon task add pos-claude --cli claude   --prompt-file question.md
summon task add pos-codex  --cli codex    --prompt-file question.md
summon task add pos-agy    --cli agy      --prompt-file question.md
summon task add synth --role synth --after 1 --after 2 --after 3 --cli claude \
  --prompt "Compare agreements, disagreements, and recommend one path."
summon run --all --max 4
```

### Recipe 3 — Verified Build + Cross-Vendor Review + Merge Gate

Summon creates an isolated git worktree, runs your `--check` command itself on the resulting commit SHA, blocks the reviewer unless its **reported served vendor** differs from task 1, and only merges green work.

```bash
summon task add fix-auth --write --check "pytest -q tests/test_auth.py" --prompt-file fix.md
summon task add review-auth --role review --after 1 --not-vendor-of 1 --prompt-file review.md
summon run --all --max 2

# Merge only when the gate receipt passes on the exact commit SHA
summon gate 1 --merge --target main --require-review
```

> **Linux requirement:** Write, resumable, live-steer, and session tasks require an active `systemd --user` manager with cgroup v2 (`systemd-run --user --scope`). Summon fails closed when containment is required and unavailable.

### Recipe 4 — Parallel Wave from a JSONL Manifest

Import an entire dependency graph in one atomic transaction, then run it with WIP backpressure and aging fairness.

```jsonl
{"id":"api","title":"Add retry endpoint","write":true,"check":"pytest -q tests/test_api.py","prompt":"Implement exponential backoff on /retry."}
{"id":"docs","title":"Document retry endpoint","write":true,"check":"python tools/check_docs.py","prompt":"Update docs for /retry."}
{"id":"rev","title":"Cross-vendor review","role":"review","after":["api","docs"],"not_vendor_of":"api","prompt":"Review the retry changes for edge cases."}
```

```bash
summon task import wave.jsonl
summon run --all --max 4
```

### Recipe 5 — Steer Live Workers & Watch Progress

```bash
# Watch the exception-first cockpit
summon status

# Stream live output from task 1
summon status --watch 1

# Send a live mid-turn steer (claude/codex) or next-turn steer (agy)
summon send 1 "Skip the refactor; only fix the timeout check." --now

# Stop cleanly and restart fresh after repeated faults or model changes
summon task stop 1 --fresh
```

Example `summon status` output:

```text
running 1 | needs you 0 | overdue 0 | oldest unread 0 min | store event 14
DECISIONS  0 required
AT RISK    0 failed/moved
UNREAD     2/10 · oldest 0 min
CLAIMS     0 STALE · 1 valid
CAPACITY   RAM 18432MB free · nominal
  t-1 [running] mode=live elig=- dirty=0 next=[wait,send 1 --now,task stop 1,task cancel 1]
```

---

## Multi-Account Pooling, Quotas & Zero-Drift Models

Keep personal, work, and team logins in isolated directories — credentials stay inside each vendor's own folder and are **never** stored in SQLite or your repo.

```bash
# Register isolated credential homes (blocks overlaps, symlinks, junctions, and in-tree paths)
summon accounts add claude-personal --cli claude --home ~/.claude-personal --slots 2
summon accounts add codex-work      --cli codex  --home ~/.codex-work      --slots 3

# Free auth, live default-model, and dual-window quota check (0 tokens)
summon accounts check --probe-quota

# Print the exact isolated re-auth command (dry-run; never reads tokens)
summon accounts reauth agy-default

# Consent-gated CLI install preview (add --apply --yes to execute; argv-only, no curl|sh)
summon setup --install codex

# Diagnostics, workload advisor, and single-turn smoke canary
summon setup --doctor
summon setup --advise --workload coding
summon setup --canary claude --apply
```

**No stale model pins.** Omit `--model` and Summon inherits whatever default each CLI is currently configured to use. If you pin an explicit model, `setup` and `capacity` warn when it drifts from the CLI default or ages past 30 days. Pass `--exact-model` to abort on mismatch instead of proceeding.

---

## Live Read-Only Cockpit & Privacy

Launch a zero-config browser dashboard to monitor RAM, account slots, quotas, active tasks, failure hotspots, and holds — refreshes automatically every 5 seconds.

```bash
# Cockpit without conversation bodies (safe public allowlist)
summon status --serve-ro --bind 127.0.0.1:8787

# Opt-in loopback-only clean conversation view (user/operator/assistant prose only)
summon status --serve-ro --conversations --bind 127.0.0.1:8787
```

**Built-in privacy & security guarantees:**

- `status_ro.py` is statically enforced by `tools/ci_gates.py` to open SQLite with `read_only=True`, define **zero** mutating HTTP handlers, enforce strict CSP, and never open or serve raw log files.
- With `--conversations` off, `/status.json` uses an explicit public allowlist — **no** session refs, worktree paths, raw account aliases, hold targets, prompts, or failed answer text.
- On POSIX hosts, state directories (`store`, `logs`, `w`) are restricted to `0700` and files (`summon.db`, `-wal`, `-shm`, attempt & gate logs) to `0600` (existing stores are tightened on writable open).
- Clean dialogue rows are redacted in linear time before storage in `.summon/summon.db`. Set **`SUMMON_STORE_DIALOGUE=0`** to disable dialogue capture completely.

---

## Supported CLIs, Local Models & Plugins

| Adapter | Read-Only Enforced | Isolation | Free Auth / Quota Probe | Steering |
|---|---|---|---|---|
| `claude` | Yes (`--tools` + `--permission-mode plan`) | `verified` | `claude auth status` (`loginExpiresAt`) | `live` |
| `codex` | Yes (`-s read-only`) | `verified` | `codex app-server` (5h + weekly windows) | `live` |
| `agy` | Yes (session `--settings` deny rules) | `experimental` | `agy usage --json` (5h + weekly windows) | `next_turn` |
| `opencode` | Yes (deny-by-default `OPENCODE_PERMISSION`) | `experimental` | `opencode auth list --pure` | `stop_resume` |
| `kimi` | No (`--write` isolated worktree only) | `experimental` | `kimi doctor` (login unverified) | `stop_resume` |
| `openai-compat` | Yes (text-only HTTP child) | `verified` | Endpoint-dependent (`allow_payg` guard) | `none` |

**Local models (Ollama, LM Studio, vLLM):** Use `openai-compat` with `SUMMON_OAI_BASE_URL` (defaults to `http://127.0.0.1:11434/v1`) and an explicit `--model`. Remote paid OpenAI-compatible endpoints are default-denied unless an account policy explicitly sets `allow_payg=true`.

<details>
<summary><b>Why <code>agy</code> uses session <code>--settings</code> instead of <code>--mode plan</code></b></summary>

On current `agy` releases, `--mode plan` prepends a `/plan` prompt prefix but does **not** block file edits or shell commands when global user settings use `always-proceed`. Summon passes a session-only `--settings` JSON object (never saved to disk) that denies `write_file(*)`, `command(*)`, `mcp(*)`, `execute_url(*)`, and `read_url(*)` while allowing workspace reads — and fails closed on older binaries that do not support `--settings`.
</details>

<details>
<summary><b>Adding a custom adapter plugin (&le; 250 LOC)</b></summary>

Implement the `Adapter` protocol from `summon_adapters.base` (`build_command`, `parse_output`, `probe_auth`, `probe_quota`) and register it via `pyproject.toml`:

```toml
[project.entry-points."summon.adapters"]
my_cli = "my_pkg.adapter:create_adapter"
```

Required invariants: deliver prompts via `stdin_text`, validate selectors with `validate_selector()`, compute `served_vendor` with `canonical_vendor(served_model)`, and set `proof="reported"` only when the provider explicitly reports the served model.
</details>

---

## Command Cheat Sheet

Summon exposes **6 core verbs** (mirrored in `summon mcp`) and **4 outer commands**.

### Core 6 Verbs

| Command | What It Does |
|---|---|
| `summon run` | Run one turn (read-only or `--write --check`) or drain a queued wave (`--all --max N`) |
| `summon task` | Manage tasks: `add`, `import`, `list`, `ack`, `requeue`, `stop`, `cancel`, `assign`, `hold`, `release`, `reply`, `accept`, `reconcile`, `due` |
| `summon send <id> "<body>"` | Send ≤ 500-char mail, or steer immediately with `--now` |
| `summon gate [id]` | Run verification checks, merge gated worktrees (`--merge`), bisect faults (`--fault`), or inspect claims (`--claim-id`) |
| `summon capacity` | Report free RAM, account slots, WIP usage, cost-per-verified-task, and SQLite WAL safety |
| `summon status` | Exception-first cockpit, event cursor diff (`--since`), checkpoint (`--show`), live watch (`--watch`), or read-only web UI (`--serve-ro`) |

### Outer 4 Commands

| Command | What It Does |
|---|---|
| `summon setup` | Zero-cost discovery (`--dry-run`), `--doctor`, `--probe-quota`, consent-gated `--install` / `--install-skill`, `--canary`, and `--advise` |
| `summon accounts` | Manage isolated multi-account homes (`list`, `add`, `check --probe-quota`, `reauth`) |
| `summon guide [topic]` | Load one short on-demand topic card (`steer`, `troubleshoot`, `orchestrate`, `fleet`, `accounts`, `council`, `adapters`) |
| `summon mcp` | Start the concurrent stdio JSON-RPC MCP server (`tools/list` &lt; 2.5 KB) |

<details>
<summary><b>Full flag reference</b></summary>

| Command | Key Flags |
|---|---|
| `summon run` | `--prompt-file`, `--stdin`, `--cwd`, `--write`, `--check CMD`, `--red-first`, `--cli`, `--account`, `--model`, `--effort`, `--exact-model`, `--role`, `--not-vendor`, `--not-vendor-of ID`, `--after ID`, `--parent ID`, `--resumable`, `--live-steer`, `--resume-ref`, `--due-min`, `--all`, `--max N`, `--full`, `--json` |
| `summon task` | Actions: `add`, `import`, `list`, `ack`, `requeue`, `stop`, `cancel`, `assign`, `hold`, `release`, `reply`, `accept`, `reconcile`, `due` · Flags: `--prompt`, `--prompt-file`, `--cwd`, `--write`, `--check`, `--cli`, `--account`, `--model`, `--effort`, `--role`, `--not-vendor`, `--not-vendor-of`, `--after`, `--parent`, `--priority`, `--resumable`, `--live-steer`, `--resume`, `--fresh`, `--reason`, `--quota-brake`, `--substitute`, `--until-min`, `--owner`, `--approve-once`, `--requeue`, `--cancel`, `--due-min`, `--json` |
| `summon send <id> "<body>"` | `--sender`, `--now`, `--cwd`, `--json` |
| `summon gate [id]` | `--check CMD`, `--merge`, `--target BRANCH`, `--require-review`, `--fault CMD`, `--good SHA`, `--claim-id ID`, `--cwd`, `--json` |
| `summon capacity` | `--cwd`, `--json` |
| `summon status` | `--show ID`, `--events N`, `--since SEQ`, `--watch ID`, `--full`, `--brief`, `--serve-ro`, `--conversations`, `--bind HOST:PORT`, `--cwd`, `--json` |
| `summon setup` | `--dry-run`, `--doctor`, `--probe-quota`, `--canary CLI`, `--account`, `--model`, `--effort`, `--install CLI`, `--install-skill {agents,claude,codex,cursor,agy,all}`, `--apply`, `--yes`, `--advise`, `--workload`, `--budget`, `--cwd`, `--json` |
| `summon accounts` | `list` \| `add ALIAS --cli CLI --home DIR [--slots N]` \| `check [--probe-quota]` \| `reauth ALIAS` · `--json` |
| `summon guide [topic]` | `steer`, `troubleshoot`, `orchestrate`, `fleet`, `accounts`, `council`, `adapters` · `--json` |
| `summon mcp` | *(stdio transport; no flags)* |
</details>

---

## Architecture & Safety Guarantees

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

- **Store owns truth:** One local SQLite database (`.summon/summon.db`, schema rev 5 — WAL with `synchronous=FULL` on SQLite ≥ 3.51.3, `DELETE` fallback on older builds).
- **WIP backpressure & aging:** Makers pause when unread + reserved results hit `max_unread_results=10`, keeping reviewers and mergers fed. Waiting priority rises `+1` every 15 minutes; every 4th slot picks the oldest ordinary job.
- **Two-type holds:** Quota brakes require a `--substitute` route; security, auth, pin, and spend holds halt with `MANUAL_REQUIRED`.
- **Ruling invalidation:** `summon task reply` bumps `ruling_rev`, voiding prior `PASS` receipts until `summon gate` re-runs on the exact commit SHA.
- **Auto-scaling discipline:** Stay **1 agent** for small/coupled work; **2–5** for disjoint slices, maker + reviewer, or councils; **6–15** only for disjoint batch slices with `--check` and RAM headroom; ask before **&gt;15**, shared architecture edits, or paid overflow.
- **Context-window lean:** `skills/summon/SKILL.md` is ≤ 40 lines / 2 KB (entire 8-file skill &lt; 10 KB); `summon status --json --brief` strips null keys; `summon mcp` keeps `tools/list` &lt; 2.5 KB.

| Ring | Package | Responsibility | CI Budget |
|---|---|---|---:|
| **Ring 0** | `src/summon_core/` | 6 primitives: `store`, `proc`/`runner`, `lease`, `capacity`, `mail`, `gate` | ≤ 9,500 LOC |
| **Adapters** | `src/summon_adapters/` | 6 built-in adapters + `summon.adapters` entry points | ≤ 2,000 LOC (≤ 250 each) |
| **Ring 1** | `src/summon_setup/` | Zero-cost discovery, multi-account registry, consent-gated installer (never imports `runner`) | ≤ 3,000 LOC |
| **Ring 2** | `src/summon_surfaces/` | Thin `cli`, `guide`, stdio `mcp_server`, strictly read-only `status_ro` | ≤ 2,000 LOC |

Total codebase is enforced by `tools/ci_gates.py` at **≤ 15,000 LOC** with zero external runtime dependencies.

### Platform Containment Matrix

| Platform | Containment Backend | Status |
|---|---|---|
| **Windows** | Win32 Job Objects (`KILL_ON_JOB_CLOSE`) | Verified |
| **Linux** | `systemd-run --user --scope` (cgroup v2) + `/proc` death verification | Verified |
| **macOS** | POSIX process groups (`setsid` / `killpg`) | Best-effort (CI-tested) |

---

## Migrating from v3.9.0

Legacy v3.9.0 is preserved at tag **`v3.9.0`** (commit `203dc5c`, second parent of the `v4.0.0` release merge).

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

# Fleet Guide (Level 2-3 Waves)

Same 6 verbs scale from 1 agent to multi-stream waves.

## Build + Independent Review (exact commit, no prose story)
```bash
summon task add build --write --check "pytest -q" --prompt-file build.md
summon task add review --role review --after 1 --not-vendor anthropic --prompt-file review.md
summon run --all --max 8
```

## When to Auto-Scale (Without Asking vs. Ask First)
- **1 agent:** small/medium or tightly coupled edits in a few files.
- **2–5 agents (auto):** genuinely disjoint slices, maker + independent reviewer, or multi-vendor council within existing quota and RAM.
- **6–15 agents (auto only for clear batch tasks):** disjoint file ownership, executable `--check` per slice, `capacity` RAM headroom, and integration keeping up with WIP cap (`max_unread_results=10`).
- **>15 agents / shared architecture / PAYG spend:** ask the user first before spawning.

## Key Invariants
- **WIP backpressure:** Default `max_unread_results=10`. Makers wait while unread + reserved makers reach the cap; reviewers and mergers remain eligible so integration never starves.
- **Aging fairness:** Queued priority rises +1 every 15 minutes waiting; every 4th slot picks the oldest ordinary job (`priority <= 0`).
- **Served-vendor independence:** `--not-vendor` checks the *reported* served model vendor, never the CLI name (e.g., AGY serving Claude maps to `anthropic`).
- **No drafts:** Passed changes go straight to `summon gate <id> --merge`.
- **Two-type holds:** Discretionary quota brakes require a valid `substitute_route`. Security, auth, exact-pin, and spend holds halt with `MANUAL_REQUIRED`.
- **Level 4 gating:** Keep `parent` on tasks; enable recursive autonomous leads only after measured waves show 40 agents beat 20 by >= 1.3x at equal spend.

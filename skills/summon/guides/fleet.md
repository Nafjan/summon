# Fleet Guide (Level 2-3)

Same 6 verbs scale from 1 agent to waves.

## Build + Independent Review
```bash
summon task add build --write --check "pytest -q" --prompt-file build.md
summon task add review --role review --after 1 --not-vendor anthropic --prompt-file review.md
summon run --all --max 8
```

## Auto-Scaling
- **1 agent:** small or coupled edits.
- **2–5 (auto):** disjoint slices, maker+reviewer, or council within quota/RAM.
- **6–15 (auto batch only):** disjoint files, `--check` per slice, `capacity` RAM headroom, WIP keeping up (`max_unread_results=10`).
- **>15 / shared architecture / PAYG spend:** ask first.

## Invariants
- **WIP cap:** `max_unread_results=10`; makers pause at cap while reviewers/mergers run.
- **Aging:** +1 priority per 15m waiting; every 4th slot picks oldest ordinary job (`priority <= 0`).
- **Served vendor:** `--not-vendor` checks *reported* served model vendor, never CLI name (AGY+Claude = `anthropic`).
- **No drafts:** Merge passing work via `summon gate <id> --merge`.
- **Holds:** Quota brakes require `substitute_route`; security/auth/pin/spend halt `MANUAL_REQUIRED`.
- **Level 4:** Keep `parent`; enable recursive leads only after 40 beats 20 by >= 1.3x at equal spend.

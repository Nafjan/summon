# Orchestration Guide

## Context Hygiene
- Store owns truth. Leader notes <= 1 KB: last event seq (`status --since N`), waits, unwritten rulings.
- Read every count from a command in the same turn, never memory.
- Reminders are due-queries (`task due <id> --due-min N`); first `date_moves >= 1` signals slip.

## Review & Integration
- Different *served* vendor reviews exact SHA + question (no maker prose).
- Same reader checks repairs; fresh reader checks joined build.
- `task reply` bumps `ruling_rev`, voiding prior PASS until `gate` re-runs.
- `task accept <id>` requires exit-0 `gate_receipt` and current `ruling_rev`.

## Conductors vs Flat
- Known owner -> `send`. Independent batch -> `task import` + `run --all`.
- Scarce resource (quota, review, health) -> short-turn conductor or code.
- Shared branch -> `parent` sub-lead with scope, budget, <=400-char delta reports.
- Never add a watcher watching a watcher; fix the missing code primitive.

## Escalate to Human
Login, payment, safety stop, new-folder trust, irreversible outward act, private data, deleting others' edits, unresolved review disagreement after example.

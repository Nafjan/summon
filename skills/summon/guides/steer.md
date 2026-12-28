# Steering Guide

Check `status`: each task lists `steer_mode`, `age_s`, `child_alive`, `next_actions`.

## Decision Tree
1. Harmful run -> `task stop <id>` (kills tree).
2. Next-turn note -> `send <id> "<note>"`.
3. `steer_mode=live` (requires `--live-steer`) -> `send <id> "<note>" --now`.
4. `steer_mode=next_turn` (`agy --live-steer`) -> `send <id> "<note>" --now`.
5. `stop_resume` / wrong base -> `task stop <id> --resume "<fix>"`.
6. Quota/safety -> `task cancel <id>` or `stop` then `assign`.

`send --now` returns: `joined this turn`, `waits for next turn`, or `refused: <reason>`.

## Fresh vs Resume (Operator Rule)
Prefer `task stop <id> --fresh` if task/model/vendor changed, 2 compactions, same fault twice, or cancelled order resurfaced.
Resume restores saved `{cli, account, home, cwd, session_id, model, effort}` and verifies first-event ID (model abort with `--exact-model` or saved resume model).

## Dirty Trees
Never `git stash` or discard edits. Cancelled tasks hold `--after` tasks (`blocked: parent cancelled`).

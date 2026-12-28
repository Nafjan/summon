# Troubleshooting & Recovery

## 7-Step Self-Help (Before Retry)
1. Tail raw `attempt-<id>.log` (`status --watch <id>`), not summaries.
2. Check `version`, `model`, `effort`, `home`, `cwd`, `resume_ref`.
3. Run `<cli> --help` / `<subcommand> --help` for THIS version.
4. Free probes: `claude auth status`, `codex login status`, `agy usage --json`, `kimi doctor`.
5. Canary: `summon setup --canary <cli> --apply` -> `capabilities.json`.
6. Check changelog / official docs.
7. Retry ONCE with ONE change, else `task hold`.

## Symptom -> Cause -> Fix
- **Effort/model drift** -> omitted on resume -> re-sent automatically; verify `served`.
- **Exit 0, no work** -> interrupt/subtype -> check `is_error` & `gate`.
- **Lost turn** -> concurrent writer -> `session:<cli>:<id>` lock blocks it.
- **Orphan child/port** -> sandbox grandchild -> `stop_tree` Job Object/scope.
- **Blank resume started new** -> empty ID -> `validate_resume_ref` rejects it.
- **Idle workers, stuck queue** -> `eligible_accounts=0` -> inspect `capacity`.
- **Timeouts** -> bloated session -> `task stop <id> --fresh`.
- **Auth/429** -> `task hold <acct> --quota-brake --substitute <alt>`.

## Recovery
Crash: mark `uncertain`, kill tree, check side effects first. Outage: halt *new* starts, canary 1 lane after reset. Compaction: `status --since <seq>`. Reboot: read store, canary 1, then ramp.

# Troubleshooting & Recovery

## 7-Step Self-Help
1. Tail raw `attempt-<id>.log` (`status --watch <id>`).
2. Check `version`, `model`, `effort`, `home`, `cwd`, `resume_ref`.
3. Run `<cli> --help` for THIS version.
4. Free probes: `claude auth status`, `codex login status`, `agy usage --json`, `kimi doctor`.
5. Canary: `summon setup --canary <cli> --apply` -> `capabilities.json`.
6. Check changelog / official docs.
7. Retry ONCE with ONE change, else `task hold`.

## Symptom -> Fix
- **Model/effort drift** -> verify `served` on resume.
- **Exit 0, no work** -> check `is_error` & `gate`.
- **Lost turn** -> `session:<cli>:<id>` lock blocks concurrent writers.
- **Orphan child/port** -> `stop_tree` Job Object/scope.
- **Blank resume** -> `validate_resume_ref` rejects empty ID.
- **Stuck queue** -> `eligible_accounts=0` -> check `capacity`.
- **Timeouts** -> bloated session -> `task stop <id> --fresh`.
- **Auth/429** -> `task hold <acct> --quota-brake --substitute <alt>`.

## Recovery
Crash: mark `uncertain`, kill tree, check side effects. Outage: halt starts, canary 1. Compaction: `status --since <seq>`. Reboot: read store, canary 1, ramp.

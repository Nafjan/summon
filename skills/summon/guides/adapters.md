# Adapters Guide (Built-In & Pluggable)

## Built-In Adapters
| Name | Read-Only Enforced | Isolation Level | Free Quota Probe |
|---|---|---|---|
| `claude` | Yes (`plan` + limited tools) | `verified` | None (limit events on turns) |
| `codex` | Yes (`-s read-only`) | `verified` | `app-server` 5h + weekly |
| `agy` | **No** (refuses read-only; `--write` worktree only) | `experimental` | `agy usage` |
| `opencode` | Yes (deny-by-default `OPENCODE_PERMISSION`) | `experimental` | Upstream-dependent |

## Adding Any Custom CLI or API (<= 250 LOC)
Implement `Adapter` from `summon_adapters.base` (`build_command`, `parse_output`, `probe_auth`, `probe_quota`) and register via `pyproject.toml`:

```toml
[project.entry-points."summon.adapters"]
my_cli = "my_pkg.adapter:create_adapter"
```

Required invariants:
1. Deliver prompts via `stdin_text` (never long raw prompt in `argv`).
2. Compute `served_vendor` with `canonical_vendor(served_model)`.
3. Mark `proof="reported"` only when the provider explicitly reports the model.

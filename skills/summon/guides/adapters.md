# Adapters Guide (Built-In & Pluggable)

## Built-In Adapters (6)
| Name | Read-Only Enforced | Isolation Level | Free Quota / Auth Probe |
|---|---|---|---|
| `claude` | Yes (`plan` + limited tools) | `verified` | `auth status` (`loginExpiresAt`) |
| `codex` | Yes (`-s read-only`) | `verified` | `app-server` 5h + weekly |
| `agy` | **No** (`--write` worktree only) | `experimental` | `usage --json` (5h + weekly) |
| `opencode` | Yes (deny-by-default env) | `experimental` | `auth list --pure` |
| `kimi` | **No** (`--write` worktree only) | `experimental` | `doctor` (login unverified) |
| `openai-compat` | Yes (text-only HTTP child) | `verified` | Endpoint-dependent (`allow_payg` guard) |

## Adding Any Custom CLI or API (<= 250 LOC)
Implement `Adapter` from `summon_adapters.base` (`build_command`, `parse_output`, `probe_auth`, `probe_quota`) and register via `pyproject.toml`:

```toml
[project.entry-points."summon.adapters"]
my_cli = "my_pkg.adapter:create_adapter"
```

Required invariants:
1. Deliver prompts via `stdin_text` (never long raw prompt in `argv`).
2. Validate selectors with `validate_selector()` (blocks `.CMD` injection).
3. Compute `served_vendor` with `canonical_vendor(served_model)`.
4. Mark `proof="reported"` only when the provider explicitly reports the model.

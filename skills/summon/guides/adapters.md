# Adapters (Built-In & Plugins)

| Name | Read-Only | Isolation | Free Probe |
|---|---|---|---|
| `claude` | Yes (`plan` + tools) | `verified` | `auth status` |
| `codex` | Yes (`-s read-only`) | `verified` | `app-server` 5h+weekly |
| `agy` | Yes (`--settings` deny) | `experimental` | `usage --json` (5h+weekly) |
| `opencode` | Yes (deny env) | `experimental` | `auth list --pure` |
| `kimi` | **No** (`--write` only) | `experimental` | `doctor` |
| `openai-compat` | Yes (text HTTP) | `verified` | Endpoint (`allow_payg`) |

## Custom Adapter (<= 250 LOC)
Implement `Adapter` (`summon_adapters.base`: `build_command`, `parse_output`, `probe_auth`, `probe_quota`) and register:
```toml
[project.entry-points."summon.adapters"]
my_cli = "my_pkg.adapter:create_adapter"
```
Invariants: prompt via `stdin_text`; `validate_selector()`; `canonical_vendor(served_model)`; `proof="reported"` only when explicitly reported.

# Council Recipe (No Separate Orchestrator Needed)

A multi-vendor council is just N parallel read-only tasks plus 1 synthesis task.

```bash
summon task add pos-claude --cli claude --prompt-file question.md
summon task add pos-codex  --cli codex  --prompt-file question.md
summon task add pos-open   --cli opencode --prompt-file question.md
summon task add synth --role synth --after 1 --after 2 --after 3 --cli claude \
  --prompt "Synthesize agreements, sharp disagreements, and final recommendation."
summon run --all --max 4
```

Rules:
- Mix native same-host seats freely (e.g., native AGY subagent for Neon/read-only, since `agy` CLI requires `--write` worktrees) with parallel `summon` seats for other CLIs.
- Never let multiple writable agents edit the same files concurrently: use separate `--write` worktrees or 1 maker + N independent commit-SHA reviewers.
- Give every seat the exact same question and evidence commit — never another seat's conclusion first.
- Compare *reported* served vendors before calling a consensus "cross-vendor."
- Council output is **advisory**, never an approval or merge gate.

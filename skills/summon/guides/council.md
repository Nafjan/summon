# Council Recipe

N parallel read-only seats + 1 synthesis task.

```bash
summon task add pos-claude --cli claude --prompt-file q.md
summon task add pos-codex  --cli codex  --prompt-file q.md
summon task add pos-open   --cli opencode --prompt-file q.md
summon task add synth --role synth --after 1 --after 2 --after 3 --cli claude \
  --prompt "Synthesize agreements, disagreements, and recommendation."
summon run --all --max 4
```

Rules:
- Mix native same-host seats freely with `summon` seats (incl. read-only `agy` via `--settings` deny).
- Never let writable agents edit the same files: use separate `--write` worktrees or 1 maker + N SHA reviewers.
- Same question and commit for every seat; never leak peers' conclusions first.
- Compare *reported* served vendors before claiming cross-vendor consensus.
- Advisory only — never an approval or merge gate.

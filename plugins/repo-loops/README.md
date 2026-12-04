# repo-loops

Three maintenance loops for ray-manaloto/{dotfiles-v2, hk-config,
renovate-config, skills, cpp-core, knowledge-base-v2}, packaged as skills so
the same instructions run from a cloud routine, a local `claude -p`, a GitHub
Action or an interactive session.

| Skill | When | Where | Writes |
| --- | --- | --- | --- |
| `upstream-radar` | Mondays 7 AM Chicago | Cloud routine | A report with up to three tasks |
| `drift-sweep` | Thursdays 7 AM Chicago | Cloud routine | A report with a patch per repo |
| `speedup-scout` | Tue and Fri 2 AM Chicago | The pc (Linux) | A patch and numbers; one rolling draft PR only on the owner's yes |

None of them merges, approves, marks a pull request ready, or signs in.
knowledge-base-v2 is read only until its self-hosted CI has a fork guard, and
cpp-core is left out of the scout for now.

## Install

```
claude plugin marketplace add ray-manaloto/skills
claude plugin install repo-loops@ray-manaloto-skills
```

## Running them

**Cloud routine (radar, drift).** A Claude Code routine with the six repos
attached, this marketplace in `extra_marketplaces` and
`repo-loops@ray-manaloto-skills` in `enabled_plugins`, and a prompt such as
"Run the drift sweep." Routines run at most hourly, clone fresh each time and
can push only to `claude/` branches.

**pc, unattended (scout).** A pitchfork daemon with a cron schedule, or a
systemd user timer, running in a fresh worktree:

```
claude -p "Run the speedup scout on dotfiles-v2 in mode A." \
  --permission-prompts none --max-budget-usd 5 \
  --allowedTools "Read,Grep,Glob,Edit,Write,Bash"
```

Pin it away from the `ghajobs.slice` CPUs; see
`skills/speedup-scout/references/hosts.md`.

**GitHub Actions.** `anthropics/claude-code-action@v1` with
`plugin_marketplaces: https://github.com/ray-manaloto/skills.git` and
`plugins: repo-loops@ray-manaloto-skills`, on a `schedule:` trigger. Use the
self-hosted `pc-x86` runner only for the scout, and only at night.

**Mac.** Interactive or a Desktop scheduled task, for macOS-only numbers.
Wall time only: there is no perf or valgrind.

## Helpers

Both are stdlib Python with a PEP 723 header, run with `uv run`:

- `skills/drift-sweep/scripts/drift_scan.py DIR... [--latest] [--json]`
- `skills/speedup-scout/scripts/interleave_bench.py --a BASE --b CHANGED --cmd NAME=COMMAND`

## Tests

Each skill has cases under `evals/` for `claude plugin eval`:

```
cd skills/drift-sweep && claude plugin eval . --allow-tools Write,Edit,Bash
```

These are real, billed runs that clone public repos.

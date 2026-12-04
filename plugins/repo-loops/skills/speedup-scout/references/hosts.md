# Benchmark hosts

## pc (Linux, amd64)

The scheduled host. Self-hosted GitHub runners share it: they run as
`gha-slot` services inside `ghajobs.slice`, capped at 12 logical CPUs and
32 GiB, and it also hosts the agent board and the agentsview hub.

Before a run:

- Check nothing heavy is running: `uptime`, and
  `systemctl list-units 'gha-slot*' --state=running`. If a runner job is
  active, wait or stop and report.
- Read `/sys/devices/system/cpu/isolated` and the cpuset of `ghajobs.slice`
  (`systemctl show ghajobs.slice -p AllowedCPUs`). Pin the benchmark with
  `--taskset` to CPUs outside that set, ideally whole physical cores
  (check `lscpu -e` for sibling threads).
- The governor should read `performance`. If it doesn't, say so in the report
  instead of changing it: changing it needs root.
- Prefer `--metric instructions`. `perf` needs
  `kernel.perf_event_paranoid` at 2 or lower for user-space counts; if it
  refuses, the helper falls back to valgrind's cachegrind, which is slower but
  needs no privileges.

How it runs unattended, in order of preference:

1. A pitchfork daemon with a cron schedule (pitchfork is already in the mise
   config) that runs `claude -p` in a fresh worktree with this skill,
   `--permission-prompts none`, `--max-budget-usd` and an `--allowedTools` list.
2. A systemd user timer doing the same.
3. A GitHub Actions workflow on the self-hosted `pc-x86` runner using
   `anthropics/claude-code-action` with this marketplace and plugin. This
   competes with CI for the same cores, so pin and keep the window at night.

## Mac (Apple Silicon)

Good for macOS-only numbers (shell startup under macOS, launchd tasks). No
`perf` or valgrind, so the gate is wall time with more rounds (`--rounds 80`)
and a wider threshold. Close other apps, plug in power, and run from a
terminal rather than a Desktop scheduled task when numbers matter. `taskset`
does not exist on macOS; the helper skips it.

## Cloud sandboxes

Fine for finding candidates and checking outputs match. Don't trust their
wall times: they share hosts. Instruction counts from cachegrind are still
comparable between two runs in the same sandbox.

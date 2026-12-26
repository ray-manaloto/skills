---
name: speedup-scout
description: >
  Measured speedup scout for the ray-manaloto repos, modelled on jdx's mise
  perf work: picks one likely hot spot (shell startup, mise hook-env, hk check,
  a slow task), makes one small change, proves it with interleaved A/B runs and
  instruction counts, checks output is byte-identical, and either saves the
  patch with its numbers (default) or updates one rolling draft pull request
  when the owner has said yes. Use this whenever someone asks to find speedups,
  profile or benchmark their dotfiles or tooling, make startup faster, run the
  speedup scout, or "do what Duet did for mise", even if they don't say scout.
license: MIT
metadata:
  author: ray-manaloto
  version: "0.1.0"
  schedule: "Tue and Fri 02:00 America/Chicago, on the pc host"
compatibility: >
  Best on the Linux pc (perf or valgrind for instruction counts, taskset for
  pinning). Works on macOS with wall time only. Needs git, Python 3.11+ via uv,
  and the target repo's own toolchain (mise).
---

# Speedup scout

One measured change per run. A run that finds nothing worth keeping is a good
run: it records what was tried so the next one doesn't repeat it.

## Ground rules

- **Mode A (default): patch only.** Save the diff and the numbers; push nothing.
- **Mode B: rolling draft PR,** only when the prompt that started this run, or
  the owner's own message in it, says to use mode B for this repo. Then push to
  a single branch `claude/speedup-scout` and keep one draft pull request open,
  adding one commit per accepted change. Never mark it ready, merge, approve or
  request reviewers.
- knowledge-base-v2 and cpp-core are out of scope until the owner says
  otherwise. dotfiles-v2 is the first target.
- No `.sh` files, no mocks in tests, no secrets in files, argv or logs. Run
  Python with `uv run`.

## Steps

1. **Preflight the host.** Read `references/hosts.md` for the machine you're
   on. Stop and report if the load is high or another benchmark is running:
   numbers from a busy box are worse than none.
2. **Find the harness.** Look for `benchmarks/` (or a `bench:*` mise task) in
   the target repo. Look in a real checkout: when the working directory isn't
   one, shallow-clone the repo into a scratch directory first
   (`git clone --depth 1 https://github.com/OWNER/REPO`). Never conclude there
   is no harness without having looked in the repo itself. If there is none, this run's whole job is to propose one:
   list three to five commands worth timing, each with a fixture, and stop.
   For dotfiles-v2 good first entries are `zsh -i -c exit`,
   `mise hook-env -s zsh` in a large directory, `mise run --help`, and
   `hk check --all` on a fixed fixture.
3. **Read the log** of past attempts (`benchmarks/SCOUT_LOG.md` if the repo has
   one, or the rolling PR's description in mode B) and skip ideas already
   rejected.
4. **Profile, then pick one change.** Time the harness on a clean checkout,
   then look at where the time goes (`perf record`, `strace -c`, `zsh -x`
   timing, `mise --timings`, `hk --timings` where they exist). Choose the
   smallest change that removes measurable work: a subprocess spawned per
   prompt, an eager `eval`, a redundant `mise` call, a glob over a large tree.
5. **Measure A against B.** Make a worktree for the baseline and one for the
   change, then:

   ```
   uv run scripts/interleave_bench.py --a BASE --b CHANGED \
     --cmd 'NAME=COMMAND' --rounds 40 --threshold 5 \
     --metric instructions --compare-output --taskset CPUS
   ```

   `{dir}` in a command is replaced by each checkout's path, and each run's
   working directory is that checkout. The helper shuffles ABBA order, reports
   medians, p10/p90 and a noise band, and gates on instruction counts when perf
   or valgrind is available, since those barely move with load.
6. **Keep or drop.** Keep the change only if the verdict is `faster` at or
   above the threshold, outputs are identical, and the repo's own tests pass
   (`mise run test` or the CI task). Otherwise revert it and record why.

## Report

Lead with the verdict in one line: the change and its measured effect, or
"nothing kept this run" and what was tried. Then the helper's table, the host
line it prints, and either the patch (mode A) or the draft PR link (mode B).
Write pull request descriptions with `references/pr-template.md`. Add one line
for the log: date, idea, result, kept or dropped.

If the idea came from a public project (a benchmark harness, a profiler, a
library whose technique you copied), and it isn't already in the plugin's
`tracked-repos.md`, end with `Proposed tracked repos:` and one row in that
file's format with a one-line reason. Don't edit the file from a scheduled
run.

# repo-loops

Four maintenance loops for ray-manaloto/{dotfiles-v2, hk-config,
renovate-config, skills, cpp-core, knowledge-base-v2}, packaged as skills so
the same instructions run from a cloud routine, a local `claude -p`, a GitHub
Action or an interactive session.

| Skill | When | Where | Writes |
| --- | --- | --- | --- |
| `upstream-radar` | Every 3 hours, 7 AM to 10 PM Chicago (watch) | Cloud routine | One line, or up to three tasks |
| `drift-sweep` | Same routine, same runs (alert) | Cloud routine | One line, or the stuck pins with a patch per repo |
| `harness-watch` | Same routine, same runs (watch) | Cloud routine | One line, or up to three Claude Code, Codex or agy tasks, each with its enforcement layer |
| `speedup-scout` | Tue and Fri 2 AM Chicago | The pc (Linux) | A patch and numbers; one rolling draft PR only on the owner's yes |

None of them merges, approves, marks a pull request ready, or signs in.
knowledge-base-v2 is read only until its self-hosted CI has a fork guard, and
cpp-core is left out of the scout for now.

## Cadence

Updates are release-driven: the loops look several times a day, and each run
speaks only about releases from its own window, so nothing is repeated and no
state is kept between runs.

- **One routine, "repo-loops watch":** every 3 hours from 7 AM to 10 PM
  Chicago (`CRON_TZ=America/Chicago 7 7-22/3 * * *`, so 7:07, 10:07, 1:07,
  4:07, 7:07 and 10:07), fresh session per run, the six repos attached, this
  marketplace in `extra_marketplaces` and `repo-loops@ray-manaloto-skills` in
  `enabled_plugins`. Prompt:

  > Run the upstream radar in watch mode with a 3.25-hour window, then the
  > harness watch and the drift sweep with the same window. List any
  > proposed tracked-repos rows in the post; don't edit the file. If all three
  > come back with nothing, reply with the single line "Nothing needs you."
  > and stop.

  Hourly is the shortest a routine can run; going hourly means a 1.25-hour
  window and about 15 runs a day for little gain, because Renovate's hosted
  app only runs about every 4 hours anyway.
- **What a run reports:** a release from the window that touches a setting,
  task or file these repos use; a pin that Renovate should have landed and
  hasn't a day after release (`stuck`); a bump that is held or needs the
  owner's approval; a Claude Code, Codex or agy release, example-repo commit
  or official post from the window that changes how the repos should
  configure that harness, with Claude Code proposals enforced in a mod or hook
  before any prose. Plain version bumps are Renovate's job and stay silent,
  and so are CI failures, security mail and GitHub status, which the separate
  hourly "dotfiles-v2 watch" routine covers. Installing the new harness
  versions stays with dotfiles-v2's daily `bootstrap:upgrade`; the harness
  watch only reviews them.
- **Getting the skills into a run:** a routine whose tool can't set
  `enabled_plugins` reads the skill files from the attached skills checkout
  instead (`plugins/repo-loops/skills/*/SKILL.md`) and runs their scripts with
  `uv run`; skills are plain files, so nothing needs installing.
- **Review mode** of the radar, with the "versions to mark as reviewed" list,
  runs when asked. A weekly one on Monday morning is optional.
- **speedup-scout** stays on the pc at night (Tue and Fri 2 AM), because its
  numbers need a quiet machine.

## Tracked repos

[`tracked-repos.md`](tracked-repos.md) is the checklist of public projects the
loops keep re-checking beside dotfiles-v2's release review list: tools,
frameworks, plugins, skills, CLIs, SDKs, actions and example repos worth
reviewing or taking techniques from. upstream-radar watches its non-harness
rows, harness-watch its `claude-code`, `codex` and `agy` rows, each for
releases, commits or both. When research turns up something worth tracking,
a run proposes a row with a one-line reason; a scheduled run only lists the
proposal in its post, and rows go in through a pull request. The file's header
defines the format, and `release_watch.py --check-list` validates it.

## Renovate changes this assumes

These are proposals for renovate-config and dotfiles-v2; nothing here changes
them.

1. **Batch twice a day in dotfiles-v2** (ray-manaloto/dotfiles-v2#546). Its
   overnight-only schedule (added Dec 3 to cut repeat CI runs) gains a noon to
   4 PM window, so a release lands within about half a day while each window
   still builds one `group:allNonMajor` PR and one CI run. Removing the
   schedule outright would re-push the group branch on every Renovate run and
   cancel its CI each time.
2. **Decide on the policy repos.** The preset's "Policy repositories" rule puts
   every renovate-config, hk-config and actions update behind Dependency
   Dashboard approval and never automerges it; that is why hk-config, skills,
   cpp-core and knowledge-base-v2 still extend renovate-config v1.2.0 when
   v1.2.1 is out.
   Option: keep approval for majors only and let minor, patch and digest
   updates of those three automerge like anything else.
3. **Run Renovate more often (optional).** The hosted Mend app runs an active
   repo about every 4 hours, plus a run on each push to the base branch and
   each Dependency Dashboard checkbox. For hourly runs, add a self-hosted
   `renovatebot/github-action` workflow on an hourly `schedule:` in
   renovate-config, with a GitHub App token, and turn the Mend app off for the
   same repos so two bots don't race.
4. **Keep:** `minimumReleaseAge: "1 hour"` (none for jdx and ray-manaloto
   packages), majors behind approval, LLVM never automerged, cpp-core
   `automerge: false`, knowledge-base-v2 never automerging 0.x tools.

What still waits on the owner either way: majors, policy-repo bumps unless 2
is taken, every cpp-core update, knowledge-base-v2 0.x tools, LLVM, any config
change the radar suggests, and scout pull requests.

## Install

```
claude plugin marketplace add ray-manaloto/skills
claude plugin install repo-loops@ray-manaloto-skills
```

## Running them

**Cloud routine (radar, harness watch, drift).** See Cadence above. Routines clone fresh
each time and can push only to `claude/` branches; these three never push.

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

All are stdlib Python with a PEP 723 header, run with `uv run`. None needs a
GitHub token: tags come from `git ls-remote` and dates from a depth-1 fetch.

- `skills/upstream-radar/scripts/release_watch.py [--tools FILE] [--list tracked-repos.md ... --skip-area A] [--repo O/R] [--window H] [--json]`, or `--check-list FILE ...` (`--list` and `--check-list` repeat to merge several lists; `notes` rows are read from GitHub release entries only, never with git)
- `skills/harness-watch/scripts/harness_feed.py [--list tracked-repos.md] [--window H | --reviewed ID=VER | --tools FILE] [--only ID] [--json]`
- `skills/drift-sweep/scripts/drift_scan.py DIR... [--latest] [--window H --stuck-hours 24] [--json]`
- `skills/speedup-scout/scripts/interleave_bench.py --a BASE --b CHANGED --cmd NAME=COMMAND`

## Tests

The cases live at the plugin level, `evals/<skill>/<case>/`, because the
skills share `tracked-repos.md` and harness-watch imports upstream-radar's
watcher: a run whose target is one skill folder can't see either. Run them on
the whole plugin, filtered by tag, and grant the hosts the helpers fetch from
(Bash runs under the eval sandbox, which blocks any host not granted):

```
claude plugin eval plugins/repo-loops --tag harness-watch --runs 1 --ablation none \
  --allow-tools Bash Write Edit "WebFetch(domain:github.com)" \
  "WebFetch(domain:codeload.github.com)" "WebFetch(domain:raw.githubusercontent.com)" \
  "WebFetch(domain:api.github.com)"
```

The sandbox's home is read-only, so `uv run` can't make its cache there; the
skills fall back to `python3`, which is enough because the helpers are
stdlib-only. These are real, billed runs that clone public repos.

Point `TMPDIR` outside `/tmp` when you run them (for example
`TMPDIR=$HOME/.evaltmp`). The harness puts each run's home under `TMPDIR` and
also denies writes to `/tmp`, so with the default every folder the agent could
use comes out read-only and every case fails before it starts. The speedup-scout
cases need `zsh` on the host. Checks that a script ran, or that nothing was
pushed, are `tool_used` graders on the tool calls; the judge only reads the
report, because its view of a long trace drops the middle.

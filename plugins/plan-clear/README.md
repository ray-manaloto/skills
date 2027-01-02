# Plan Clear

Use `/plan-clear` to continue from an attested planning-with-files plan in
the same Claude Code terminal. It saves the old session ID and a private
checkpoint, updates the worktree, runs Claude's `/clear` and submits
`continue from the plan`. The new conversation has its own ID. The old one
remains available through `/resume`.

## Before the first run

Use a dedicated interactive profile. In Claude Code, install only where you
intend to run the command.

```text
/plugin install plan-clear --marketplace ray-manaloto/skills
```

For a single terminal from a checkout, pass the absolute path to
`plugins/plan-clear` via `claude --plugin-dir`. This plugin is separate from
the mirrored skills and the shared catalogs. It uses the Claude Code mod
API tested on 2.1.358, Python 3, Git and, for GitHub remotes, authenticated
`gh`. Replaying local commits requires Git with `replay --ref-action=print`.

1. Start at the root of a clean Git worktree on an unpublished branch.
   Ensure Git ignores `.planning/`. Have planning-with-files select and attest
   `.planning/<PLAN_ID>/task_plan.md`. Export `PLAN_ID` before starting Claude
   if more than one plan exists.
2. Put standing rules and limits in a file the new conversation reads,
   such as `CLAUDE.md`. Keep the active plan's next step current. Check that
   planning-with-files loads the right plan on session start.
3. After a finished turn, run `/plan-clear dry-run`. It checks the plan,
   inventory and Git preview without saving a checkpoint, moving a branch,
   asking the model for an update or clearing. It can fetch Git objects.
4. Run `/plan-clear` when the preview looks right. Use `/plan-clear status`
   for the last reason. Typing or `/plan-clear cancel` cancels a pending clear.

## What gets checked

- The prompt must be idle and empty, without an open question or running
  subagent. The plugin checks Git operation markers and pauses for visible
  background Git commands, merges and rollouts. For work outside Claude's task list, put a
  `plan-clear.hold` file in the active plan folder for the duration.
- If an owner message or answer is newer than the plan and progress, the
  plugin asks once for a short append to `progress.md`. It verifies the old
  contents and a fresh closing marker before proceeding. If Claude needs
  permission to edit, the plugin waits for your decision. It never writes
  `task_plan.md` or its attestation. The freshness check includes human
  prompts queued during tool calls and feedback typed when declining one.
- The plugin checks all configured remotes for publication. It targets
  `main` on `origin`, falling back to the remote's default branch or the
  sole remote. A branch configured with an unchecked URL instead of a named
  remote stops the update. The plugin checks advertised refs, including
  tags and pull requests. With local commits it may fetch missing histories.
  Network checks share an eight-minute budget per preparation or update.
  The plugin fast-forwards a branch with no local commits. For local
  commits, Git replays each one in memory before `reset --keep` installs
  the checked result. Conflicts, dirty or detached worktrees, published
  history, ambiguous or incomplete history, path removals, submodule changes,
  ignored-file collisions and updates to plan ignore rules stop the operation.
  Rebase also stops for signed local commits or enabled `commit.gpgSign`.
  No push, stash or hard reset runs. If an update is interrupted, inspect
  `git status` before retrying. The plugin checks the worktree, plan,
  rollout hold and saved facts again when Claude dispatches the clear.
- The first finished continuation is checked against the prior background
  task and session cron lists. The plugin reports missing IDs and compares
  cron schedules and prompts. It does not restart missing jobs. If the
  continuation fails or the model refuses, it tries to restore the old
  conversation when idle. A user interruption stays in the new conversation
  with the old ID for `/resume`. If Claude answered but recording
  or checking the result failed, the answer stays visible with a warning.
  A completed Git update stays in place even if a later step stops.

## Private records and settings

`clear-<id>.json` in the active plan folder holds verbatim owner text and
answers from the session transcript, the old session ID, Git preview,
open GitHub pull requests, background tasks, session crons and token count.
For other hosts it records that the GitHub list is unavailable. Claude may
truncate task descriptions and cron prompts in its Stop event.
`clear-<id>-result.json` records the new ID, first turn outcome, token count
and missing items. Both files are created with mode 0600. They may contain
sensitive information. Keep them out of Git and shared logs.

Automatic clearing is **off by default**. In the plugin's settings,
`automatic` enables a check after a successful turn for a completed phase,
a new tracked request or issue, or a request marked done. Use a
`### Phase 1` heading with `- **Status:** complete`, checkboxes under
`## Requests`, or issue IDs such as `#123`. `minGrowthTokens` defaults to
20,000. A refused automatic attempt waits for a new milestone. Ordinary
compaction is unchanged.

A first manual run can start immediately. After a clear, even a manual
repeat needs the configured growth from the first successful turn in the
new conversation. If the continuation is interrupted, the next successful
answer sets that baseline. If you return to the old conversation, growth
there counts from its size just before the clear.

In a short trial in Claude Code 2.1.358 with the existing plugins and
hooks, three manual clears in auto permission mode reduced context from
50,470 to 45,655, 51,293 to 45,688 and 51,380 to 45,718 tokens. The trial
used a one-token minimum so it could run in six turns. The largest growth
between a continuation and the next clear was 5,692 tokens in that profile.

On a Mac with the usual plugins, rules and tools, the first answer after
a clear averaged 65,468 tokens of context. Three manual clears took about
19 seconds each and freed 5,322 to 6,399 tokens each. Clearing saves more
when context has grown well beyond your profile's starting size. The
20,000-token growth default leaves room for more than three times the
largest short-turn growth in either trial (6,395 tokens on the Mac).
Long sessions may behave differently.

## Development

Run `claude plugin validate --strict plugins/plan-clear`,
`claude plugin test plugins/plan-clear` and
`python3 -IB tests/test_plan_clear.py` from the repository root.

The design draws on the MIT-licensed
[claude-auto-handoff](https://github.com/alexknowshtml/claude-auto-handoff/tree/e052b228),
[self-clear](https://github.com/adithepmeekhun/self-clear/tree/e5c6888d)
and [context-rollover](https://github.com/MichaelP17/claude-mods/tree/d2616f1b)
implementations. No third-party code was copied.

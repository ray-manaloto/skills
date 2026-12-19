# Tracked repos

Public projects the repo-loops skills re-check on every run, beside the tools in
dotfiles-v2's `release-review-tools.json`: tools, frameworks, plugins, skills,
CLIs, SDKs, actions, example repos and docs worth reviewing or taking
techniques from. upstream-radar reads every row whose area isn't a harness;
harness-watch reads the `claude-code`, `codex` and `agy` rows.

## Format

One table row per repo, sorted by area then repo. The helpers parse this table,
so keep the columns and their order:

- **Repo:** `owner/name` of a public GitHub repository. Nothing private, no
  hosts, local paths or quotes from sessions.
- **Area:** what it bears on: `claude-code`, `codex`, `agy`, `mise`, `hk`,
  `renovate`, `cpp`, `python` or `general`.
- **Kind:** `tool`, `framework`, `plugin`, `skill`, `cli`, `sdk`, `action`,
  `config`, `example` or `docs`.
- **Watch:** `releases` (version tags), `commits` (default-branch commits),
  `both`, or `notes`. Use `notes` for a repo whose licence lets us read the text
  of its release entries and nothing else: the watcher then reads only its
  GitHub release entries through the API, and nothing ever clones, fetches or
  opens its code, README, docs, issues or tests. Only upstream-radar reads
  `notes` rows, so give one a non-harness area.
- **Why:** one line on what to look for there. Plain text, no links.
- **Added:** the date the row went in, `YYYY-MM-DD`.

Check the file with
`uv run plugins/repo-loops/skills/upstream-radar/scripts/release_watch.py --check-list plugins/repo-loops/tracked-repos.md`.

Other lists in the same format (for example a shepherd session's
tracked-repos file) can be read beside this one: pass each to the watcher with
its own `--list`. Rows are merged by repo; the first list wins, and a `notes`
row in any list wins over the others.

A scheduled run never edits this file: it lists proposed rows in its report,
and they go in through a normal pull request.

## Repos

| Repo | Area | Kind | Watch | Why | Added |
| --- | --- | --- | --- | --- | --- |
| Dicklesworthstone/destructive_command_guard | general | tool | notes | dcg, the guard on dotfiles-v2's Claude and Codex Bash hooks; changes to its hook protocol, matchers, packs and config keys. Licence allows reading release entries only | 2026-12-06 |
| google-gemini/gemini-cli | agy | cli | releases | Sibling Gemini CLI; settings, hooks and MCP conventions agy tends to share | 2026-12-04 |
| anthropics/claude-agent-sdk-python | claude-code | sdk | both | Headless agent options and hook APIs for scripted runs | 2026-12-04 |
| anthropics/claude-code-action | claude-code | action | both | Workflow inputs for running Claude Code and plugins in GitHub Actions | 2026-12-04 |
| anthropics/claude-cookbooks | claude-code | example | commits | Worked patterns for tools, agents and prompt caching | 2026-12-04 |
| anthropics/claude-plugins-official | claude-code | plugin | commits | Reference plugins, hooks and mods to copy from | 2026-12-04 |
| anthropics/skills | claude-code | skill | commits | Skill structure and evals; the mirrored skills plugin comes from here | 2026-12-04 |
| openai/codex-action | codex | action | both | Running Codex in GitHub Actions | 2026-12-04 |
| openai/openai-cookbook | codex | example | commits | Codex and agents examples | 2026-12-04 |
| openai/skills | codex | skill | commits | Codex skill layout and installer conventions | 2026-12-04 |
| risu729/hk-config | hk | config | both | Upstream of the hk-config fork; new builtins and step groups to copy | 2026-12-04 |
| jdx/mise-action | mise | action | releases | CI action every repo pins | 2026-12-04 |
| jdx/usage | mise | cli | releases | Task argument specs used by mise tasks | 2026-12-04 |
| risu729/renovate-config | renovate | config | both | Upstream of the renovate-config fork; presets and managers to copy | 2026-12-04 |

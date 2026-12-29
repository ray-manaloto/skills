# skills

A skills-only plugin marketplace for the ray-manaloto agents, modeled on [risu729/skills](https://github.com/ray-manaloto/skills) (MIT). It mirrors selected
upstream [Agent Skills](https://agentskills.io) without changing them, so one
repository serves the same skills to every client and follows upstream
updates.

This is a personal, unofficial mirror. It is not affiliated with or endorsed
by GitHub or any other upstream author.

## What is included

The skills listed in [`sources.toml`](sources.toml), copied from the upstream
commits pinned in [`sources.lock.json`](sources.lock.json). See
[NOTICE.md](NOTICE.md) for each skill's source, commit and license.

The `skills` plugin adds instructions only. It contains no MCP servers, hooks,
apps, commands or credentials, and the check fails if a mirrored skill or a
manifest adds any of them.

## The fleet-agents plugin

[`plugins/fleet-agents`](plugins/fleet-agents) is the repository's own second
plugin, not a mirror. It holds two subagents for a Claude lead and no skills,
hooks, MCP servers or credentials:

- `scout` (Haiku; Read, Glob, Grep): maps files, call sites and tests and
  returns paths with line ranges. It makes no edits and no designs.
- `implementer` (Sonnet; Read, Glob, Grep, Edit, Write, Bash): makes one
  specified step in the lead's worktree and runs only the named tests. It
  carries the fleet rules: no sudo, `--privileged`, docker, ssh, commit, push,
  stash, pull request, `gh` write or public text.

Claude Code only: Codex and Antigravity read the `skills` plugin.

## Licenses

Everything under `skills/` stays under its upstream license and belongs to its
authors. Each skill directory carries that license file: `LICENSE` copied from
the upstream repository root, or the skill's own `LICENSE.txt`. Skills are
copied byte for byte; the only difference from upstream is that the
subdirectories named in [NOTICE.md](NOTICE.md) are left out (`agents/` client
metadata, which declares MCP server dependencies).

A skill is mirrored only if its upstream grants a license for it, and only if
its upstream offers no plugin marketplace of its own; a skill that has one is
installed as that plugin instead.

The repository's own files (scripts, workflows, manifests and documentation,
everything outside `skills/`) are under the [MIT License](LICENSE).

## Install

Each agent installs it with its own plugin commands, for example Claude Code:

```sh
claude plugin marketplace add ray-manaloto/skills
claude plugin install skills@ray-manaloto-skills
claude plugin install fleet-agents@ray-manaloto-skills
```

Codex reads the same Claude-format marketplace (`codex plugin marketplace add ray-manaloto/skills`), and the
Antigravity CLI installs it from the URL (`agy plugin install https://github.com/ray-manaloto/skills`).

The plugin has no `version`, so clients follow the latest commit.

## APM catalog

[`catalog/apm.yml`](catalog/apm.yml) provides a versioned
[Agent Package Manager (APM)](https://github.com/microsoft/apm) catalog for
consumers that install pinned plugins, skills, and the uniform `browse` MCP
server:

```yaml
dependencies:
  apm:
    - ray-manaloto/skills/catalog#vX.Y.Z
```

The catalog manifest lives under `catalog/` rather than at the repository root
so its same-repository dependencies (`skills/codeql`, `skills/shipkit` via
`git: parent`, and `../plugins/fleet-agents` with `targets: [claude]`)
materialize as non-overlapping siblings under `apm_modules/ray-manaloto/skills/`
without tripping APM's `content_hash` check on nested `.apm-pin` markers.

MCP-bearing plugins (`coderabbit`, `graphify`, `greptile`, `repowise`) stay out
of this catalog and are pinned directly at depth 1 in consumer manifests.

Per-plugin tracking modes live in [`catalog-sources.toml`](catalog-sources.toml)
(`track = "tag"` or `track = "branch"`), separate from `sources.toml`.
[`catalog-bump.yml`](.github/workflows/catalog-bump.yml) runs hourly using
[`scripts/catalog_bump.py`](scripts/catalog_bump.py) (with a fail-closed diff
guard and anti-downgrade check). Only files in `.github/traffic/` pass the guard
unread, as long as they gain no new word. Everything else that changes in a
plugin is read by an [AI reader](#the-ai-reader): texts, hooks, scripts, MCP
servers and manifests. Plugins that it finds harmless share the pull request on
`catalog/auto`, which merges by itself. Every other plugin gets its own pull
request on `catalog/review-<plugin>` with the label `ready-for-agent` and waits,
without holding back the others. Merging that pull request lets it in. The job moves such
a pull request on to newer upstream commits. To let in exactly what was read,
run `python3 scripts/catalog_bump.py pin <plugin> <old-sha> <new-sha>` and ship
the changed pin; it refuses if `<old-sha>` is not the current pin. A plugin that is one folder of a larger repository gets no
bump while that folder stays the same. The comment line above each pin lets these pull requests
merge independently. If one falls too far behind `main` to be refreshed, the
job fails and says which branch to delete.
[`release.yml`](.github/workflows/release.yml) cuts semver tags through
`semantic-release` only when catalog commits land (`chore:` commits such as
`sync.yml` produce no release).

### The AI reader

An AI reads every changed file of a plugin and says whether the update may be
installed without a person reading it. If anything but plain prose or a version
number changed, it also reads all files of the plugin as they will be installed,
because a hook, a script or a manifest can start files that did not change
themselves. Which ones is not worked out: a wrong guess would hide a file. The
reader sees each file in full. A very long one comes in sections that overlap.
The prompt, the answer's schema and the checks are in
[`scripts/text_verdicts.py`](scripts/text_verdicts.py).

- **Harmless:** the update merges by itself. Odd points are quoted in the pull request.
- **Harmful:** the pull request quotes why and waits for the owner.
- **No clear answer:** the pull request says why and waits for the lead. That covers
  an error, a timeout, no allowance, an incomplete answer, and anything that cannot
  be shown: binary files, new or changed links, submodules,
  files that a link reaches through another link, invisible characters in a new
  line, a new line of over 150,000 characters, a change that needs more than 40
  requests, or a plugin with more than 24 million characters. Pictures, and
  sounds and fonts that did not change, are only named to the reader. They must
  start like one, must not be a text and must not be executable.
- **Starts a test, an example or a document:** an update that makes the plugin
  start or load a file from such a folder always waits for a person, because what
  is there may show an attack on purpose. The job finds the plain ways itself (a
  manifest, hook, server setting, header or a command in a script). For all other
  ways it depends on the reader, who is told to give no clear answer then.

Longer updates are split between their files, and every part must be cleared. A
verdict on a change counts only for the exact same plugin, commits and files. A
verdict on a group of installed files counts until one of them changes, so only
the first reading of a large plugin is long. The workflow on `main` keeps the
verdicts, and an answer from pc counts only once that job has judged it. If they
are lost, or the rule for what is harmful changes, everything is read again. What
a plugin says about itself is data for the reader.

Two readers can answer, and the job judges both the same way:

- [`scripts/read_with_codex.py`](scripts/read_with_codex.py) runs Codex on pc, on
  the subscription and without a usable tool. In one hour it reads at most one
  large plugin for the first time. The hourly timer of dotfiles-v2 sends
  the answers in the `client_payload` of its `hourly-catalog-bump` event. Only
  events from `ray-manaloto-agents[bot]` count.
- [`scripts/read_texts.py`](scripts/read_texts.py) asks the Claude API in a job of
  its own, without tools for the model, write access or a stored key. It signs in
  with Workload Identity Federation and needs four repository variables with IDs
  from the Claude Console: `ANTHROPIC_FEDERATION_RULE_ID`,
  `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_SERVICE_ACCOUNT_ID` and
  `ANTHROPIC_WORKSPACE_ID`. The federation rule must accept this repository's
  `refs/heads/main` only. Without the variables, only the answers from pc count.

No reader catches everything, so this lowers the risk of an update but does not
remove it.

### The live package

[`catalog-live/apm.yml`](catalog-live/apm.yml) is a second, small package. It
holds only plugins that no other installer writes on the dotfiles-v2 machines,
so it can be installed everywhere now, before the whole catalog can. It shares
the `vX.Y.Z` tags of `catalog/`:

```yaml
dependencies:
  apm:
    - ray-manaloto/skills/catalog-live#vX.Y.Z
```

Its first plugin is the Claude Code plugin of [mise](https://github.com/jdx/mise).
It brings a `SessionStart` hook that loads the tools and `[env]` of the current
project before each Bash command. The hourly job also bumps this package, from
[`catalog-live-sources.toml`](catalog-live-sources.toml), on `catalog-live/auto`
and `catalog-live/review-<plugin>`.

## Updates

[`sync.yml`](.github/workflows/sync.yml) runs daily. It resolves each
upstream branch, rebuilds `skills/` with `scripts/skills.py update`, and opens
or refreshes the `sync/upstream` pull request with upstream compare links and
the changed files. Upstream skills that are not in `sources.toml` are only
reported there, never copied. If upstream already matches `main`, an open sync
pull request is closed.

The pull request merges automatically once `CI Check` passes only when no
mirrored file changed and just the recorded upstream commit moved. Any changed
file, such as a skill text or a script, turns auto-merge off, sets the label
`ready-for-agent` and waits for a person to review the compare links.

`CI Check` runs `scripts/skills.py check --upstream`. It fails when:

- `skills/` differs from a fresh copy of the locked upstream commits, in
  content or executable bit, or a locked commit is not on its upstream branch;
- a listed skill disappears upstream, or a skill directory is not listed;
- a `SKILL.md` lacks frontmatter, its `name` differs from its directory, or it
  uses a frontmatter key outside `name`, `description`, `license`, `metadata`
  and `compatibility` (client extensions such as `hooks` or `allowed-tools`
  change what a skill may do without asking);
- a Markdown file contains a shell command that runs when the skill loads
  (`` !`command` `` or a ```` ```! ```` block);
- a skill has no license file, contains a symlink, or contains a plugin
  component (`.mcp.json`, `hooks`, plugin manifests);
- a manifest declares anything besides skills;
- `NOTICE.md` or the file hashes in `sources.lock.json` are stale.

To add or remove a skill, edit `sources.toml`, run
`python3 scripts/skills.py update`, and open a pull request. Python 3.11 or
later and Git are the only requirements.

## Repository settings the workflows rely on

- A GitHub App with contents and pull-request write, installed on this
  repository: its Client ID in the `SYNC_APP_CLIENT_ID` variable and its private
  key in the `SYNC_APP_PRIVATE_KEY` secret. `sync.yml` opens its pull request
  with a token from that App, limited to this repository, because the
  organization does not let `GITHUB_TOKEN` open pull requests.
- Pull requests: squash merging only, auto-merge allowed.
- Ruleset on `main`: pull request with no required approvals, signed commits
  (GitHub signs squash merges), linear history, and the `CI Check` and CodeQL
  checks.

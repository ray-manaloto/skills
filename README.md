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

## The repo-loops plugin

[`plugins/repo-loops`](plugins/repo-loops) is the repository's own third
plugin. It holds four skills that run on a schedule against the ray-manaloto
repos, each with a stdlib Python helper, and no hooks, MCP servers or
credentials. Nothing in it merges, approves or signs in.

- `upstream-radar` (every 3 hours, 7 AM to 10 PM Chicago): new releases of
  the tools in dotfiles-v2's release review list and risu729's presets,
  mapped to the files they touch, as at most three suggested tasks.
- `harness-watch` (same runs): Claude Code, Codex and agy releases, their
  official example repos, issues and blog posts (`scripts/harness_feed.py`),
  mapped to the harness config in dotfiles-v2, with Claude Code changes
  proposed as a mod or hook before any CLAUDE.md text.
- `drift-sweep` (same runs): version pins that differ across the repos or
  trail upstream (`scripts/drift_scan.py`), with a patch per repo and no push.
- `speedup-scout` (Tuesday and Friday nights, on the pc): one change per run,
  measured with interleaved runs and instruction counts
  (`scripts/interleave_bench.py`), saved as a patch, or added to one rolling
  draft pull request only when the owner says so.

Test cases live in `plugins/repo-loops/evals/<skill>/`, in the layout
`claude plugin eval` reads. [`plugins/repo-loops/README.md`](plugins/repo-loops/README.md) covers
where each loop runs.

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
claude plugin install repo-loops@ray-manaloto-skills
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
guard and anti-downgrade check), and
[`release.yml`](.github/workflows/release.yml) cuts semver tags through
`semantic-release` only when catalog commits land (`chore:` commits such as
`sync.yml` produce no release).

## Updates

[`sync.yml`](.github/workflows/sync.yml) runs daily. It resolves each
upstream branch, rebuilds `skills/` with `scripts/skills.py update`, and opens
or refreshes the `sync/upstream` pull request with upstream compare links and
the changed files. Upstream skills that are not in `sources.toml` are only
reported there, never copied. If upstream already matches `main`, an open sync
pull request is closed.

The pull request merges automatically once `CI Check` passes only when every
changed file is Markdown or a license file. Any other change, such as a script,
turns auto-merge off and waits for a person to review the compare links.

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
- a skill in one of the repository's own plugins (`plugins/*/skills/*`)
  breaks any of the skill rules above;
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

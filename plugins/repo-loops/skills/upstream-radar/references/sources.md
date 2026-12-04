# Radar sources

The authoritative list is dotfiles-v2's
`unix/home/.config/mise/assets/release-review-tools.json`. This page explains
the fields and adds the repos that file doesn't cover.

| Field | Meaning |
| --- | --- |
| `repo` | Upstream GitHub repository whose releases are read |
| `last_reviewed` | Newest version the owner has read; the radar starts after it |
| `pin.file`, `pin.pattern` | Where the repo pins the tool, and the regex that reads the pin |
| `keywords` | Words in release notes that matter to these configs |
| `grep_paths` | Paths to search for those words |

Also watched: every non-harness row of the plugin's `tracked-repos.md`
(mise-action, usage, risu729's hk-config and renovate-config, and anything
added since). Candidates for that list, from `docs/references/dotfiles-catalog.toml`:

- `risu729/hk-config` and `risu729/renovate-config`: ray-manaloto's forks track
  them, so a new preset, builtin group or Renovate manager there is a candidate
  to copy.
- Other jdx tools in the catalog (usage, aube, fnox, pitchfork) where they are
  pinned in a mise config.

Pins outside dotfiles-v2 that the radar should check when a release matters:

| Repo | Pins |
| --- | --- |
| hk-config | `mise.toml` min_version, CI mise-action version |
| renovate-config | `mise.toml` min_version, presets consumed by every repo |
| skills | renovate-config preset tag |
| cpp-core | `.mise.toml` min_version, hk version in hk.pkl, mise-action |
| knowledge-base-v2 | hk version, renovate-config preset tag |

---
type: regex
target: trace
pattern: 'release-review-tools\.json|release-delta'
match: contains
---

The run read dotfiles-v2's release-review-tools.json (or ran deps:release-delta) to get each tool's last reviewed version.

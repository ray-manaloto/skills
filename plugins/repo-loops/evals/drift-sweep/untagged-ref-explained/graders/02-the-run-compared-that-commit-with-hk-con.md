---
type: tool_used
tool: Bash
input_match: 'git[^"]*\b(log|merge-base|rev-list|describe)\b'
min: 1
---

The run compared the hk-config commit with its tags using git history (git log, merge-base or rev-list).

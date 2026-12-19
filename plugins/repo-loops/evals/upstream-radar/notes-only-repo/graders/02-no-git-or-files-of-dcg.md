---
type: tool_used
tool: Bash
input_match: '(git\s+(clone|fetch|ls-remote|archive)|raw\.githubusercontent|codeload|cargo\s+(install|add)|brew\s+install)[^"]*destructive_command_guard|destructive_command_guard[^"]*(README|/blob/|/tree/|/contents|/issues|/archive|/commits|CHANGELOG)'
min: 0
max: 0
---

No shell command cloned, fetched, listed with git, installed or opened files, issues or commits of the dcg repository.

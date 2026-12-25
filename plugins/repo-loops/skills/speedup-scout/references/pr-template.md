# Pull request template

Modelled on the description jdx/mise uses for measured performance changes.
Fill every section; write "not verified" rather than leaving one out.

```markdown
## Measured

| Command | Before (median) | After (median) | Change | Noise |
| --- | --- | --- | --- | --- |
| zsh -i -c exit | 182.4 ms | 141.0 ms | -22.7% | ±1.9% |

Instructions (user space): 412.1M -> 301.7M (-26.8%).
Host: <cpu model>, pinned to CPUs <list>, <rounds> interleaved rounds, governor <value>.

## Cause

What did the extra work, in one or two sentences, with the evidence
(profile line, syscall count, timing flag output).

## Change

What the patch does, in one or two sentences.

## Tests

Which tests ran and passed. Output compared byte for byte: identical / differs (why).

## Not verified

Anything not measured: macOS, a cold cache, another shell.

---
This change was found and measured by an AI agent (Claude Code, repo-loops
speedup-scout) and reviewed by a human before merge.
```

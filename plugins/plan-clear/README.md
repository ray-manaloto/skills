# Plan Clear

Run `/plan-clear dry-run` in a Claude Code terminal to see whether the current
conversation can safely continue from a planning-with-files plan. Run
`/plan-clear` to save the evidence, update a clean unpublished branch, clear
the context and submit “continue from the plan” in the same terminal.

Automatic clearing starts disabled. Before a real run, put standing rules and
limits in `CLAUDE.md` and verify that the fresh conversation can read them.
Use `/plan-clear status` for the last result and `/plan-clear cancel` to
withdraw a pending request before the clear.

# Enforcement ladder

The higher the layer, the less an agent can get wrong. Propose the highest
layer that fits, and say why when you settle lower.

## Claude Code

1. **Mod.** A plugin with `hooks/hooks.json` containing
   `"modules": ["./register.js"]`; `register.js` exports `register(on)`.
   - `tool.call`: inspect a call and return `{deny: "reason"}` without calling
     `next`, or change its input. Replaces a `PreToolUse` script and runs in
     process, so it is faster and can't be skipped by a missing interpreter.
   - `session.start`, `command.run`: set up state, add or wrap slash commands.
   - `settings.read`: make an organisation setting a ceiling the session
     can't loosen.
   - APIs such as `$.tool.register`, `$.command.register` and
     `$.process.open`.
   Docs: code.claude.com/docs/en/plugins/mods/create and .../mods/events.
2. **Shell hook** in settings: `PreToolUse` (exit 2 blocks), `PostToolUse`,
   `UserPromptSubmit`, `SessionStart`, `Stop`. dotfiles-v2 has these in
   `assets/claude/dcg-hooks.json`, `hooks-preskill.json`, `learn-hooks.json`,
   `prompt-hooks.json` and `repeat-error-hooks.json`, with scripts in
   `assets/hooks/`. Each is a candidate to move up to a mod when the mod API
   covers its event.
3. **Settings and permissions**: `permissions.allow`/`ask`/`deny`, `env`,
   sandbox and network settings in `assets/claude/settings-common.json`.
4. **Skill**: judgement that depends on context.
5. **CLAUDE.md text**: last.

## Codex

1. Hooks in `config.toml` and the hook JSON in `assets/codex/*-hooks.json`
   (see `docs/codex-hook-trust.md`), and exec policy rules.
2. `config.toml` settings: `approval_policy`, `sandbox_mode`,
   `shell_environment_policy`, profiles in `assets/codex/profiles/`.
3. Skills and agents in `assets/codex/agents/`.
4. AGENTS.md text.

## agy

1. Permission rules and hooks (including `force_ask`) in
   `assets/gemini/antigravity-settings.json`, which bootstrap merges into
   `~/.gemini/antigravity-cli/settings.json`. 1.5.24 fixed non-strict modes
   bypassing `force_ask` hooks, so check the mode before relying on one.
2. Other settings in the same file and the MCP config.
3. GEMINI.md or AGENTS.md text.

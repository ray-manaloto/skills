---
name: openai-platform-api-key
description: Configure OPENAI_API_KEY via Doppler and a scoped fnox proxy profile instead of local .env files or shell exports.
---

# OpenAI Platform API Key

Never write `OPENAI_API_KEY` to `.env`, `.env.local`, or shell profiles, and never export or paste raw keys in the shell or chat.

1. Store the key in Doppler: copy it to your clipboard and run `pbpaste | mise run secret:set` (name: `OPENAI_API_KEY`).
2. Route `api.openai.com` calls through a scoped `fnox` profile with a matching `[[proxy.rules]]` entry for that secret and domain: `fnox -c ~/.config/fnox/<profile>.toml -P <profile> --non-interactive proxy run -- <cmd>`.
3. If no profile carries that rule yet, add one in `dotfiles-v2`'s `fnox` config (via a PR there) rather than putting the key in the environment.

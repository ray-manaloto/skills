---
name: openai-platform-api-key
description: Configure OPENAI_API_KEY via Doppler and fnox proxy instead of local .env files or shell exports.
---

# OpenAI Platform API Key

Never write `OPENAI_API_KEY` to `.env`, `.env.local`, or shell profiles, and never export or paste raw keys in the shell or chat.

1. Store the key in Doppler: copy it to your clipboard and run `pbpaste | mise run secret:set` (name: `OPENAI_API_KEY`).
2. Read it at run time through `fnox --non-interactive proxy run -- <cmd>`.

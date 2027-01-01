# gemini-proxy

Streaming reverse proxy (FastAPI + httpx) that forwards any request to the Google
Generative Language API, preserving all headers (including `x-goog-api-key`) and
streaming the response back unmodified (SSE / `alt=sse` supported end-to-end).

## Upstream

`UPSTREAM_BASE` defaults to `https://generativelanguage.googleapis.com`.
Override it with an env var to point at another `*.googleapis.com` host.

## Local run

```powershell
pip install -r requirements.txt
$env:GEMINI_API_KEY="<key>"
uvicorn main:app --host 0.0.0.0 --port 8000
```

## Usage

```powershell
curl.exe -s "http://127.0.0.1:8000/v1beta/models?key=$env:GEMINI_API_KEY"

curl.exe -N -s -X POST `
  "http://127.0.0.1:8000/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse" `
  -H "x-goog-api-key: $env:GEMINI_API_KEY" `
  -H "Content-Type: application/json" `
  -d '{\"contents\":[{\"parts\":[{\"text\":\"Say hi\"}]}]}'
```

Point the Gemini CLI at the proxy:

```powershell
[Environment]::SetEnvironmentVariable("GOOGLE_GEMINI_BASE_URL", "https://<service>.onrender.com", "User")
```

## Anthropic Messages API (Claude Code bridge)

`anthropic_compat.py` exposes Anthropic-compatible endpoints backed by the same
OpenAI-style gateway, so Anthropic clients can run on Gemini:

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/messages` | Anthropic Messages API (text, images, tools, SSE streaming) |
| `POST /v1/messages/count_tokens` | Rough token estimate for a Messages payload |

Auth: `x-api-key` or `Authorization: Bearer <PROXY_AUTH_TOKEN>`.
Model mapping: `claude*` ids are rewritten to `ANTHROPIC_DEFAULT_MODEL`
(default `gemini-2.5-flash`); a JSON map can be supplied via
`ANTHROPIC_MODEL_MAP` (e.g. `{"claude-sonnet-4-5":"gemini-2.5-pro"}`).

```powershell
$env:ANTHROPIC_BASE_URL="https://gemini-proxy-bssr.onrender.com"
$env:ANTHROPIC_AUTH_TOKEN=$env:PROXY_AUTH_TOKEN
claude -p "say hi"
```

## Web chat

The built-in chat page offers model selection, a sandbox (`run_bash`), web search,
plugins, cross-device sync (`GITHUB_DB_TOKEN`, `GITHUB_DB_REPO`) and password or
fingerprint login.

## Aggregators

Any OpenAI-compatible API (OpenRouter and others) is added with environment variables in Render,
no code changes. Pick any Latin name instead of `OPENROUTER`:

| Variable | Value |
| --- | --- |
| `AGG_OPENROUTER_URL` | `https://openrouter.ai/api/v1` |
| `AGG_OPENROUTER_KEY` | key, or several separated by commas |
| `AGG_OPENROUTER_MODELS` | optional: comma-separated model ids to show (default: all) |

Models appear in the chat as `openrouter/<model id>`.

Accounts on the free plan get only free (`:free`) and cheap models (Gemini flash-lite, Gemma, Nemotron nano);
`FREE_PLAN_MODELS` adds more (comma-separated full ids). The owner, the API token and paid plans get everything.
A paid aggregator model that also has a free copy is hidden from the list.

## Accounts

Sign in with a name and password. `users.json` in the database repo keeps scrypt hashes.

The login is remembered on the device in a cookie for `SESSION_DAYS` (30) days after the last visit
and survives server restarts: the signing key comes from `SESSION_SECRET` or, without it, from
`session.key` in the database repo. Auto-lock is off by default; each account can turn it on per device in
Settings → Аккаунт. `LOCK_MINUTES` forces it for everyone.

- The owner account (`OWNER_NAME`, default `1f`) keeps all data that existed before accounts.
  Its password is `OWNER_PASSWORD` (falls back to `APP_PASSWORD`) until changed in the chat.
- Registration needs an invite: the owner copies the link in Settings → Аккаунт (`/register#invite=<code>`),
  so the new person only picks a name and a password. Set `INVITE_CODE` to change the code.
- Without an invite a person also gives an e-mail and types the 6-digit code sent to it. Such an account
  has no privileges (free plan, no sandbox); the owner sees the address in the admin panel. To turn this on,
  create a project at script.google.com with the code below, deploy it as a web app (execute as: me,
  access: anyone) and set `MAIL_SCRIPT_URL` and `MAIL_SCRIPT_KEY` on the server.

  ```js
  function doPost(e) {
    const d = JSON.parse(e.postData.contents)
    if (d.key !== 'PUT-YOUR-SECRET-HERE') return ContentService.createTextOutput('no')
    MailApp.sendEmail(d.to, d.subject, d.text)
    return ContentService.createTextOutput('ok')
  }
  ```
- Other accounts store chats in `users/<id>/`. Invited ones get an isolated sandbox, which the owner can turn off.
- All accounts share the server's Gemini keys. `APP_PASSWORD` must stay set: stored tokens are
  encrypted with a key derived from it.

## Prompt caching

Each chat keeps one API key while it works, because provider caches belong to the key's project.
Send `X-Session-Id` to name the session; otherwise it is derived from the first user message.
OpenRouter gets `session_id` (plus `cache_control` for `anthropic/*`), OpenAI gets `prompt_cache_key`;
Gemini, DeepSeek and others cache an unchanged prefix automatically. Caching is best effort and
starts only above a provider minimum (about 1-6 thousand tokens). The chat shows cached tokens
under each answer when the provider reports them.

## Long-term memory

The web chat model has `memory_search`, `memory_save` and `memory_delete`. Entries are stored in
`memory.json` (`users/<id>/memory.json`) in the database repo. Turn it off or delete entries in
Settings → Память. API clients do not get these tools.

## History compaction

In the web chat, type `/compact` (or `/compact what to keep`) to summarize the session by hand.
The old messages stay on screen but are no longer sent to the model; "Отменить сжатие" undoes it.

When a chat has more than `COMPACT_MAX_MESSAGES` (40) messages, the older part is
replaced with a summary made by the same model; at least `COMPACT_KEEP_MESSAGES` (20)
recent messages stay as they are. Summaries are cached in memory. If summarizing
fails (for example HTTP 429), the full history is sent.

## Web search

`/search` queries Bing, Wikipedia and Google News from the server
(no API keys) and reads the top pages. A full URL as the query reads that page.

## Plugin settings sync

Plugins, their on/off and hook switches, and MCP tokens sync between devices. Tokens are
encrypted in the database repo with a key derived from `APP_PASSWORD`.

## Assistant plugins

Mail, Telegram bot, your own Telegram account and GitHub are built-in plugins, off by default. Fill them in under
Settings → Помощник. Sending and changing anything asks for confirmation in the browser.
Mail is read over IMAP with an app password. Render's free plan blocks SMTP ports, so
sending goes through your own Google Apps Script web app (the code is in the settings).

## Your Telegram account (Telethon)

A user client (MTProto), not a bot: list chats and unread, read and search messages, and,
after a confirmation in the browser, send, edit, delete, join, leave and mark as read.

1. Open <https://my.telegram.org>, sign in with your phone number, choose
   *API development tools*, create an app and copy `api_id` and `api_hash`.
2. In the chat: Settings → Помощник → Мой Telegram. Enter both and your phone
   (`+375...`), press *Получить код*, type the code Telegram sends you, then your
   two-step password if you have one.

The session gives full access to the account. The server encrypts it (key derived from
`APP_PASSWORD` and `SESSION_SECRET`) before it reaches the browser or the sync database;
changing either means signing in again. *Выйти из Telegram* revokes the session.

Limits: one chat per action, 5 actions per minute and 30 per hour, no automatic retry after
`FloodWait`. Telegram may restrict accounts that automate spam. Message text that the model
reads is untrusted; turn web search off while working with private chats.

## Voice mode

The headphones button starts a conversation: the browser's speech recognition (Google in Chrome)
listens, Fish Audio (`/tts`) speaks for every account with a shared key (`FISH_API_KEY` is the fallback); `/tts/voices` searches the voice library;
the model is always `s3-pro-free`.

## Sandbox files

With `GITHUB_DB_TOKEN` set, files in the sandbox folder are saved to `sandbox.zip` in
the database repo and restored after a restart. Limits: 5 MB per file, 20 MB in total,
8 MB archived. `node_modules`, virtualenvs and caches are not saved.

## Reasoning stays out of answers

The web chat sends `quiet_tools: true`. Text that the model writes right before a tool call
("Let me check...") goes to the reasoning block instead of the answer (`narration.py`).
API clients are not affected.

## Plugin hooks

`command` hooks for `SessionStart`, `UserPromptSubmit`, `PreToolUse` and `PostToolUse`
run in the sandbox. They are off until enabled per plugin. dsh plugin code does not run.

## Tests

```powershell
python -m unittest discover -s tests -t .
```

## Health

`GET /healthz` -> `{"status":"ok","upstream":"..."}`

## Deploy (Render)

```powershell
$env:RENDER_API_KEY="<token>"; python deploy_render.py
```

The script creates a free `web_service` from this repo, waits for the deploy and
prints the public URL. It never stores the token in the repository.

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

## History compaction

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

Mail, Telegram and GitHub are built-in example plugins, off by default. Fill them in under
Settings → Помощник. Sending and changing anything asks for confirmation in the browser.
Mail is read over IMAP with an app password. Render's free plan blocks SMTP ports, so
sending goes through your own Google Apps Script web app (the code is in the settings).

## Voice mode

The 🎧 button starts a conversation: the browser's speech recognition (Google in Chrome)
listens, Fish Audio (`/tts`) speaks. Set the key in Settings → Голос or `FISH_API_KEY`;
`FISH_MODEL` defaults to `s2.1-pro-free`.

## Sandbox files

With `GITHUB_DB_TOKEN` set, files in the sandbox folder are saved to `sandbox.zip` in
the database repo and restored after a restart. Limits: 5 MB per file, 20 MB in total,
8 MB archived. `node_modules`, virtualenvs and caches are not saved.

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

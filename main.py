import base64
import hmac
import os
import time
import json
import uuid
import asyncio
import io
import sys
import traceback
import subprocess
import tempfile
import contextlib
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_FALLBACK_MODELS = [
    m.strip()
    for m in (os.getenv("GEMINI_FALLBACK_MODELS", "") or "").replace(";", ",").split(",")
    if m.strip()
]
GEMINI_DEFAULT_MODEL = (os.getenv("GEMINI_DEFAULT_MODEL", "") or "").strip() or "gemini-2.5-flash"
TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=300.0, pool=30.0)
RETRY_STATUS = {401, 402, 403, 429, 503}

GENERATED_FILES_STORE = {}

# Sandbox config
SANDBOX_TIMEOUT = int(os.getenv("SANDBOX_TIMEOUT", "") or 30)
SANDBOX_MAX_OUTPUT = int(os.getenv("SANDBOX_MAX_OUTPUT", "") or 100_000)
SANDBOX_CWD = os.getenv("SANDBOX_CWD", "") or "/tmp"

MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", "") or 48 * 1024 * 1024)
MAX_INLINE_FILE_BYTES = int(os.getenv("MAX_INLINE_FILE_BYTES", "") or 16 * 1024 * 1024)
TEXT_PART_TYPES = {"text", "input_text", "output_text", "summary_text"}
IMAGE_PART_TYPES = {"image_url", "input_image", "image", "image_base64", "input_image_url"}
FILE_PART_TYPES = {
    "file", "input_file", "file_data", "file_url", "input_file_data", "attachment",
    "document", "audio", "input_audio", "audio_url", "video", "input_video",
}
TEXTUAL_MIME = ("text/", "application/json", "application/xml", "application/csv", "application/x-yaml")


def is_bad_key(status: int, text: str) -> bool:
    if status in RETRY_STATUS:
        return True
    return status == 400 and any(
        s in (text or "") for s in ("API_KEY_INVALID", "API key not valid", "API key expired")
    )


def parse_keys(name: str):
    raw = os.getenv(name, "") or ""
    for ch in (";", "\n", "\r", "\t", " "):
        raw = raw.replace(ch, ",")
    return [k.strip() for k in raw.split(",") if k.strip()]


class KeyPool:
    def __init__(self, *env_names: str):
        self.env_names = tuple(n for n in env_names if n)
        self.keys = []
        self.cursor = 0

    def refresh(self):
        keys = []
        for env_name in self.env_names:
            for key in parse_keys(env_name):
                if key not in keys:
                    keys.append(key)
        self.keys = keys
        if self.keys:
            self.cursor %= len(self.keys)
        else:
            self.cursor = 0

    def order(self):
        if not self.keys:
            return []
        start = self.cursor % len(self.keys)
        self.cursor = (start + 1) % len(self.keys)
        return self.keys[start:] + self.keys[:start]


gemini_pool = KeyPool("GEMINI_API_KEYS", "GEMINI_API_KEY")


@asynccontextmanager
async def lifespan(app: FastAPI):
    gemini_pool.refresh()
    yield


app = FastAPI(title="gemini-openai-gateway", lifespan=lifespan)


def auth_token(request: Request) -> str:
    header = request.headers.get("authorization", "") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return (request.headers.get("x-api-key", "") or "").strip()


def error_response(message: str, status: int, etype: str = "invalid_request_error",
                   code: str = None, param: str = None):
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": etype, "param": param, "code": code}},
    )


def guard(request: Request):
    expected = (os.getenv("PROXY_AUTH_TOKEN", "") or "").strip()
    if not expected:
        return None
    if not hmac.compare_digest(auth_token(request).encode(), expected.encode()):
        return error_response("Invalid API key provided.", 401, "invalid_request_error", "invalid_api_key")
    return None


def upstream_headers(key: str, stream: bool = False):
    return {
        "Authorization": f"Bearer {key}",
        "x-goog-api-key": key,
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": "openai-gateway/1.0",
    }


def gemini_model(model: str) -> str:
    name = model.strip()
    low = name.lower()
    for prefix in ("models/", "google/", "gemini/"):
        if low.startswith(prefix) and not low.startswith("gemini-"):
            name = name[len(prefix):].strip()
            low = name.lower()
            break
    if low.startswith(("gemini", "gemma")):
        return name
    return GEMINI_DEFAULT_MODEL


def is_upstream_failure(result) -> bool:
    status = getattr(result, "status_code", 200)
    return status in RETRY_STATUS or status >= 500


def is_model_not_found(result) -> bool:
    return getattr(result, "status_code", 200) == 404


def process_reasoning_and_sandbox(body):
    """
    Согласование с фронтом:
    - reasoning_effort — стандартное OpenAI-поле, Gemini OpenAI-compat его понимает.
      НЕ заворачиваем в extra_body (это SDK-концепт, в raw HTTP ломает запрос).
    - Директиву про песочницу/поиск добавляем только если фронт реально передал
      соответствующий tool. Не форсим code_interpreter.
    """
    effort = body.pop("reasoning_effort", None)
    if effort in ("low", "medium", "high", "minimal"):
        body["reasoning_effort"] = effort

    messages = body.get("messages")
    if not isinstance(messages, list):
        return body

    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    tool_names, has_native_code = set(), False
    for t in tools:
        if not isinstance(t, dict):
            continue
        tt = str(t.get("type") or "").lower()
        if tt in ("code_interpreter", "code_execution") or "code_execution" in t:
            has_native_code = True
        fn = t.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            tool_names.add(str(fn["name"]))

    has_sandbox = has_native_code or bool(tool_names & {"run_bash", "run_python", "run_code", "bash", "python"})
    has_search = "web_search" in tool_names

    directive_parts = []
    if has_sandbox:
        sandbox_tool = next((n for n in ("run_bash", "run_python", "run_code", "bash", "python") if n in tool_names), "run_bash")
        directive_parts.append(
            f"[Mandatory Execution Directive]: You have a sandbox tool named '{sandbox_tool}'. "
            "Always call it to execute and verify code before answering — never guess results of calculations. "
            "Each call is a fresh process; state does not persist between calls."
        )
    if has_search:
        directive_parts.append(
            "For anything time-sensitive (news, versions, prices, dates, releases) call web_search first and cite source URLs."
        )

    if directive_parts:
        directive = " ".join(directive_parts)
        has_system = False
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "system":
                content = msg.get("content")
                if isinstance(content, str):
                    if "Mandatory Execution Directive" not in content:
                        msg["content"] = content + "\n\n" + directive
                elif isinstance(content, list):
                    if not any(isinstance(p, dict) and "Mandatory Execution Directive" in (p.get("text") or "") for p in content):
                        content.append({"type": "text", "text": directive})
                has_system = True
                break
        if not has_system:
            messages.insert(0, {"role": "system", "content": directive})

    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if calls and isinstance(calls[0], dict) and not calls[0].get("extra_content"):
            calls[0]["extra_content"] = {"google": {"thought_signature": "skip_thought_signature_validator"}}

    return body


def extract_error(text: str, status: int):
    try:
        payload = json.loads(text)
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            return payload["error"].get("message") or text[:400]
        if isinstance(payload, dict) and isinstance(payload.get("error"), str):
            return payload["error"]
    except Exception:
        pass
    return (text or f"upstream returned {status}")[:400]


def compact_context(body: dict, max_messages: int = 35):
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) <= max_messages:
        return body

    system_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
    other_messages = [m for m in messages if isinstance(m, dict) and m.get("role") != "system"]

    if len(other_messages) > max_messages:
        recent = other_messages[-max_messages:]
        summary_msg = {"role": "system", "content": "[Gateway Context Compression]: Older messages were compacted."}
        body["messages"] = system_messages + [summary_msg] + recent
    return body


@app.get("/")
@app.get("/health")
@app.get("/healthz")
async def health():
    return {
        "status": "ok",
        "gemini_keys": len(gemini_pool.keys),
        "default_model": GEMINI_DEFAULT_MODEL,
        "sandbox": True,
        "local_sandbox": True,
        "stored_files": len(GENERATED_FILES_STORE),
    }


@app.post("/files/create")
async def create_artifact_file(request: Request):
    blocked = guard(request)
    if blocked is not None:
        return blocked
    try:
        data = await request.json()
        filename = data.get("filename", "artifact.txt")
        content = data.get("content", "")
        file_id = uuid.uuid4().hex
        GENERATED_FILES_STORE[file_id] = {"filename": filename, "content": content}
        return {
            "file_id": file_id,
            "filename": filename,
            "download_url": f"/files/download/{file_id}",
        }
    except Exception as exc:
        return error_response(f"Failed to create file: {str(exc)}", 400)


@app.get("/files/download/{file_id}")
async def download_artifact_file(file_id: str):
    file_info = GENERATED_FILES_STORE.get(file_id)
    if not file_info:
        return error_response("File not found or expired.", 404, "api_error", "file_not_found")
    return Response(
        content=file_info["content"].encode("utf-8"),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{file_info['filename']}"
        },
    )


@app.post("/search")
async def web_search(request: Request):
    blocked = guard(request)
    if blocked is not None:
        return blocked
    try:
        query = str((await request.json())["query"]).strip()
    except Exception:
        query = ""
    if not query:
        return error_response("query is required", 400)

    model = gemini_model(os.getenv("SEARCH_MODEL", ""))
    url = f"{GEMINI_BASE.removesuffix('/openai')}/models/{model}:generateContent"
    today = time.strftime("%Y-%m-%d", time.gmtime())
    prompt = f"Today is {today}. Search the web and report newest reliable facts with dates. Query: {query}"
    payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "tools": [{"google_search": {}}]}
    status, message = 503, "no keys available"

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for key in gemini_pool.order():
            try:
                resp = await client.post(url, json=payload, headers={"x-goog-api-key": key})
            except httpx.HTTPError as exc:
                status, message = 502, f"upstream connection failed: {exc.__class__.__name__}"
                continue
            if resp.status_code >= 400:
                status, message = resp.status_code, extract_error(resp.text, resp.status_code)
                if is_bad_key(resp.status_code, resp.text) or resp.status_code >= 500:
                    continue
                break
            try:
                data = resp.json()
            except Exception:
                status, message = 502, "upstream returned non-JSON"
                continue
            candidate = (data.get("candidates") or [{}])[0] or {}
            parts = (candidate.get("content") or {}).get("parts") or []
            meta = candidate.get("groundingMetadata") or {}
            sources = [c["web"] for c in (meta.get("groundingChunks") or []) if isinstance(c, dict) and c.get("web")]
            return {
                "answer": "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")),
                "queries": meta.get("webSearchQueries") or [],
                "sources": [
                    {"title": s.get("title") or "источник", "url": s.get("uri")}
                    for s in sources if isinstance(s, dict)
                ],
            }
    return error_response(message, status, "api_error", "search_error")


def _truncate_output(output: str) -> str:
    if SANDBOX_MAX_OUTPUT > 0 and len(output) > SANDBOX_MAX_OUTPUT:
        return output[:SANDBOX_MAX_OUTPUT] + f"\n... [output truncated at {SANDBOX_MAX_OUTPUT} bytes]"
    return output


def _run_bash_subprocess(command: str, timeout: int):
    try:
        proc = subprocess.run(
            ["bash", "-c", command],
            capture_output=True, text=True, timeout=timeout,
            cwd=SANDBOX_CWD if os.path.isdir(SANDBOX_CWD) else None,
        )
    except subprocess.TimeoutExpired:
        return False, f"Command timed out after {timeout}s", 124
    except FileNotFoundError:
        return False, "bash binary not found on server", 127
    except Exception as exc:
        return False, f"Subprocess error: {exc.__class__.__name__}: {exc}", 1
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, _truncate_output(output or "Executed successfully with no output."), proc.returncode


def _run_python_subprocess(code: str, timeout: int):
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(code)
            path = f.name
    except Exception as exc:
        return False, f"Could not write temp file: {exc}", 1
    try:
        proc = subprocess.run(
            [sys.executable, path],
            capture_output=True, text=True, timeout=timeout,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode == 0, _truncate_output(output or "Executed successfully with no output."), proc.returncode
    except subprocess.TimeoutExpired:
        return False, f"Timed out after {timeout}s", 124
    except Exception as exc:
        return False, f"Python subprocess error: {exc.__class__.__name__}: {exc}", 1
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


@app.post("/sandbox/run")
async def sandbox_run(request: Request):
    """'command' → bash -c, 'code'/'script' → python. Формат: {success, code, output}."""
    blocked = guard(request)
    if blocked is not None:
        return blocked
    try:
        body = await request.json()
    except Exception as exc:
        return error_response(f"Invalid JSON: {exc.__class__.__name__}", 400)
    if not isinstance(body, dict):
        return error_response("Body must be an object", 400)

    command = body.get("command")
    code = body.get("code") or body.get("script")
    if not command and not code:
        return error_response("Provide 'command' (bash) or 'code' (python).", 400, "invalid_request_error", "no_code")

    loop = asyncio.get_event_loop()
    try:
        if command:
            success, output, exit_code = await asyncio.wait_for(
                loop.run_in_executor(None, _run_bash_subprocess, str(command), SANDBOX_TIMEOUT),
                timeout=SANDBOX_TIMEOUT + 5,
            )
        else:
            success, output, exit_code = await asyncio.wait_for(
                loop.run_in_executor(None, _run_python_subprocess, str(code), SANDBOX_TIMEOUT),
                timeout=SANDBOX_TIMEOUT + 5,
            )
    except asyncio.TimeoutError:
        success, output, exit_code = False, f"Timed out after {SANDBOX_TIMEOUT}s", 124

    return JSONResponse({
        "success": success,
        "code": exit_code,
        "output": output or "Executed successfully with no output.",
    })


@app.get("/chat")
async def chat_page():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat.html")
    if not os.path.exists(path):
        return error_response("chat.html not found on server.", 404, "api_error", "chat_ui_missing")
    return FileResponse(path)


async def json_chat(url: str, body: dict, keys):
    last_status = 502
    last_message = "no keys available"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for key in keys:
            for attempt in range(3):
                try:
                    resp = await client.post(url, json=body, headers=upstream_headers(key))
                except httpx.HTTPError as exc:
                    last_status = 502
                    last_message = f"upstream connection failed: {exc.__class__.__name__}"
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                if is_bad_key(resp.status_code, resp.text):
                    last_status = 401 if resp.status_code == 400 else resp.status_code
                    last_message = extract_error(resp.text, resp.status_code)
                    break
                if resp.status_code >= 500:
                    last_status = resp.status_code
                    last_message = extract_error(resp.text, resp.status_code)
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                if resp.status_code >= 400:
                    return error_response(
                        extract_error(resp.text, resp.status_code),
                        resp.status_code, "api_error", "upstream_error",
                    )
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/json"),
                )
    status = last_status if last_status in RETRY_STATUS else 502
    return error_response(f"all keys failed ({last_status}): {last_message}", status, "api_error", "upstream_error")


async def stream_chat(url: str, body: dict, keys):
    client = httpx.AsyncClient(timeout=TIMEOUT)
    upstream = None
    last_status = 502
    last_message = "no keys available"
    for key in keys:
        for attempt in range(2):
            try:
                request = client.build_request("POST", url, json=body, headers=upstream_headers(key, True))
                resp = await client.send(request, stream=True)
            except httpx.HTTPError as exc:
                last_status = 502
                last_message = f"upstream connection failed: {exc.__class__.__name__}"
                await asyncio.sleep(1.0)
                continue
            if resp.status_code >= 400:
                try:
                    text = (await resp.aread()).decode("utf-8", "ignore")
                except Exception:
                    text = ""
                if is_bad_key(resp.status_code, text) or resp.status_code >= 500:
                    last_status = 401 if resp.status_code == 400 else resp.status_code
                    last_message = extract_error(text, resp.status_code)
                    await resp.aclose()
                    await asyncio.sleep(1.5)
                    break
                await resp.aclose()
                await client.aclose()
                return error_response(
                    extract_error(text, resp.status_code),
                    resp.status_code, "api_error", "upstream_error",
                )
            upstream = resp
            break
        if upstream:
            break

    if upstream is None:
        await client.aclose()
        status = last_status if last_status in RETRY_STATUS else 502
        return error_response(f"all keys failed ({last_status}): {last_message}", status, "api_error", "upstream_error")

    async def relay():
        try:
            async for chunk in upstream.aiter_bytes():
                if chunk:
                    yield chunk
        except httpx.HTTPError as exc:
            error = {"error": {"message": f"upstream stream broken: {exc.__class__.__name__}", "type": "api_error"}}
            yield f"\n\ndata: {json.dumps(error)}\n\n".encode()
        finally:
            try:
                await upstream.aclose()
            except Exception:
                pass
            await client.aclose()

    return StreamingResponse(
        relay(),
        status_code=200,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def unhandled_exception_handler(request: Request, exc: Exception):
    return error_response(
        f"Gateway internal error: {exc.__class__.__name__}: {str(exc)[:200]}",
        500, "api_error", "gateway_error",
    )


app.add_exception_handler(Exception, unhandled_exception_handler)


def _part_text(part):
    for key in ("text", "input_text", "content", "summary"):
        value = part.get(key)
        if isinstance(value, str):
            return value
    return ""


def _part_url(part, depth: int = 0):
    if depth > 8 or not isinstance(part, dict):
        return ""
    for key in (
        "image_url", "url", "file_url", "file_data", "file_data_url", "data",
        "image_base64", "base64", "b64_json", "input_image", "file", "image", "audio",
    ):
        value = part.get(key)
        if isinstance(value, dict):
            value = _part_url(value, depth + 1)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _mime_of(url):
    if not url.startswith("data:"):
        return ""
    head = url[5:].split(",", 1)[0]
    return head.split(";", 1)[0].strip().lower()


def _decode_text_data_url(url):
    if not url.startswith("data:") or ";base64," not in url:
        return ""
    payload = url.split(";base64,", 1)[1]
    try:
        raw = base64.b64decode(payload + "===")
    except Exception:
        return ""
    for encoding in ("utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(encoding)
        except Exception:
            continue
    return ""


def _part_name(part, depth: int = 0):
    if depth > 8 or not isinstance(part, dict):
        return ""
    for key in ("filename", "name", "file_name", "title"):
        value = part.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("file", "image_url", "file_data", "input_file", "document", "attachment"):
        value = part.get(key)
        if isinstance(value, dict):
            found = _part_name(value, depth + 1)
            if found:
                return found
    return ""


def normalize_multimodal(body):
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list):
            message["content"] = str(content)
            continue
        parts = []
        notes = []
        for part in content:
            if isinstance(part, str):
                parts.append({"type": "text", "text": part})
                continue
            if not isinstance(part, dict):
                continue
            kind = str(part.get("type") or "").strip().lower().replace("-", "_")
            text = _part_text(part)
            url = _part_url(part)
            mime = _mime_of(url)
            name = _part_name(part) or kind or "file"
            if kind == "input_audio" and isinstance(part.get("input_audio"), dict):
                parts.append(part)
                continue
            if kind in TEXT_PART_TYPES or (text and not url):
                parts.append({"type": "text", "text": text})
                continue
            if kind in IMAGE_PART_TYPES and url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
                continue
            if kind in FILE_PART_TYPES or url:
                if not url:
                    if text:
                        parts.append({"type": "text", "text": text})
                    else:
                        notes.append(f"skipped attachment {name}: empty payload")
                    continue
                if mime.startswith(TEXTUAL_MIME):
                    decoded = _decode_text_data_url(url)
                    if decoded:
                        parts.append({"type": "text", "text": f"--- {name} ---\n{decoded}"})
                        continue
                parts.append({"type": "image_url", "image_url": {"url": url}})
                continue
            if text:
                parts.append({"type": "text", "text": text})
        if notes:
            parts.append({"type": "text", "text": "[gateway] " + "; ".join(notes)})
        if not parts:
            parts.append({"type": "text", "text": ""})
        message["content"] = parts
    return body


async def multipart_body(request: Request):
    form = await request.form()
    fields, uploads = {}, []
    for key, value in form.multi_items():
        if hasattr(value, "read"):
            uploads.append((str(key), value))
        else:
            fields[str(key)] = value if isinstance(value, str) else str(value)
    messages = []
    raw_messages = fields.get("messages")
    if raw_messages:
        try:
            parsed = json.loads(raw_messages)
            if isinstance(parsed, dict):
                parsed = parsed.get("messages") or []
            if isinstance(parsed, list):
                messages = [m for m in parsed if isinstance(m, dict)]
        except Exception:
            messages = []
    attachments = []
    for key, upload in uploads:
        try:
            data = await upload.read()
        except Exception:
            continue
        if not data:
            continue
        name = getattr(upload, "filename", "") or key or "file"
        if MAX_INLINE_FILE_BYTES > 0 and len(data) > MAX_INLINE_FILE_BYTES:
            continue
        mime = (getattr(upload, "content_type", "") or "").strip() or "application/octet-stream"
        encoded = base64.b64encode(data).decode("ascii")
        attachments.append({
            "type": "file",
            "file": {"filename": name, "file_data": f"data:{mime};base64,{encoded}"},
        })
    if attachments:
        messages.append({"role": "user", "content": attachments})
    prompt = fields.get("prompt") or fields.get("message") or fields.get("q") or ""
    if not raw_messages and prompt:
        messages = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    if not messages:
        messages = [{"role": "user", "content": [{"type": "text", "text": ""}]}]
    body = {"model": str(fields.get("model") or ""), "messages": messages}
    if str(fields.get("stream", "")).strip().lower() in ("1", "true", "yes"):
        body["stream"] = True
    for key in ("temperature", "top_p", "max_tokens", "reasoning_effort"):
        if key in fields:
            try:
                body[key] = json.loads(fields[key])
            except Exception:
                body[key] = fields[key]
    return body


async def read_chat_body(request: Request):
    try:
        raw = await request.body()
    except Exception as exc:
        return None, error_response(f"Failed to read body: {exc.__class__.__name__}", 400)
    if MAX_BODY_BYTES > 0 and len(raw) > MAX_BODY_BYTES:
        return None, error_response("Payload too large", 413)
    ctype = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in ctype:
        try:
            body = await multipart_body(request)
        except Exception as exc:
            return None, error_response(f"Failed to parse multipart: {exc.__class__.__name__}", 400)
    else:
        try:
            body = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            return None, error_response("Invalid JSON body", 400)
    if not isinstance(body, dict):
        return None, error_response("JSON body must be an object", 400)
    body = normalize_multimodal(body)
    body = compact_context(body)
    body = process_reasoning_and_sandbox(body) or body
    return body, None


async def chat_handler(request: Request):
    blocked = guard(request)
    if blocked is not None:
        return blocked
    body, failure = await read_chat_body(request)
    if failure is not None:
        return failure
    model = str(body.get("model") or "")
    primary = gemini_model(model) if model else GEMINI_DEFAULT_MODEL
    candidates = [primary] + [m for m in GEMINI_FALLBACK_MODELS if m != primary]
    url = f"{GEMINI_BASE}/chat/completions"
    stream = body.get("stream") is True
    first_failure = None
    last_failure = None
    for candidate in candidates:
        keys = gemini_pool.order()
        if not keys:
            return error_response("No Gemini API keys configured.", 503, "api_error", "no_keys")
        body["model"] = candidate
        if stream:
            result = await stream_chat(url, body, keys)
        else:
            result = await json_chat(url, body, keys)
        if not is_upstream_failure(result) and not is_model_not_found(result):
            return result
        if first_failure is None:
            first_failure = result
        last_failure = result
    if first_failure is not None and is_model_not_found(last_failure):
        return first_failure
    return last_failure or error_response("No upstream response.", 502, "api_error", "upstream_error")


async def fetch_gemini_models(client: httpx.AsyncClient):
    models = []
    for key in gemini_pool.order():
        try:
            resp = await client.get(
                GEMINI_MODELS_URL,
                params={"pageSize": 1000},
                headers={"x-goog-api-key": key, "Accept": "application/json"},
            )
        except httpx.HTTPError:
            continue
        if is_bad_key(resp.status_code, resp.text):
            continue
        if resp.status_code != 200:
            break
        try:
            payload = resp.json()
        except Exception:
            break
        for item in payload.get("models", []) if isinstance(payload, dict) else []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            model_id = str(item.get("name") or "").strip()
            if model_id.startswith("models/"):
                model_id = model_id[7:]
            if model_id:
                models.append({"id": model_id, "created": 0, "owned_by": "google"})
        if models:
            break
    if not models:
        models = [{"id": GEMINI_DEFAULT_MODEL, "created": 0, "owned_by": "google"}]
    return models


async def models_handler(request: Request):
    blocked = guard(request)
    if blocked is not None:
        return blocked
    if gemini_pool.keys:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            gathered = await fetch_gemini_models(client)
    else:
        gathered = [{"id": GEMINI_DEFAULT_MODEL, "created": 0, "owned_by": "google"}]
    data, seen = [], set()
    for item in gathered:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        data.append({
            "id": item["id"],
            "object": "model",
            "created": item["created"],
            "owned_by": item["owned_by"],
        })
    return JSONResponse(content={"object": "list", "data": data})


app.add_api_route("/v1/chat/completions", chat_handler, methods=["POST"])
app.add_api_route("/chat/completions", chat_handler, methods=["POST"])
app.add_api_route("/v1/models", models_handler, methods=["GET"])
app.add_api_route("/models", models_handler, methods=["GET"])


try:
    import anthropic_compat
    anthropic_compat.register(app, chat_handler)
except Exception as _anthropic_exc:
    print("[anthropic_compat] disabled:", _anthropic_exc)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))

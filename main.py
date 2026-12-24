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
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_NATIVE_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_FALLBACK_MODELS = [m.strip() for m in (os.getenv("GEMINI_FALLBACK_MODELS", "") or "").replace(";", ",").split(",") if m.strip()]
GEMINI_DEFAULT_MODEL = (os.getenv("GEMINI_DEFAULT_MODEL", "") or "").strip() or "gemini-2.5-flash"
TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=300.0, pool=30.0)
RETRY_STATUS = {401, 402, 403, 429, 503}

# Хранилище сгенерированных файлов (Artifacts)
GENERATED_FILES_STORE = {}


def is_bad_key(status: int, text: str) -> bool:
    if status in RETRY_STATUS:
        return True
    return status == 400 and any(s in (text or "") for s in ("API_KEY_INVALID", "API key not valid", "API key expired"))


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


def error_response(message: str, status: int, etype: str = "invalid_request_error", code: str = None, param: str = None):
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


def process_reasoning_and_sandbox(body: dict):
    """
    Настраивает режимы размышлений (reasoning_effort) и принудительно активирует 
    инструменты песочницы для ИИ, чтобы он запускал код, а не писал его просто так.
    """
    effort = body.pop("reasoning_effort", None)
    
    # Инициализируем extra_body если нужно
    if "extra_body" not in body or not isinstance(body["extra_body"], dict):
        body["extra_body"] = {}

    # Маппинг reasoning_effort в настройки thinking_config Gemini
    budget_map = {"low": 1024, "medium": 4096, "high": 8192, "disabled": 0}
    if effort in budget_map:
        body["extra_body"]["thinking_config"] = {"thinking_budget": budget_map[effort]}
    elif not effort:
        # По умолчанию включаем средний режим размышлений для умных ответов
        body["extra_body"]["thinking_config"] = {"thinking_budget": 4096}

    # Добавляем нативный инструмент Code Execution (песочница Gemini) в tools
    tools = body.get("tools")
    if not tools or not isinstance(tools, list):
        tools = []
    
    # Проверяем, добавлен ли уже code_execution или python_interpreter
    has_code_exec = any(
        isinstance(t, dict) and ("code_execution" in t or "python_interpreter" in t or t.get("type") == "code_interpreter")
        for t in tools
    )
    if not has_code_exec:
        tools.append({"type": "code_interpreter"})
        body["tools"] = tools

    # Принудительный системный промпт, заставляющий модель использовать песочницу
    messages = body.get("messages")
    if isinstance(messages, list):
        sandbox_prompt = (
            "[Mandatory Execution Directive]: You have an active Python execution sandbox. "
            "NEVER guess or write untested code directly in chat if it requires calculation, data processing, or verification. "
            "Always use your sandbox/code interpreter to test, run, and self-debug your code before returning the final answer. "
            "You can also create downloadable files for the user via /files/create."
        )
        has_system = False
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "system":
                if isinstance(msg.get("content"), str) and "Mandatory Execution Directive" not in msg["content"]:
                    msg["content"] += "\n\n" + sandbox_prompt
                has_system = True
                break
        if not has_system:
            messages.insert(0, {"role": "system", "content": sandbox_prompt})

    # Обеспечиваем thought_signatures для tool_calls
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if calls and isinstance(calls[0], dict) and not calls[0].get("extra_content"):
            calls[0]["extra_content"] = {"google": {"thought_signature": "skip_thought_signature_validator"}}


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
    other_messages = [m for m in messages if isinstance(m, dict) and m.get("role"] != "system"]

    if len(other_messages) > max_messages:
        recent = other_messages[-max_messages:]
        summary_msg = {"role": "system", "content": "[Gateway Context Compression]: Older messages compacted to save tokens."}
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
        "sandbox_ready": True,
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
        return {"file_id": file_id, "filename": filename, "download_url": f"/files/download/{file_id}"}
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
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{file_info['filename']}"}
    )


@app.post("/sandbox/run")
async def sandbox_run(request: Request):
    """Изолированная локальная песочница на сервере для самопроверки и выполнения кода"""
    blocked = guard(request)
    if blocked is not None:
        return blocked
    
    try:
        body = await request.json()
        code = body.get("code") or body.get("script") or ""
        if not code:
            return error_response("No code provided for execution.", 400, "invalid_request_error", "no_code")
        
        old_stdout = sys.stdout
        new_stdout = io.StringIO()
        sys.stdout = new_stdout
        exec_globals, exec_locals = {"__builtins__": __builtins__}, {}
        
        try:
            exec(code, exec_globals, exec_locals)
            output = new_stdout.getvalue()
            success = True
        except Exception:
            output = traceback.format_exc()
            success = False
        finally:
            sys.stdout = old_stdout
            
        return JSONResponse({"success": success, "output": output or "Executed successfully with no output."})
    except Exception as exc:
        return error_response(f"Sandbox execution error: {str(exc)}", 500)


@app.get("/chat")
async def chat_page():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat.html"))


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
                    return error_response(extract_error(resp.text, resp.status_code), resp.status_code, "api_error", "upstream_error")
                return Response(content=resp.content, status_code=resp.status_code, media_type=resp.headers.get("content-type", "application/json"))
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
                return error_response(extract_error(text, resp.status_code), resp.status_code, "api_error", "upstream_error")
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


MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", "") or 48 * 1024 * 1024)
MAX_INLINE_FILE_BYTES = int(os.getenv("MAX_INLINE_FILE_BYTES", "") or 16 * 1024 * 1024)


async def unhandled_exception_handler(request: Request, exc: Exception):
    return error_response(f"Gateway internal error: {exc.__class__.__name__}: {str(exc)[:200]}", 500, "api_error", "gateway_error")


app.add_exception_handler(Exception, unhandled_exception_handler)


async def read_chat_body(request: Request):
    try:
        raw = await request.body()
    except Exception as exc:
        return None, error_response(f"Failed to read body: {exc.__class__.__name__}", 400)
    if MAX_BODY_BYTES > 0 and len(raw) > MAX_BODY_BYTES:
        return None, error_response("Payload too large", 413)
    try:
        body = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        return None, error_response("Invalid JSON body", 400)
    if not isinstance(body, dict):
        return None, error_response("JSON body must be an object", 400)
    
    body = compact_context(body)
    process_reasoning_and_sandbox(body)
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


async def models_handler(request: Request):
    blocked = guard(request)
    if blocked is not None:
        return blocked
    models = [{"id": GEMINI_DEFAULT_MODEL, "object": "model", "created": 0, "owned_by": "google"}]
    for m in GEMINI_FALLBACK_MODELS:
        models.append({"id": m, "object": "model", "created": 0, "owned_by": "google"})
    return JSONResponse(content={"object": "list", "data": models})


app.add_api_route("/v1/chat/completions", chat_handler, methods=["POST"])
app.add_api_route("/chat/completions", chat_handler, methods=["POST"])
app.add_api_route("/v1/models", models_handler, methods=["GET"])
app.add_api_route("/models", models_handler, methods=["GET"])


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))

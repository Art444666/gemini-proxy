"""Ссылка на чат только для чтения. Отключается удалением копии."""
import base64
import hashlib
import hmac
import html
import json
import re

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

import sync_store
from accounts import OWNER
from auth import SEAL_KEY

MEMORY = {}
MAX_BYTES = 900_000
HEADERS = {"content-security-policy": "default-src 'none'; style-src 'unsafe-inline'",
           "x-robots-tag": "noindex", "cache-control": "no-store"}


def sign(text: str) -> str:
    return hmac.new(SEAL_KEY, text.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:20]


def share_id(chat_id: str) -> str:
    core = sign("share:" + chat_id)
    return core + sign("check:" + core)


def valid(sid: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{40}", sid)) and hmac.compare_digest(sid[20:], sign("check:" + sid[:20]))


async def storage(method: str, sid: str, data: dict = None):
    """GET, PUT или DELETE копии чата."""
    if not sync_store.TOKEN:
        if method == "PUT":
            MEMORY[sid] = data
        return MEMORY.pop(sid, None) if method == "DELETE" else MEMORY.get(sid)
    url = f"{sync_store.API}/repos/{sync_store.REPO}/contents/shares/{sid}.json"
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        for attempt in range(3):
            old = await client.get(url)
            if old.status_code == 404:
                if method != "PUT":
                    return None
                info = {}
            else:
                old.raise_for_status()
                info = old.json()
            if method == "GET":
                return json.loads(base64.b64decode(info["content"]))
            body = {"message": "share", **({"sha": info["sha"]} if info else {})}
            if method == "PUT":
                body["content"] = base64.b64encode(json.dumps(data, ensure_ascii=False).encode("utf-8", "replace")).decode()
            response = await client.request(method, url, json=body)
            if response.status_code == 409 and attempt < 2:  # в базу в это время писали другое
                continue
            response.raise_for_status()
            return data


def render(chat: dict) -> str:
    esc = lambda value: html.escape(str(value))
    body = "".join(f"<h3>{'Вы' if m['role'] == 'user' else 'ИИ'}</h3><div>{esc(m['content'])}</div>"
                   for m in chat["messages"])
    return ("<!doctype html><html lang='ru'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{esc(chat['title'])}</title><style>body{{background:#262624;color:#f5f4ef;"
            "font:15px/1.6 system-ui;max-width:760px;margin:auto;padding:16px}h3{color:#d97757}"
            f"div{{white-space:pre-wrap;overflow-wrap:anywhere}}</style><h1>{esc(chat['title'])}</h1>{body}")


async def view(request: Request):
    sid = request.path_params["sid"]
    try:
        chat = await storage("GET", sid) if valid(sid) else None
    except (httpx.HTTPError, ValueError, KeyError):
        return HTMLResponse("Сервис временно недоступен", 503, HEADERS)
    if not chat:
        return HTMLResponse("Ссылка не найдена или отключена", 404, HEADERS)
    return HTMLResponse(render(chat), headers=HEADERS)


async def change(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    uid = request.scope["account"]
    if request.headers.get("x-account") != uid:
        return JSONResponse({"error": "Аккаунт сменился, обновите страницу"}, 409)
    chat_id = request.path_params["chat_id"]
    # у владельца id ссылки прежний, чтобы старые ссылки работали
    sid = share_id(chat_id if uid == OWNER else f"{uid}/{chat_id}")
    data = None
    if request.method == "PUT":
        raw = await request.body()
        if len(raw) > MAX_BYTES:
            return JSONResponse({"error": "Чат слишком большой"}, 413)
        try:
            body = json.loads(raw)
            data = {"title": str(body.get("title") or "Чат")[:200],
                    "messages": [{"role": m["role"], "content": m["content"]} for m in body["messages"]
                                 if m.get("role") in ("user", "assistant")
                                 and isinstance(m.get("content"), str) and m["content"]]}
        except (ValueError, KeyError, TypeError, AttributeError):
            return JSONResponse({"error": "Неверные данные"}, 400)
    try:
        await storage(request.method, sid, data)
    except (httpx.HTTPError, ValueError, KeyError):
        return JSONResponse({"error": "База недоступна"}, 503)
    return JSONResponse({"url": f"/s/{sid}"})

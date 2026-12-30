"""Долгосрочная память: memory.json в репозитории-базе, модель читает и пишет её инструментами."""
import asyncio
import base64
import json
import re
import time
import uuid

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

import sync_store
from accounts import OWNER

MAX_ITEMS = 500
MAX_TEXT = 1000
MAX_TOTAL = 200_000  # символов: файл меньше 1 МБ, его отдаёт обычный contents API
MAX_BODY = 16 * 1024
LOCAL = {}  # без базы: только до перезапуска
LOCK = asyncio.Lock()


def path(uid):
    return "memory.json" if uid == OWNER else f"users/{uid}/memory.json"


def _words(text: str) -> set:
    # первые 5 букв: «проект», «проекта» и «проекты» совпадают
    return {w[:5] for w in re.findall(r"\w+", text.lower().replace("ё", "е")) if len(w) > 1}


def apply(items: list, data: dict):
    """(новый список или None, если не менялся; ответ)."""
    action = data.get("action")
    if action == "list":
        return None, {"items": items}
    if action == "save":
        text = str(data.get("text") or "").strip()
        if not text:
            raise ValueError("Пустой текст")
        if len(text) > MAX_TEXT:
            raise ValueError(f"Запись длиннее {MAX_TEXT} символов: сократи")
        same = next((i for i in items if i["text"].casefold() == text.casefold()), None)
        if same:
            return None, {"saved": same}
        if len(items) >= MAX_ITEMS or sum(len(i["text"]) for i in items) + len(text) > MAX_TOTAL:
            raise ValueError("Память заполнена: удали ненужные записи")
        item = {"id": uuid.uuid4().hex[:8], "text": text, "date": time.strftime("%Y-%m-%d")}
        return items + [item], {"saved": item}
    if action == "delete":
        left = [i for i in items if i["id"] != str(data.get("id") or "")]
        if len(left) == len(items):
            raise ValueError("Записи с таким id нет")
        return left, {"deleted": data["id"]}
    if action == "search":
        query = _words(str(data.get("query") or ""))
        scored = [(len(query & _words(i["text"])), n, i) for n, i in enumerate(items)]
        found = [i for score, _, i in sorted(scored, key=lambda s: s[:2], reverse=True) if score][:20]
        # нет совпадений (другой язык, синонимы): отдаём свежие, модель выберет сама
        return None, {"items": found or items[-30:][::-1], "matched": bool(found), "total": len(items)}
    raise ValueError("Неизвестное действие")


def _parse(raw) -> list:
    return [i for i in raw if isinstance(i, dict) and isinstance(i.get("id"), str)
            and isinstance(i.get("text"), str)]


async def _github(data: dict, uid: str) -> dict:
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    url = f"{sync_store.API}/repos/{sync_store.REPO}/contents/{path(uid)}"
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        for _ in range(3):
            items, sha = [], None
            response = await client.get(url)
            if response.status_code != 404:  # 404: файла ещё нет
                response.raise_for_status()
                info = response.json()
                sha = info["sha"]
                # не разобрали файл: ошибка, а не пустой список, иначе запись сотрёт память
                items = _parse(json.loads(base64.b64decode(info["content"])))
            changed, result = apply(items, data)
            if changed is None:
                return result
            content = json.dumps(changed, ensure_ascii=False, indent=1).encode()
            body = {"message": "memory", "content": base64.b64encode(content).decode()}
            if sha:
                body["sha"] = sha
            response = await client.put(url, json=body)
            if response.status_code not in (409, 422):  # файл изменился, читаем заново
                response.raise_for_status()
                return result
        response.raise_for_status()


async def run(data: dict, uid: str) -> dict:
    async with LOCK:
        if sync_store.TOKEN:
            return {**await _github(data, uid), "durable": True}
        changed, result = apply(LOCAL.get(uid, []), data)
        if changed is not None:
            LOCAL[uid] = changed
        return {**result, "durable": False}


async def memory_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    uid = request.scope["account"]
    if request.headers.get("x-account") != uid:
        return JSONResponse({"error": "Аккаунт сменился, обновите страницу"}, 409)
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            return JSONResponse({"error": "Слишком много данных"}, 413)
    try:
        data = json.loads(bytes(raw))
        assert isinstance(data, dict)
    except (ValueError, AssertionError):
        return JSONResponse({"error": "Неверный JSON"}, 400)
    try:
        return JSONResponse(await run(data, uid))
    except (httpx.HTTPError, KeyError, TypeError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        status = getattr(getattr(exc, "response", None), "status_code", "")
        print("[memory]", exc.__class__.__name__, status)
        return JSONResponse({"error": "База недоступна"}, 503)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)

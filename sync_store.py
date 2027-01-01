import asyncio
import base64
import json
import os
import pathlib

import httpx
from cryptography.fernet import Fernet, InvalidToken
from starlette.requests import Request
from starlette.responses import JSONResponse

import usage
from accounts import OWNER
from auth import SEAL_KEY

TOKEN = os.environ.pop("GITHUB_DB_TOKEN", "").strip()
REPO = os.getenv("GITHUB_DB_REPO", "").strip() or "Art444666/database"
API = "https://api.github.com"
FILE = pathlib.Path(os.environ["SYNC_FILE"]) if os.getenv("SYNC_FILE") else None
MEMORY = {}  # id аккаунта -> данные; без базы: файл в /tmp прочитала бы песочница
MAX_BYTES = 20 * 1024 * 1024
LOCK = asyncio.Lock()
CACHE = {}  # id -> последняя копия из базы: агент не ходит в GitHub на каждый запуск
CIPHER = Fernet(base64.urlsafe_b64encode(SEAL_KEY))


def seal(data):
    """Токены в базе лежат только зашифрованными."""
    if not data.get("secrets"):
        return data
    packed = CIPHER.encrypt(json.dumps(data["secrets"]).encode()).decode()
    return {**data, "secrets": {"enc": packed}}


def unseal(data):
    box = data.get("secrets")
    if not isinstance(box, dict) or "enc" not in box:
        return data
    try:
        return {**data, "secrets": json.loads(CIPHER.decrypt(box["enc"].encode()))}
    except (InvalidToken, ValueError, AttributeError):  # пароль сменили: токены ввести заново
        print("[sync] токены плагинов не расшифрованы", flush=True)
        return {**data, "secrets": {}}


def number(value):
    return value if isinstance(value, (int, float)) else 0


def merge_plugins(old, new):
    """Плагины объединяются по одному: у каждого свой t, удалённый остаётся пометкой."""
    items = {}
    for blob in (old, new):
        try:
            for plugin in json.loads((blob or {}).get("v") or "[]"):
                known = items.get(plugin["name"])
                if known is None or number(plugin.get("t")) > number(known.get("t")):
                    items[plugin["name"]] = plugin
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    stamp = max((number(p.get("t")) for p in items.values()), default=0)
    return {"v": json.dumps(list(items.values()), ensure_ascii=False, separators=(",", ":")), "t": stamp}


def merge(old, new):
    deleted = dict(old.get("deleted", {}))
    for key, stamp in (new.get("deleted") or {}).items():
        deleted[key] = max(number(stamp), deleted.get(key, 0))
    chats = dict(old.get("chats", {}))
    for key, chat in (new.get("chats") or {}).items():
        if isinstance(chat, dict) and (key not in chats or number(chat.get("updated")) > number(chats[key].get("updated"))
                                       or (str(chat.get("e2e")).startswith("e2:") and not str(chats[key].get("e2e")).startswith("e2:")  # шифруем старое
                                           and number(chat.get("updated")) >= number(chats[key].get("updated")))):
            chats[key] = chat
    chats = {k: c for k, c in chats.items() if k not in deleted or number(c.get("updated")) > deleted[k]}
    result = {"chats": chats, "deleted": deleted}
    for name in ("memory", "prompts", "ui", "settings"):
        a, b = old.get(name) or {"v": "", "t": 0}, new.get(name)
        sealed = isinstance(b, dict) and str(b.get("v")).startswith("e2:") and not str(a.get("v")).startswith("e2:")
        newer = isinstance(b, dict) and (number(b.get("t")) > number(a.get("t")) or sealed and number(b.get("t")) >= number(a.get("t")))
        result[name] = b if newer else a
    for name in ("plugins", "secrets"):  # по одному элементу: у каждого своё время
        result[name] = merge_plugins(old.get(name), new.get(name))
    return result


def github_path(uid):
    """Данные, что были до аккаунтов, остаются в корне и принадлежат владельцу."""
    return "sync.json" if uid == OWNER else f"users/{uid}/sync.json"


async def update_github(incoming, uid):
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    url = f"{API}/repos/{REPO}/contents/{github_path(uid)}"
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        for _ in range(3):
            old, sha = {}, None
            response = await client.get(url)
            if response.status_code != 404:  # 404: файла ещё нет
                response.raise_for_status()
                info = response.json()
                sha = info["sha"]
                if info.get("encoding") != "base64":  # файлы больше 1 МБ
                    blob = await client.get(f"{API}/repos/{REPO}/git/blobs/{sha}")
                    blob.raise_for_status()
                    info = blob.json()
                old = unseal(json.loads(base64.b64decode(info["content"])))
            result = merge(old, incoming)
            if result == old:  # без изменений не коммитим
                return result
            data = json.dumps(seal(result), ensure_ascii=False).encode()
            body = {"message": "sync", "content": base64.b64encode(data).decode()}
            if sha:
                body["sha"] = sha
            response = await client.put(url, json=body)
            if response.status_code not in (409, 422):  # файл изменился, читаем заново
                response.raise_for_status()
                return result
        response.raise_for_status()


def update_file(incoming, uid):
    if FILE is None:
        MEMORY[uid] = merge(MEMORY.get(uid, {}), incoming)
        return dict(MEMORY[uid])
    path = FILE if uid == OWNER else FILE.with_name(f"{FILE.stem}-{uid}{FILE.suffix}")
    try:
        old = unseal(json.loads(path.read_text("utf-8")))
    except (OSError, ValueError):
        old = {}
    result = merge(old, incoming)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(seal(result), ensure_ascii=False), "utf-8")
    temp.replace(path)
    return result


async def sync_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    uid = request.scope["account"]
    if request.headers.get("x-account") != uid:  # вкладка другого аккаунта не должна смешать данные
        return JSONResponse({"error": "Аккаунт сменился, обновите страницу"}, 409)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BYTES:
            return JSONResponse({"error": "Слишком много данных"}, 413)
    try:
        incoming = json.loads(bytes(body))
        assert isinstance(incoming, dict)
    except (ValueError, AssertionError):
        return JSONResponse({"error": "Неверный JSON"}, 400)
    try:
        async with LOCK:
            result = await update_github(incoming, uid) if TOKEN else update_file(incoming, uid)
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", "")
        print("[sync]", exc.__class__.__name__, status)
        return JSONResponse({"error": "База недоступна"}, 503)
    CACHE[uid] = result
    if "chats" not in incoming:  # новый клиент: чаты живут отдельно, старые копии не гоняем
        result = {k: v for k, v in result.items() if k not in ("chats", "deleted")}
    else:
        usage.set_chats(uid, len(result.get("chats") or {}))
    return JSONResponse({**result, "durable": bool(TOKEN)})



async def read_sync(uid):
    """Данные аккаунта из базы только для чтения: серверному агенту нужны плагины и токены."""
    if not TOKEN:
        return unseal(MEMORY.get(uid, {}))
    if uid in CACHE:
        return CACHE[uid]
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    url = f"{API}/repos/{REPO}/contents/{github_path(uid)}"
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        response = await client.get(url)
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        info = response.json()
        if info.get("encoding") != "base64":  # файлы больше 1 МБ
            blob = await client.get(f"{API}/repos/{REPO}/git/blobs/{info['sha']}")
            blob.raise_for_status()
            info = blob.json()
        CACHE[uid] = unseal(json.loads(base64.b64decode(info["content"])))
        return CACHE[uid]

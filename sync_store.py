import asyncio
import json
import os
import pathlib
import tempfile

from starlette.requests import Request
from starlette.responses import JSONResponse

DATABASE_URL = os.environ.pop("DATABASE_URL", "").strip()
FILE = pathlib.Path(os.getenv("SYNC_FILE") or pathlib.Path(tempfile.gettempdir()) / "sync.json")
MAX_BYTES = 20 * 1024 * 1024
LOCK = asyncio.Lock()


def number(value):
    return value if isinstance(value, (int, float)) else 0


def merge(old, new):
    deleted = dict(old.get("deleted", {}))
    for key, stamp in (new.get("deleted") or {}).items():
        deleted[key] = max(number(stamp), deleted.get(key, 0))
    chats = dict(old.get("chats", {}))
    for key, chat in (new.get("chats") or {}).items():
        if isinstance(chat, dict) and (key not in chats or number(chat.get("updated")) > number(chats[key].get("updated"))):
            chats[key] = chat
    chats = {k: c for k, c in chats.items() if k not in deleted or number(c.get("updated")) > deleted[k]}
    result = {"chats": chats, "deleted": deleted}
    for name in ("memory", "prompts"):
        a, b = old.get(name) or {"v": "", "t": 0}, new.get(name)
        result[name] = b if isinstance(b, dict) and number(b.get("t")) > number(a.get("t")) else a
    return result


async def update_db(incoming):
    import asyncpg
    conn = await asyncpg.connect(DATABASE_URL.split("?")[0], timeout=20,
                                 ssl=None if "sslmode=disable" in DATABASE_URL else "require")
    try:
        await conn.execute("create table if not exists sync_store (id int primary key, data text not null)")
        async with conn.transaction():
            await conn.execute("insert into sync_store values (1, '{}') on conflict do nothing")
            old = json.loads(await conn.fetchval("select data from sync_store where id = 1 for update"))
            result = merge(old, incoming)
            await conn.execute("update sync_store set data = $1 where id = 1", json.dumps(result, ensure_ascii=False))
        return result
    finally:
        await conn.close()


def update_file(incoming):
    try:
        old = json.loads(FILE.read_text("utf-8"))
    except (OSError, ValueError):
        old = {}
    result = merge(old, incoming)
    temp = FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(result, ensure_ascii=False), "utf-8")
    temp.replace(FILE)
    return result


async def sync_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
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
            result = await update_db(incoming) if DATABASE_URL else update_file(incoming)
    except Exception as exc:
        print("[sync]", exc.__class__.__name__)
        return JSONResponse({"error": "База недоступна"}, 503)
    return JSONResponse({**result, "durable": bool(DATABASE_URL)})

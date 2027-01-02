"""Чаты на сервере: индекс и история в базе, шифрование ключом сервера.

В базе (владелец — chats/, остальные — users/<id>/chats/):
  chats/index.json — {"chats": {id: {title, pinned, folder, updated, count, tokens, snippet, unread}}}
  chats/<id>.json  — {"messages": [...]}

Файлы лежат зашифрованными (Fernet, ключ из SEAL_KEY и id аккаунта): база —
репозиторий GitHub, открытый текст туда не попадает. В памяти процесса чаты
открыты: агент работает с историей на сервере.

Без GITHUB_DB_TOKEN чаты живут только до перезапуска (durable: False).
"""
import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import uuid

import httpx
from cryptography.fernet import Fernet
from starlette.requests import Request
from starlette.responses import JSONResponse

import sync_store
import usage
from accounts import OWNER
from auth import SEAL_KEY

MAX_CHATS = 300
MAX_MESSAGES = 4000
MAX_CHAT_BYTES = 2_000_000      # открытый текст одного чата
KEEP_IF_TRIM = 200              # при переполнении остаётся свежий хвост
PAGE_DEFAULT = 40
PAGE_MAX = 200
SNIPPET_LEN = 80
SEARCH_CHATS = 20               # по содержимому ищем только в свежих чатах
FLUSH_EVERY = 3.0
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
KEEP_FIELDS = ("tool_calls", "tool_call_id", "kind", "name", "cmd", "ms", "ok",
               "sources", "files", "reasoningMs", "usage", "thought_signature", "compact", "auto", "resume")

STATE = {}     # uid -> {"index": ..., "chats": {id: {"messages": [...]}}, "loaded": set, "dirty": set, "lock": Lock}
RUNNING = set()  # "uid:chat_id" — заполняет агент
_FLUSHER = None


def valid_id(cid) -> bool:
    return bool(ID_RE.fullmatch(str(cid or "")))


def cipher(uid: str) -> Fernet:
    key = hmac.new(SEAL_KEY, b"server-chats:" + uid.encode(), hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _pack(uid, data) -> bytes:
    return cipher(uid).encrypt(json.dumps(data, ensure_ascii=False).encode())


def _unpack(uid, raw) -> dict:
    return json.loads(cipher(uid).decrypt(bytes(raw)))


def _base_dir(uid):
    return "" if uid == OWNER else f"users/{uid}/"


def index_path(uid):
    return _base_dir(uid) + "chats/index.json"


def chat_path(uid, cid):
    return _base_dir(uid) + f"chats/{cid}.json"


def _state(uid):
    return STATE.setdefault(uid, {"index": None, "chats": {}, "loaded": set(),
                                   "dirty": set(), "lock": asyncio.Lock()})


def _dirty(uid, what):
    _state(uid)["dirty"].add(what)


# ---------- GitHub ----------
async def _get(path):
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
    url = f"{sync_store.API}/repos/{sync_store.REPO}/contents/{path}"
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        response = await client.get(url)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        info = response.json()
        if info.get("encoding") != "base64":  # файлы больше 1 МБ
            blob = await client.get(f"{sync_store.API}/repos/{sync_store.REPO}/git/blobs/{info['sha']}")
            blob.raise_for_status()
            info = blob.json()
        return base64.b64decode(info["content"])


async def _put(path, data: bytes):
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
    url = f"{sync_store.API}/repos/{sync_store.REPO}/contents/{path}"
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        for _ in range(3):
            old = await client.get(url)
            body = {"message": "chats", "content": base64.b64encode(data).decode()}
            if old.status_code != 404:
                old.raise_for_status()
                body["sha"] = old.json()["sha"]
            response = await client.put(url, json=body)
            if response.status_code not in (409, 422):  # файл изменился — пробуем снова
                response.raise_for_status()
                return
        raise ValueError("база занята")


async def _delete_file(path):
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
    url = f"{sync_store.API}/repos/{sync_store.REPO}/contents/{path}"
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        old = await client.get(url)
        if old.status_code == 404:
            return
        old.raise_for_status()
        response = await client.request("DELETE", url, json={"message": "chats", "sha": old.json()["sha"]})
        response.raise_for_status()


# ---------- память ----------
async def load_index(uid):
    st = _state(uid)
    if st["index"] is not None:
        return st["index"]
    async with st["lock"]:
        if st["index"] is None:
            if sync_store.TOKEN:
                raw = await _get(index_path(uid))
                data = _unpack(uid, raw) if raw else {}
            else:
                data = {}
            data.setdefault("chats", {})
            st["index"] = data
    return st["index"]


async def load_chat(uid, cid):
    """Чат с проверкой, что он есть в индексе. KeyError — нет такого."""
    index = await load_index(uid)
    if cid not in index["chats"]:
        raise KeyError(cid)
    return await _load_chat(uid, cid)


async def _load_chat(uid, cid):
    st = _state(uid)
    if cid in st["loaded"]:
        return st["chats"][cid]
    async with st["lock"]:
        if cid in st["loaded"]:
            return st["chats"][cid]
        if sync_store.TOKEN:
            raw = await _get(chat_path(uid, cid))
            data = _unpack(uid, raw) if raw else {"messages": []}
        else:
            data = {"messages": []}
        data.setdefault("messages", [])
        st["chats"][cid] = data
        st["loaded"].add(cid)
    return data


def slim(message: dict) -> dict:
    """Что хранить: как прежняя сериализация — вложения становятся заглушками."""
    if not isinstance(message, dict):
        return {"role": "user", "content": str(message)}
    out = {"role": message.get("role", "user"), "content": message.get("content")}
    if isinstance(out["content"], list):
        parts = []
        for p in out["content"]:
            if isinstance(p, dict) and p.get("type") == "file":
                parts.append({"type": "text", "text": "Файл: " + ((p.get("file") or {}).get("filename") or "файл") + " (не сохранён)"})
            else:
                parts.append(p)
        out["content"] = parts
    for key in KEEP_FIELDS:
        if message.get(key) is not None:
            out[key] = message[key]
    reasoning = message.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        out["reasoning"] = reasoning[:4000] + ("…" if len(reasoning) > 4000 else "")
    return out


def _snippet(message) -> str:
    c = (message or {}).get("content")
    text = c if isinstance(c, str) else ""
    if isinstance(c, list):
        text = " ".join(str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    text = " ".join(text.split())
    return text[:SNIPPET_LEN]


def _rough(messages) -> int:
    """Грубая оценка размера: хватит, чтобы не раздувать файл в базе."""
    total = 0
    for m in messages[-50:]:
        c = m.get("content")
        total += len(c) if isinstance(c, str) else 400
        for call in m.get("tool_calls") or []:
            total += len((call.get("function") or {}).get("arguments") or "")
    return total * 2


async def _touch_meta(uid, cid, chat):
    index = await load_index(uid)
    meta = index["chats"].get(cid)
    if meta is None:
        raise KeyError(cid)
    meta["count"] = len(chat["messages"])
    meta["snippet"] = _snippet(chat["messages"][-1]) if chat["messages"] else ""
    meta["updated"] = int(time.time() * 1000)
    _dirty(uid, "index")
    _dirty(uid, cid)


async def append(uid, cid, message, title=None) -> int:
    """Добавить сообщение (хранится slim-версия), вернуть его seq."""
    chat = await load_chat(uid, cid)
    messages = chat["messages"]
    slimmed = slim(message)
    while len(messages) > KEEP_IF_TRIM and (
            len(messages) >= MAX_MESSAGES or _rough(messages) + len(json.dumps(slimmed, ensure_ascii=False)) > MAX_CHAT_BYTES):
        messages.pop(0)
    messages.append(slimmed)
    if title:
        index = await load_index(uid)
        if not index["chats"][cid].get("count"):
            index["chats"][cid]["title"] = str(title)[:60]
    spent = (message.get("usage") or {}).get("total_tokens")
    if spent:
        meta = (await load_index(uid))["chats"][cid]
        meta["tokens"] = int(meta.get("tokens") or 0) + int(spent)
    await _touch_meta(uid, cid, chat)
    return len(messages) - 1


async def create(uid, title="Чат") -> dict:
    index = await load_index(uid)
    if len(index["chats"]) >= MAX_CHATS:
        raise ValueError("Слишком много чатов: удали старые")
    cid = uuid.uuid4().hex[:10]
    await _load_chat(uid, cid)  # пустой файл
    meta = {"title": str(title)[:60] or "Чат", "pinned": False, "folder": "",
            "updated": int(time.time() * 1000), "count": 0, "tokens": 0, "snippet": "", "unread": False}
    index["chats"][cid] = meta
    _dirty(uid, cid)
    _dirty(uid, "index")
    try:
        usage.set_chats(uid, len(index["chats"]))
    except Exception:
        pass
    return {"id": cid, **meta, "running": False}


async def delete(uid, cid):
    index = await load_index(uid)
    if cid not in index["chats"]:
        raise KeyError(cid)
    del index["chats"][cid]
    st = _state(uid)
    st["chats"].pop(cid, None)
    st["loaded"].discard(cid)
    st["dirty"].discard(cid)
    _dirty(uid, "index")
    try:
        usage.set_chats(uid, len(index["chats"]))
    except Exception:
        pass
    if sync_store.TOKEN:
        try:
            await _delete_file(chat_path(uid, cid))
        except Exception as exc:
            print("[chats] файл не удалён:", exc.__class__.__name__, flush=True)
    try:  # ссылка «поделиться» больше не нужна
        import share
        await share.storage("DELETE", share.share_id(cid if uid == OWNER else f"{uid}/{cid}"))
    except Exception:
        pass


async def patch(uid, cid, data):
    index = await load_index(uid)
    meta = index["chats"].get(cid)
    if meta is None:
        raise KeyError(cid)
    if "title" in data and str(data["title"]).strip():
        meta["title"] = str(data["title"])[:60]
    if "pinned" in data:
        meta["pinned"] = bool(data["pinned"])
    if "folder" in data:
        meta["folder"] = str(data["folder"] or "")[:60]
    if "unread" in data:
        meta["unread"] = bool(data["unread"])
    _dirty(uid, "index")


async def mark_unread(uid, cid):
    index = await load_index(uid)
    if cid in index["chats"]:
        index["chats"][cid]["unread"] = True
        _dirty(uid, "index")


async def set_error(uid, cid, error: str):
    """Ошибка фоновой задачи: её увидят, даже если вернутся позже."""
    index = await load_index(uid)
    meta = index["chats"].get(cid)
    if meta is not None and (meta.get("error") or "") != error:
        meta["error"] = error[:500]
        _dirty(uid, "index")


async def set_model(uid, cid, model: str):
    """Модель, выбранная в чате: на ней продолжаем после перезапуска сервера."""
    index = await load_index(uid)
    meta = index["chats"].get(cid)
    if meta is not None and meta.get("model") != model:
        meta["model"] = model
        _dirty(uid, "index")


async def meta_of(uid, cid) -> dict:
    index = await load_index(uid)
    meta = index["chats"].get(cid)
    if meta is None:
        raise KeyError(cid)
    return {"id": cid, **meta, "running": f"{uid}:{cid}" in RUNNING}


async def page(uid, cid, end=None, limit=PAGE_DEFAULT) -> dict:
    chat = await load_chat(uid, cid)
    messages = chat["messages"]
    total = len(messages)
    limit = max(1, min(int(limit or PAGE_DEFAULT), PAGE_MAX))
    end = total if end is None else end
    end = max(0, min(int(end), total))
    start = max(0, end - limit)
    return {"total": total,
            "messages": [{"seq": start + i, "m": messages[start + i]} for i in range(end - start)]}


BOOT_LIMIT = 400_000  # байт сообщений, которые не жалко положить прямо в страницу
_BOOTING = set()      # ссылки на задачи, не уложившиеся в срок: они дочитывают чат в память


async def boot(uid, limit=PAGE_DEFAULT, wait=1.2):
    """Список чатов и хвост открываемого: интерфейс рисуется сразу, без двух запросов после загрузки.

    None — не успели или база недоступна: тогда страница запросит всё сама, как раньше."""
    async def collect():
        index = await load_index(uid)
        items = [{"id": cid, **meta, "running": f"{uid}:{cid}" in RUNNING}
                 for cid, meta in index["chats"].items()]
        if not items:
            return None
        items.sort(key=lambda m: (not m.get("pinned"), -m.get("updated", 0)))
        current = next((m for m in items if m["running"]), items[0])
        data = {"chats": items, "durable": bool(sync_store.TOKEN), "id": current["id"]}
        window = await page(uid, current["id"], None, limit)
        if len(json.dumps(window, ensure_ascii=False).encode()) <= BOOT_LIMIT:
            data.update(window)
        return data

    def finish(task):
        _BOOTING.discard(task)
        if not task.cancelled() and task.exception():
            print("[chats] чаты для страницы:", task.exception().__class__.__name__, flush=True)

    task = asyncio.create_task(collect())
    _BOOTING.add(task)
    task.add_done_callback(finish)
    done, _ = await asyncio.wait({task}, timeout=wait)
    if not done or task.exception():
        return None
    return task.result()


async def _fork(uid, cid, chat) -> dict:
    index = await load_index(uid)
    if len(index["chats"]) >= MAX_CHATS:
        raise ValueError("Слишком много чатов: удали старые")
    nid = uuid.uuid4().hex[:10]
    new_chat = await _load_chat(uid, nid)
    new_chat["messages"] = [json.loads(json.dumps(m, ensure_ascii=False)) for m in chat["messages"]]
    meta = dict(index["chats"][cid])
    meta.update(title=(meta.get("title") or "Чат") + " (форк)", updated=int(time.time() * 1000),
                count=len(new_chat["messages"]), tokens=0, unread=False)
    index["chats"][nid] = meta
    _dirty(uid, nid)
    _dirty(uid, "index")
    try:
        usage.set_chats(uid, len(index["chats"]))
    except Exception:
        pass
    return {"ok": True, "meta": {"id": nid, **meta, "running": False}}


async def mutate(uid, cid, body) -> dict:
    chat = await load_chat(uid, cid)
    messages = chat["messages"]
    op = str(body.get("op") or "")
    if op == "clear":
        messages.clear()
    elif op == "truncate_from":
        seq = int(body.get("seq") or 0)
        if not 0 <= seq <= len(messages):
            raise ValueError("Нет такого сообщения")
        del messages[seq:]
    elif op == "delete_message":
        seq = int(body.get("seq") or 0)
        if not 0 <= seq < len(messages):
            raise ValueError("Нет такого сообщения")
        ids = {c.get("id") for c in messages[seq].get("tool_calls") or []}
        chat["messages"] = messages = [m for i, m in enumerate(messages)
                                       if i != seq and not (m.get("role") == "tool" and m.get("tool_call_id") in ids)]
    elif op == "retry":
        while messages and messages[-1].get("role") != "user":
            messages.pop()
    elif op == "fork":
        return await _fork(uid, cid, chat)
    else:
        raise ValueError("Неизвестное действие")
    await _touch_meta(uid, cid, chat)
    return {"ok": True, "total": len(messages)}


# ---------- запись ----------
async def flush_uid(uid):
    st = _state(uid)
    if not st["dirty"]:
        return
    if not sync_store.TOKEN:
        st["dirty"].clear()
        return
    pending = set(st["dirty"])
    st["dirty"].clear()
    try:
        for what in pending:
            if what == "index":
                await _put(index_path(uid), _pack(uid, st["index"]))
            elif what in st["loaded"]:
                await _put(chat_path(uid, what), _pack(uid, {"messages": st["chats"][what]["messages"]}))
    except Exception:
        st["dirty"] |= pending  # попробуем в следующий раз
        raise


async def flush_all():
    for uid in list(STATE):
        if not _state(uid)["dirty"]:
            continue
        try:
            await flush_uid(uid)
        except Exception as exc:
            print(f"[chats] не сохранены ({uid}):", exc.__class__.__name__, flush=True)


async def _flusher():
    while True:
        await asyncio.sleep(FLUSH_EVERY)
        try:
            await flush_all()
        except Exception as exc:
            print("[chats] сохранение:", exc.__class__.__name__, flush=True)


def start_flusher():
    global _FLUSHER
    if _FLUSHER is None or _FLUSHER.done():
        _FLUSHER = asyncio.create_task(_flusher())


# ---------- HTTP ----------
def guard(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    if request.headers.get("x-account") != request.scope["account"]:
        return JSONResponse({"error": "Аккаунт сменился, обновите страницу"}, 409)
    return None


async def read_body(request: Request, limit=32 * 1024 * 1024) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise ValueError("Слишком много данных")
    try:
        data = json.loads(bytes(body) or b"{}")
    except ValueError:
        raise ValueError("Неверный JSON")
    if not isinstance(data, dict):
        raise ValueError("JSON должен быть объектом")
    return data


async def list_handler(request: Request):
    denied = guard(request)
    if denied:
        return denied
    uid = request.scope["account"]
    q = (request.query_params.get("q") or "").strip().lower()
    index = await load_index(uid)
    items = [{"id": cid, **meta, "running": f"{uid}:{cid}" in RUNNING}
             for cid, meta in index["chats"].items()]
    if q:
        matched = [m for m in items if q in (m.get("title") or "").lower()]
        rest = sorted((m for m in items if m not in matched), key=lambda x: -x.get("updated", 0))[:SEARCH_CHATS]
        for m in rest:
            try:
                chat = await _load_chat(uid, m["id"])
            except Exception:
                continue
            for msg in chat["messages"]:
                text = msg.get("content")
                if not isinstance(text, str):
                    continue
                pos = text.lower().find(q)
                if pos >= 0:
                    m["snippet"] = " ".join(text[max(0, pos - 40):pos + SNIPPET_LEN].split())
                    matched.append(m)
                    break
        items = matched
    items.sort(key=lambda m: (not m.get("pinned"), -m.get("updated", 0)))
    return JSONResponse({"chats": items, "durable": bool(sync_store.TOKEN)})


async def create_handler(request: Request):
    denied = guard(request)
    if denied:
        return denied
    try:
        body = await read_body(request, 4096)
        return JSONResponse(await create(request.scope["account"], str(body.get("title") or "Чат")))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)


async def import_handler(request: Request):
    denied = guard(request)
    if denied:
        return denied
    uid = request.scope["account"]
    try:
        body = await read_body(request, 40 * 1024 * 1024)
        items = body.get("chats")
        if not isinstance(items, list):
            raise ValueError("Нужен список chats")
        index = await load_index(uid)
        imported = 0
        for item in items[:MAX_CHATS]:
            if not isinstance(item, dict) or len(index["chats"]) >= MAX_CHATS:
                continue
            messages = [slim(m) for m in (item.get("messages") or []) if isinstance(m, dict)][:MAX_MESSAGES]
            cid = str(item.get("id") or "")
            if not valid_id(cid):
                cid = uuid.uuid4().hex[:10]
            while cid in index["chats"]:
                cid = uuid.uuid4().hex[:10]
            chat = await _load_chat(uid, cid)
            chat["messages"] = messages
            index["chats"][cid] = {"title": str(item.get("title") or "Чат")[:60], "pinned": bool(item.get("pinned")),
                                   "folder": str(item.get("folder") or "")[:60],
                                   "updated": int(time.time() * 1000) - imported, "count": len(messages),
                                   "tokens": 0, "snippet": _snippet(messages[-1] if messages else None), "unread": False}
            _dirty(uid, cid)
            imported += 1
        _dirty(uid, "index")
        try:
            usage.set_chats(uid, len(index["chats"]))
        except Exception:
            pass
        return JSONResponse({"imported": imported})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)


async def chat_handler(request: Request):
    denied = guard(request)
    if denied:
        return denied
    uid, cid = request.scope["account"], request.path_params["chat_id"]
    if not valid_id(cid):
        return JSONResponse({"error": "Неверный id чата"}, 400)
    if request.method == "GET":
        try:
            return JSONResponse(await meta_of(uid, cid))
        except KeyError:
            return JSONResponse({"error": "Чат не найден"}, 404)
    if request.method == "DELETE":
        if f"{uid}:{cid}" in RUNNING:
            return JSONResponse({"error": "Чат отвечает: подожди"}, 409)
        try:
            await delete(uid, cid)
        except KeyError:
            return JSONResponse({"error": "Чат не найден"}, 404)
        return JSONResponse({"ok": True})
    try:
        body = await read_body(request, 4096)
        await patch(uid, cid, body)
        return JSONResponse(await meta_of(uid, cid))
    except KeyError:
        return JSONResponse({"error": "Чат не найден"}, 404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)


async def messages_handler(request: Request):
    denied = guard(request)
    if denied:
        return denied
    uid, cid = request.scope["account"], request.path_params["chat_id"]
    if not valid_id(cid):
        return JSONResponse({"error": "Неверный id чата"}, 400)
    try:
        end = request.query_params.get("end")
        result = await page(uid, cid, int(end) if end and end.isdigit() else None,
                            request.query_params.get("limit"))
        return JSONResponse(result)
    except KeyError:
        return JSONResponse({"error": "Чат не найден"}, 404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)


async def mutate_handler(request: Request):
    denied = guard(request)
    if denied:
        return denied
    uid, cid = request.scope["account"], request.path_params["chat_id"]
    if not valid_id(cid):
        return JSONResponse({"error": "Неверный id чата"}, 400)
    if f"{uid}:{cid}" in RUNNING:
        return JSONResponse({"error": "Чат отвечает: подожди"}, 409)
    try:
        body = await read_body(request, 64 * 1024)
        return JSONResponse(await mutate(uid, cid, body))
    except KeyError:
        return JSONResponse({"error": "Чат не найден"}, 404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)


async def export_handler(request: Request):
    """Все чаты с сообщениями: резервная копия из настроек."""
    denied = guard(request)
    if denied:
        return denied
    uid = request.scope["account"]
    index = await load_index(uid)
    out = []
    for cid, meta in index["chats"].items():
        try:
            chat = await _load_chat(uid, cid)
        except Exception:
            continue
        if chat["messages"]:
            out.append({"id": cid, "title": meta.get("title"), "pinned": bool(meta.get("pinned")),
                        "folder": meta.get("folder") or "", "messages": chat["messages"]})
    return JSONResponse({"chats": out})

"""Тарифы, дневные лимиты и статистика. Тариф и лимит хранятся в users.json, счётчики в usage.json базы."""
import asyncio
import base64
import json
import os
import secrets
import time

import accounts

PLANS = {"free": ("", 30), "pro": ("pro", 150), "max": ("max", 500), "ultra": ("ultra+", 2000)}
WINDOW = 5 * 3600  # окно открывается первым сообщением
CALLS = 20  # запросов к ИИ на одно сообщение (инструменты), защита от обхода счётчика
DATA, LOCK = {}, asyncio.Lock()
LOADED = False
TASK = None


def _record(uid):
    r = DATA.setdefault(uid, {"total": 0, "tin": 0, "tout": 0, "models": {}, "chats": 0})
    if time.time() >= r.get("start", 0) + WINDOW:
        r.update(start=0, today=0, calls=0)
    return r


def limit_of(uid):
    """None: без ограничений."""
    if uid == accounts.OWNER:
        return None
    user = accounts.USERS.get(uid, {})
    own = user.get("limit")
    return PLANS.get(user.get("plan"), PLANS["free"])[1] if own is None else own


def badge(uid):
    return PLANS.get(accounts.USERS.get(uid, {}).get("plan"), PLANS["free"])[0]


async def _github(method, **kw):
    import sync_store
    client, url = accounts._client()
    async with client:
        return await client.request(method, url.replace("users.json", "usage.json"), **kw)


async def load():
    global LOADED
    import sync_store
    async with LOCK:
        if LOADED or not sync_store.TOKEN:
            return
        try:
            response = await _github("GET")
            if response.status_code != 404:
                response.raise_for_status()
                DATA.update(json.loads(base64.b64decode(response.json()["content"])))
            LOADED = True
        except Exception as exc:  # статистика не должна ронять чат
            print(f"[usage] не прочитана: {exc.__class__.__name__}", flush=True)


async def flush():
    import sync_store
    if not (sync_store.TOKEN and LOADED):
        return
    try:
        old = await _github("GET")
        body = {"message": "usage", "content": base64.b64encode(json.dumps(DATA, ensure_ascii=False).encode()).decode()}
        if old.status_code != 404:
            old.raise_for_status()
            body["sha"] = old.json()["sha"]
        (await _github("PUT", json=body)).raise_for_status()
    except Exception as exc:
        print(f"[usage] не сохранена: {exc.__class__.__name__}", flush=True)


async def _later():
    await asyncio.sleep(60)  # не коммитим на каждое сообщение
    await flush()


def save_soon():
    global TASK
    if TASK is None or TASK.done():
        TASK = asyncio.create_task(_later())


async def admit(uid, body):
    """(текст отказа или None, засчитано ли сообщение)."""
    await load()
    user, r, limit = accounts.USERS.get(uid, {}), _record(uid), limit_of(uid)
    if user.get("blocked"):
        return "Аккаунт заблокирован администратором", False
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") != "system"]
    turn = not messages or messages[-1].get("role") != "tool"
    if limit is not None and ((turn and r["today"] >= limit) or r["calls"] >= limit * CALLS):
        left = int((r["start"] or time.time()) + WINDOW - time.time())
        return f"Лимит сообщений на 5 часов исчерпан ({limit}). Сброс через {left // 3600} ч {left % 3600 // 60} мин", False
    r["start"] = r["start"] or time.time()
    r["calls"] += 1
    r["today"] += turn
    save_soon()
    return None, turn


def finish(uid, model, body, turn, chunks, failed=False):
    """Учитывает ответ. chunks: куски SSE или целый JSON (bytes)."""
    r = _record(uid)
    if failed:
        r["today"] = max(0, r["today"] - turn)
        return save_soon()
    spent, chars = None, 0
    for line in b"".join(chunks).split(b"\n"):
        try:
            data = json.loads(line.removeprefix(b"data:"))
            spent = data.get("usage") or spent
            for choice in data.get("choices") or []:
                chars += len(json.dumps(choice.get("delta") or choice.get("message") or {}, ensure_ascii=False)) - 2
        except (ValueError, AttributeError, TypeError):
            pass
    spent = spent or {}
    # провайдер не прислал расход: грубая оценка, 4 символа на токен
    tin = spent.get("prompt_tokens") or len(json.dumps(body.get("messages"), ensure_ascii=False)) // 4
    tout = spent.get("completion_tokens") or chars // 4
    m = r["models"].setdefault(model or "по умолчанию", {"n": 0, "tokens": 0})
    m["n"] += turn
    m["tokens"] += tin + tout
    r["total"] += turn
    r["tin"] += tin
    r["tout"] += tout
    save_soon()


def stats(uid):
    r = _record(uid)
    return {**{k: r[k] for k in ("total", "today", "tin", "tout", "models", "chats")},
            "limit": limit_of(uid), "badge": badge(uid),
            "reset": int(r["start"] + WINDOW - time.time()) if r["start"] else 0}


def admin_list():
    return [{"id": uid, "name": u["name"], "owner": uid == accounts.OWNER, "plan": u.get("plan", "free"),
             "custom": u.get("limit"), "blocked": bool(u.get("blocked")),
             "sandbox": bool(u.get("sandbox_enabled", True)),
             "email": u.get("email", "") if u.get("email_verified") else "", **stats(uid)}
            for uid, u in accounts.USERS.items()]


async def send_message(target: str, text: str):
    """Окно с сообщением одному пользователю или всем ("all", кроме владельца)."""
    text = text.strip()
    if not 0 < len(text) <= 2000:
        raise accounts.AccountError("Сообщение: от 1 до 2000 символов")
    message = {"id": secrets.token_hex(6), "text": text}

    def apply(users):
        if target != "all" and target not in users:
            raise accounts.AccountError("Нет такого аккаунта")
        for uid in ([u for u in users if u != accounts.OWNER] if target == "all" else [target]):
            users[uid]["messages"] = [*users[uid].get("messages", []), message][-10:]

    await accounts.change(apply)


async def admin_change(data):
    if "message" in data:
        return await send_message(str(data.get("id", "")), str(data["message"]))
    uid = str(data.get("id", ""))
    plan, limit = data.get("plan"), data.get("limit")
    if plan is not None and plan not in PLANS:
        raise accounts.AccountError("Нет такого тарифа")
    if limit not in (None, "") and not (str(limit).isdigit() and int(limit) <= 100_000):
        raise accounts.AccountError("Лимит: число от 0 до 100000")

    def apply(users):
        if uid not in users or uid == accounts.OWNER:
            raise accounts.AccountError("Этот аккаунт нельзя изменить")
        if plan is not None:
            if plan != users[uid].get("plan", "free"):
                users[uid]["notice"] = plan != "free"  # поздравление один раз
            users[uid]["plan"] = plan
        if "limit" in data:
            users[uid]["limit"] = None if limit in (None, "") else int(limit)
        if "blocked" in data:
            users[uid]["blocked"] = bool(data["blocked"])
        if "sandbox_enabled" in data:
            users[uid]["sandbox_enabled"] = bool(data["sandbox_enabled"])

    await accounts.change(apply)
    if data.get("reset"):
        _record(uid).update(start=0, today=0, calls=0)
        save_soon()


def set_chats(uid, count):
    r = _record(uid)
    if r["chats"] != count:
        r["chats"] = count
        save_soon()

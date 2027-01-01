"""Тарифы, лимиты и статистика. Тариф и лимит хранятся в users.json, счётчики в usage.json базы.

Лимит на 5 часов считается в токенах всей работы модели: контекст чата, результаты инструментов,
размышления и ответ. Чтение из кеша дешевле, ответ дороже.
"""
import asyncio
import base64
import json
import os
import re
import secrets
import time

import accounts

PLANS = {"free": ("", 200_000), "pro": ("pro", 1_000_000), "max": ("max", 3_000_000),
         "ultra": ("ultra+", 10_000_000)}
WINDOW = 5 * 3600  # окно открывается первым сообщением
MIN_TURNS = 5  # столько сообщений доступно даже сверх лимита...
HARD = 2  # ...но не дороже двух лимитов
OUTPUT_WEIGHT = 3
MAX_CUSTOM = 100_000_000
DATA_URL = re.compile(r"data:[^;\\\"]+;base64,[A-Za-z0-9+/=]+")
DATA, LOCK = {}, asyncio.Lock()
LOADED = False
DIRTY = False
TASK = None


def _record(uid):
    r = DATA.setdefault(uid, {"total": 0, "tin": 0, "tout": 0, "models": {}, "chats": 0})
    r.setdefault("used", 0)
    r.setdefault("today", 0)
    if time.time() >= r.get("start", 0) + WINDOW:
        r.update(start=0, today=0, used=0)
    return r


def limit_of(uid):
    """Токены на окно. None: без ограничений."""
    if uid == accounts.OWNER:
        return None
    user = accounts.USERS.get(uid, {})
    own = user.get("tokens")
    return PLANS.get(user.get("plan"), PLANS["free"])[1] if own is None else own


def badge(uid):
    return PLANS.get(accounts.USERS.get(uid, {}).get("plan"), PLANS["free"])[0]


def estimate(body) -> int:
    """Грубая оценка входа: 4 символа на токен, вложение примерно 1100 токенов."""
    raw = json.dumps([body.get("messages"), body.get("tools")], ensure_ascii=False, default=str)
    raw, media = DATA_URL.subn("", raw)
    return len(raw) // 4 + media * 1100


async def _github(method, **kw):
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
    global DIRTY
    while DIRTY:  # изменения во время записи не теряются
        await asyncio.sleep(60)  # не коммитим на каждое сообщение
        DIRTY = False
        await flush()


def save_soon():
    global TASK, DIRTY
    DIRTY = True
    if TASK is None or TASK.done():
        TASK = asyncio.create_task(_later())


def _left(r) -> str:
    left = int((r["start"] or time.time()) + WINDOW - time.time())
    return f"{left // 3600} ч {left % 3600 // 60} мин"


async def admit(uid, body):
    """(текст отказа или None, квиток для finish)."""
    await load()
    user, r, limit = accounts.USERS.get(uid, {}), _record(uid), limit_of(uid)
    if user.get("blocked"):
        return "Аккаунт заблокирован администратором", None
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") != "system"]
    turn = not messages or messages[-1].get("role") != "tool"
    need = estimate(body)
    if limit is not None:
        cap = limit * HARD if r["today"] + turn <= MIN_TURNS else limit
        if r["used"] >= cap:
            return f"Лимит на 5 часов исчерпан. Сброс через {_left(r)}", None
        if r["used"] + need > limit * HARD:
            return "Лимит на 5 часов: запрос слишком большой для остатка. Начните новый чат или сократите запрос", None
    r["start"] = r["start"] or time.time()
    r["used"] += need  # резерв сразу: параллельные запросы не обойдут лимит
    r["today"] += turn
    save_soon()
    return None, {"turn": turn, "reserved": need, "start": r["start"]}


def finish(uid, model, body, ticket, chunks, failed=False):
    """Заменяет резерв настоящим расходом. chunks: куски SSE или целый JSON (bytes)."""
    r = _record(uid)
    turn = ticket["turn"]
    if r["start"] == ticket["start"]:
        r["used"] = max(0, r["used"] - ticket["reserved"])
        if failed:
            r["today"] = max(0, r["today"] - turn)
    if failed:
        return save_soon()
    raw = b"".join(chunks)
    try:
        events = [json.loads(raw)]  # ответ без потока может быть многострочным JSON
    except ValueError:
        events = []
        for line in raw.split(b"\n"):
            try:
                events.append(json.loads(line.removeprefix(b"data:")))
            except ValueError:
                pass
    spent, chars = None, 0
    for data in events:
        try:
            spent = data.get("usage") or spent
            for choice in data.get("choices") or []:
                part = choice.get("delta") or choice.get("message") or {}
                for key in ("content", "reasoning_content", "reasoning"):
                    if isinstance(part.get(key), str):
                        chars += len(part[key])
                for call in part.get("tool_calls") or []:
                    fn = call.get("function") or {}
                    chars += len(fn.get("name") or "") + len(fn.get("arguments") or "")
        except (AttributeError, TypeError):
            pass
    spent = spent or {}
    # провайдер не прислал расход: оценка
    tin = spent.get("prompt_tokens") or estimate(body)
    tout = spent.get("completion_tokens") or chars // 4
    cached = min(tin, (spent.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    r["start"] = r["start"] or time.time()
    r["used"] += tin - cached + cached // 10 + tout * OUTPUT_WEIGHT
    m = r["models"].setdefault(model or "по умолчанию", {"n": 0, "tokens": 0})
    m["n"] += turn
    m["tokens"] += tin + tout
    r["total"] += turn
    r["tin"] += tin
    r["tout"] += tout
    save_soon()


def stats(uid):
    r = _record(uid)
    limit = limit_of(uid)
    exhausted = limit is not None and r["used"] >= (limit * HARD if r["today"] < MIN_TURNS else limit)
    return {**{k: r[k] for k in ("total", "today", "used", "tin", "tout", "models", "chats")},
            "limit": limit, "exhausted": exhausted, "badge": badge(uid),
            "reset": int(r["start"] + WINDOW - time.time()) if r["start"] else 0}


def admin_list():
    return [{"id": uid, "name": u["name"], "owner": uid == accounts.OWNER, "plan": u.get("plan", "free"),
             "custom": u.get("tokens"), "blocked": bool(u.get("blocked")),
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
    if limit not in (None, "") and not (str(limit).isdecimal() and int(limit) <= MAX_CUSTOM):
        raise accounts.AccountError(f"Лимит: число токенов от 0 до {MAX_CUSTOM}")

    def apply(users):
        if uid not in users or uid == accounts.OWNER:
            raise accounts.AccountError("Этот аккаунт нельзя изменить")
        if plan is not None:
            if plan != users[uid].get("plan", "free"):
                users[uid]["notice"] = plan != "free"  # поздравление один раз
            users[uid]["plan"] = plan
        if "limit" in data:
            users[uid]["tokens"] = None if limit in (None, "") else int(limit)
        if "blocked" in data:
            users[uid]["blocked"] = bool(data["blocked"])
        if "sandbox_enabled" in data:
            users[uid]["sandbox_enabled"] = bool(data["sandbox_enabled"])

    await accounts.change(apply)
    if data.get("reset"):
        _record(uid).update(start=0, today=0, used=0)
        save_soon()


def set_chats(uid, count):
    r = _record(uid)
    if r["chats"] != count:
        r["chats"] = count
        save_soon()


async def charge(uid, tokens: int):
    """Служебная работа модели: пересказ истории и выжимка поиска."""
    if not uid:
        return
    await load()
    r = _record(uid)
    r["start"] = r["start"] or time.time()
    r["used"] += tokens
    save_soon()
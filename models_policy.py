"""Какие модели кому доступны.

Обычный аккаунт (тариф free) получает только бесплатные (:free) и дешёвые модели.
FREE_PLAN_MODELS  (необязательно) ещё разрешённые модели через запятую, полными именами.
Платные копии моделей агрегаторов, у которых есть бесплатная, не показываются никому.
"""
import os
import re

import accounts
import providers

FREE_DEFAULT = "gemini-3.5-flash-lite"
EXTRA = {m.lower() for m in re.split(r"[,;\\s]+", os.getenv("FREE_PLAN_MODELS", "")) if m}
FREE = re.compile(r"[:\\-]free$")
# только полное имя из букв, цифр, точки и дефиса: без картинок, голоса и символов, меняющих адрес запроса
CHEAP = re.compile(r"gemini-[\\d.]+-flash-lite(-preview)?(-[\\d\\-]+)?|gemma-[\\w.\\-]+|(llama-[\\d.]+-)?nemotron[\\w.\\-]*-nano[\\w.\\-]*")

def is_free(model: str) -> bool:
    return bool(FREE.search(model.lower()))


def allowed(model: str) -> bool:
    low = model.lower()
    if low in EXTRA:
        return True
    # Google напрямую: имя идёт в адрес запроса, поэтому годится только точное совпадение, без :free
    if not providers.resolve(model):
        return bool(CHEAP.fullmatch(low))
    return is_free(low) or bool(CHEAP.fullmatch(low.rsplit("/", 1)[-1]))


def limited(uid) -> bool:
    """Владелец, запросы по API-токену и платные тарифы не ограничены."""
    if uid in (None, accounts.OWNER):
        return False
    return accounts.USERS.get(uid, {}).get("plan") not in ("pro", "max", "ultra")


def _base(model: str) -> str:
    name = model.lower().rsplit("/", 1)[-1]
    name = re.sub(r"([:\\-]free|:batch)$", "", name)
    return re.sub(r"-\\d+b-a\\d+b", "", name)


def drop_paid_twins(data: list) -> list:
    """Убирает платную модель агрегатора, если та же есть бесплатно. Прямой Google (без /) не трогает."""
    free = {_base(m["id"]) for m in data if is_free(m["id"])}
    return [m for m in data if is_free(m["id"]) or "/" not in m["id"] or _base(m["id"]) not in free]
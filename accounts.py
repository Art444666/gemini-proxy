"""Аккаунты: users.json в репозитории-базе. Пароли хранятся только хэшами scrypt.

Владелец (id "owner") забирает все данные, что были в базе до аккаунтов: файлы остаются на месте.
Остальные аккаунты лежат в users/<id>/."""
import asyncio
import base64
import copy
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets

import httpx

OWNER = "owner"
OWNER_NAME = os.getenv("OWNER_NAME", "").strip() or "1f"
# pop: песочница не должна их видеть
OWNER_PASSWORD = os.environ.pop("OWNER_PASSWORD", "").strip()
INVITE_ENV = os.environ.pop("INVITE_CODE", "").strip()
FILE = pathlib.Path(os.environ["ACCOUNTS_FILE"]) if os.getenv("ACCOUNTS_FILE") else None
NAME = re.compile(r"[\w.\-]{2,24}")
MIN_PASSWORD, MAX_PASSWORD, MAX_USERS = 8, 128, 20

USERS = {}  # id -> {"name", "hash", "ver"}
LOADED = False
LOCK = asyncio.Lock()


class AccountError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def hash_password(password: str, salt: bytes = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8", "replace"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + ":" + digest.hex()


def matches(uid: str, user: dict, password: str, fallback: str) -> bool:
    if user and user.get("hash"):
        salt = bytes.fromhex(user["hash"].partition(":")[0])
        return hmac.compare_digest(hash_password(password, salt), user["hash"])
    # владелец, пока не сменил пароль на сайте: OWNER_PASSWORD, без него APP_PASSWORD
    expected = OWNER_PASSWORD or fallback
    if uid == OWNER and expected:
        return hmac.compare_digest(password.encode("utf-8", "replace"), expected.encode())
    hash_password(password)  # столько же времени для несуществующего имени
    return False


def find(name: str, users: dict = None):
    wanted = name.strip().casefold()
    return next((uid for uid, u in (USERS if users is None else users).items()
                 if u["name"].casefold() == wanted), None)


def check_name(name: str, users: dict, uid: str = None) -> str:
    name = name.strip()
    if not NAME.fullmatch(name):
        raise AccountError("Имя: 2–24 символа, буквы, цифры, точка, дефис, _")
    if find(name, users) not in (None, uid):
        raise AccountError("Это имя уже занято", 409)
    return name


def check_password(password: str) -> str:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise AccountError(f"Пароль: от {MIN_PASSWORD} до {MAX_PASSWORD} символов")
    return password


def with_owner(users: dict) -> dict:
    users.setdefault(OWNER, {"name": OWNER_NAME, "hash": "", "ver": 0})
    return users


def _client():
    import sync_store  # здесь, а не сверху: sync_store сам импортирует auth
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
    return httpx.AsyncClient(headers=headers, timeout=30), f"{sync_store.API}/repos/{sync_store.REPO}/contents/users.json"


async def _read():
    """(пользователи, sha). Ошибка чтения — исключение: пустой список затёр бы аккаунты."""
    import sync_store
    if not sync_store.TOKEN:
        if FILE is None:
            return copy.deepcopy(USERS), None
        try:
            return json.loads(FILE.read_text("utf-8")), None
        except FileNotFoundError:
            return {}, None
    client, url = _client()
    async with client:
        response = await client.get(url)
        if response.status_code == 404:
            return {}, None
        response.raise_for_status()
        info = response.json()
        return json.loads(base64.b64decode(info["content"])), info["sha"]


async def _write(users: dict, sha) -> bool:
    """False, если файл успели изменить."""
    import sync_store
    if not sync_store.TOKEN:
        if FILE is not None:
            temp = FILE.with_suffix(".tmp")
            temp.write_text(json.dumps(users, ensure_ascii=False), "utf-8")
            temp.replace(FILE)
        return True
    client, url = _client()
    body = {"message": "accounts", "content": base64.b64encode(json.dumps(users, ensure_ascii=False).encode()).decode()}
    if sha:
        body["sha"] = sha
    async with client:
        response = await client.put(url, json=body)
        if response.status_code in (409, 422):
            return False
        response.raise_for_status()
        return True


def _remember(users: dict):
    global LOADED
    USERS.clear()
    USERS.update(users)
    LOADED = True


async def load(force: bool = False):
    if LOADED and not force:
        return
    async with LOCK:
        if LOADED and not force:
            return
        try:
            users, _ = await _read()
            _remember(with_owner(users))
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            print(f"[accounts] не прочитаны: {exc.__class__.__name__}", flush=True)
            raise AccountError("База недоступна, попробуйте позже", 503)


async def change(mutate):
    """mutate(users) меняет копию из базы; может бросить AccountError."""
    async with LOCK:
        try:
            for _ in range(3):
                users, sha = await _read()
                users = with_owner(users)
                result = mutate(users)
                if await _write(users, sha):
                    _remember(users)
                    return result
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            print(f"[accounts] не сохранены: {exc.__class__.__name__}", flush=True)
            raise AccountError("База недоступна, попробуйте позже", 503)
    raise AccountError("База занята, повторите", 503)


async def register(name: str, password: str) -> str:
    check_password(password)
    hashed = await asyncio.to_thread(hash_password, password)

    def add(users):
        clean = check_name(name, users)
        if len(users) >= MAX_USERS:
            raise AccountError("Достигнут лимит аккаунтов", 403)
        uid = secrets.token_hex(8)
        users[uid] = {"name": clean, "hash": hashed, "ver": 0}
        return uid

    return await change(add)


async def rename(uid: str, name: str) -> str:
    def apply(users):
        users[uid]["name"] = check_name(name, users, uid)
        return users[uid]["name"]

    return await change(apply)


async def set_password(uid: str, password: str):
    check_password(password)
    hashed = await asyncio.to_thread(hash_password, password)

    def apply(users):
        users[uid].update(hash=hashed, ver=users[uid]["ver"] + 1)  # старые сессии и отпечатки гаснут

    await change(apply)

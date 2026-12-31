"""Аккаунты: users.json в репозитории-базе. Пароли хранятся только хэшами scrypt.

Владелец (id "owner") забирает все данные, что были в базе до аккаунтов: файлы остаются на месте.
Остальные аккаунты лежат в users/<id>/.

Новые поля:
- email: почта пользователя
- email_verified: bool
- email_verification_code: код подтверждения
- email_verification_expires: timestamp
- sandbox_enabled: bool (доступ к песочнице)
- plan: "free" | "pro" | "max" | "ultra"
- limit: custom limit (tokens per 5h window)
- blocked: bool
"""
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
import time

import httpx

OWNER = "owner"
OWNER_NAME = os.getenv("OWNER_NAME", "").strip() or "1f"
# pop: песочница не должна их видеть
OWNER_PASSWORD = os.environ.pop("OWNER_PASSWORD", "").strip()
INVITE_ENV = os.environ.pop("INVITE_CODE", "").strip()
FILE = pathlib.Path(os.environ["ACCOUNTS_FILE"]) if os.getenv("ACCOUNTS_FILE") else None
NAME = re.compile(r"[\w.\-]{2,24}")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD, MAX_PASSWORD, MAX_USERS = 8, 128, 20
VERIFICATION_CODE_TTL = 15 * 60  # 15 минут

USERS = {}  # id -> {"name", "hash", "ver", "email", "email_verified", "sandbox_enabled", "plan", "limit", "blocked"}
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


def find_by_email(email: str, users: dict = None):
    if not email:
        return None
    wanted = email.strip().casefold()
    return next((uid for uid, u in (USERS if users is None else users).items()
                 if u.get("email", "").casefold() == wanted), None)


def check_name(name: str, users: dict, uid: str = None) -> str:
    name = name.strip()
    if not NAME.fullmatch(name):
        raise AccountError("Имя: 2–24 символа, буквы, цифры, точка, дефис, _")
    if find(name, users) not in (None, uid):
        raise AccountError("Это имя уже занято", 409)
    return name


def check_email(email: str, users: dict, uid: str = None) -> str:
    email = email.strip().lower()
    if not EMAIL_RE.fullmatch(email):
        raise AccountError("Неверный формат почты")
    existing = find_by_email(email, users)
    if existing not in (None, uid):
        raise AccountError("Эта почта уже зарегистрирована", 409)
    return email


def check_password(password: str) -> str:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise AccountError(f"Пароль: от {MIN_PASSWORD} до {MAX_PASSWORD} символов")
    return password


def check_verification_code(code: str) -> str:
    code = code.strip()
    if not re.fullmatch(r"\d{6}", code):
        raise AccountError("Код: 6 цифр")
    return code


def with_owner(users: dict) -> dict:
    users.setdefault(OWNER, {"name": OWNER_NAME, "hash": "", "ver": 0, "email": "", "email_verified": True,
                             "sandbox_enabled": True, "plan": "ultra", "limit": None, "blocked": False})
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


async def register(name: str, password: str, email: str = "", invite_code: str = "") -> str:
    """Регистрация. Возвращает (uid, verification_code) или (uid, "").
    Если email указан и нет invite_code — создается аккаунт с email_verified=False,
    доступ открывается после подтверждения кода.
    Если invite_code верный — аккаунт создается сразу с верифицированной почтой."""
    check_password(password)
    
    # Проверка инвайт-кода
    has_invite = INVITE_ENV and invite_code and hmac.compare_digest(invite_code.encode(), INVITE_ENV.encode())
    
    if email:
        check_email(email, USERS)
    
    hashed = await asyncio.to_thread(hash_password, password)
    now = time.time()
    
    if has_invite:
        # С инвайтом — сразу верифицирован
        email_verified = bool(email)
        verification_code = ""
        verification_expires = 0
    else:
        # Без инвайта — нужна верификация почты
        email_verified = False
        if email:
            verification_code = f"{secrets.randbelow(1000000):06d}"
            verification_expires = now + VERIFICATION_CODE_TTL
        else:
            verification_code = ""
            verification_expires = 0

    def add(users):
        clean = check_name(name, users)
        if email:
            check_email(email, users)
        if len(users) >= MAX_USERS:
            raise AccountError("Достигнут лимит аккаунтов", 403)
        uid = secrets.token_hex(8)
        users[uid] = {
            "name": clean,
            "hash": hashed,
            "ver": 0,
            "email": email,
            "email_verified": email_verified,
            "email_verification_code": verification_code,
            "email_verification_expires": verification_expires,
            "sandbox_enabled": True,  # по умолчанию включено
            "plan": "free",
            "limit": None,
            "blocked": False
        }
        return uid, verification_code if not has_invite and email else ""

    result = await change(add)
    return result  # (uid, verification_code) или (uid, "")


async def verify_email(uid: str, code: str) -> bool:
    """Подтверждение почты кодом."""
    check_verification_code(code)
    
    def apply(users):
        user = users.get(uid)
        if not user:
            raise AccountError("Аккаунт не найден", 404)
        if user.get("email_verified"):
            return True  # уже подтверждено
        if not user.get("email_verification_code"):
            raise AccountError("Код не запрашивался")
        if time.time() > user.get("email_verification_expires", 0):
            raise AccountError("Код истёк, запросите новый")
        if not hmac.compare_digest(code.encode(), user["email_verification_code"].encode()):
            raise AccountError("Неверный код")
        user["email_verified"] = True
        user["email_verification_code"] = ""
        user["email_verification_expires"] = 0
        user["ver"] = user.get("ver", 0) + 1
        return True
    
    await change(apply)
    return True


async def resend_verification_code(uid: str) -> str:
    """Повторная отправка кода подтверждения."""
    def apply(users):
        user = users.get(uid)
        if not user:
            raise AccountError("Аккаунт не найден", 404)
        if user.get("email_verified"):
            raise AccountError("Почта уже подтверждена")
        if not user.get("email"):
            raise AccountError("Почта не указана")
        code = f"{secrets.randbelow(1000000):06d}"
        user["email_verification_code"] = code
        user["email_verification_expires"] = time.time() + VERIFICATION_CODE_TTL
        return code
    
    return await change(apply)


async def rename(uid: str, name: str) -> str:
    def apply(users):
        users[uid]["name"] = check_name(name, users, uid)
        return users[uid]["name"]
    return await change(apply)


async def set_email(uid: str, email: str) -> str:
    """Смена почты — требует повторной верификации."""
    check_email(email, USERS)
    
    def apply(users):
        user = users.get(uid)
        if not user:
            raise AccountError("Аккаунт не найден", 404)
        if email == user.get("email", "") and user.get("email_verified"):
            return user["email"]  # уже такая и подтверждена
        user["email"] = email
        user["email_verified"] = False
        user["email_verification_code"] = f"{secrets.randbelow(1000000):06d}"
        user["email_verification_expires"] = time.time() + VERIFICATION_CODE_TTL
        user["ver"] = user.get("ver", 0) + 1
        return user["email_verification_code"]
    
    return await change(apply)


async def set_password(uid: str, password: str):
    check_password(password)
    hashed = await asyncio.to_thread(hash_password, password)

    def apply(users):
        users[uid].update(hash=hashed, ver=users[uid]["ver"] + 1)  # старые сессии и отпечатки гаснут

    await change(apply)


async def set_sandbox_enabled(uid: str, enabled: bool):
    """Вкл/выкл песочницы для пользователя (админская функция)."""
    def apply(users):
        if uid not in users or uid == OWNER:
            raise AccountError("Этот аккаунт нельзя изменить", 403)
        users[uid]["sandbox_enabled"] = bool(enabled)
    await change(apply)


async def admin_update_user(uid: str, data: dict):
    """Админское обновление пользователя: plan, limit, blocked, sandbox_enabled."""
    def apply(users):
        if uid not in users or uid == OWNER:
            raise AccountError("Этот аккаунт нельзя изменить", 403)
        user = users[uid]
        if "plan" in data:
            user["plan"] = data["plan"]
        if "limit" in data:
            user["limit"] = data["limit"] if data["limit"] not in (None, "") else None
        if "blocked" in data:
            user["blocked"] = bool(data["blocked"])
        if "sandbox_enabled" in data:
            user["sandbox_enabled"] = bool(data["sandbox_enabled"])
    await change(apply)
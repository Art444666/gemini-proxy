"""Свой аккаунт Telegram через Telethon (MTProto).

Порядок доставки кода (решает сервер Telegram, клиент только просит):
  1) force_sms=False (по умолчанию) — Telegram СНАЧАЛА кладёт код в сервисный
     чат «Telegram» на другом авторизованном устройстве (SentCodeTypeApp).
     Если активной сессии нет — fallback на SMS, потом звонок.
  2) force_sms=True — принудительно SMS (allow_app_hash=False), доставка в
     приложение запрещена.
  3) resend — запросить следующий канал (next_type), обычно звонок, если
     первый не дошёл.

Вход по QR (qr_init → qr_poll) — номер не нужен вообще, только api_id/api_hash.

Сессия попадает в браузер и базу только зашифрованной ключом сервера.
Изменяющее действие выполняется, только если клиент вернул то же значение
confirm, что получил от tg_resolve и показал пользователю.
"""
import asyncio
import base64
import hashlib
import json
import re
import time
from contextlib import asynccontextmanager

from cryptography.fernet import InvalidToken
from starlette.requests import Request
from starlette.responses import JSONResponse
from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import StringSession

from sync_store import CIPHER

READ = {"tg_chats", "tg_read", "tg_search", "tg_resolve"}
WRITE = {"tg_send", "tg_edit", "tg_delete", "tg_join", "tg_leave", "tg_mark_read"}
RATE = ((60, 5), (3600, 30))
WRITES = []
_LOCKS: dict[str, asyncio.Lock] = {}
TIMEOUT = 60
CODE_TTL = 600
QR_TTL = 180
INVITE = re.compile(r"(?:https?://)?t\.me/(?:\+|joinchat/)([\w-]+)/?")
PUBLIC = re.compile(r"(?:@|(?:https?://)?t\.me/)([A-Za-z]\w{3,31})/?")
USERNAME = re.compile(r"[A-Za-z]\w{3,31}")
PHONE = re.compile(r"\+\d{7,15}")
NUMBER = re.compile(r"-?\d+")

CODE_HINTS = {
    "SentCodeTypeApp": "Код отправлен в чат «Telegram» — откройте Telegram на другом устройстве",
    "SentCodeTypeSms": "Код отправлен по SMS",
    "SentCodeTypeCall": "Код будет продиктован голосом — ждите звонка",
    "SentCodeTypeFlashCall": "Ждите «мигающий» звонок — код в номере звонящего",
    "SentCodeTypeFragmentSms": "Код отправлен по SMS через Fragment",
    "SentCodeTypeEmailCode": "Код отправлен на e-mail",
}


def pack(data: dict) -> str:
    return CIPHER.encrypt(json.dumps(data).encode()).decode()


def unpack(box) -> dict:
    try:
        return json.loads(CIPHER.decrypt(str(box or "").encode()))
    except (InvalidToken, ValueError):
        raise ValueError("Вход в Telegram не выполнен: Настройки → Помощник")


def make_client(session: str, api_id: int, api_hash: str):
    return TelegramClient(
        StringSession(session), api_id, api_hash,
        flood_sleep_threshold=30,
        receive_updates=False,
        connection_retries=2,
        timeout=15,
        device_model="Desktop",
        system_version="Windows 10",
        app_version="4.14.9",
        lang_code="ru",
    )


def _lock_for(session: str) -> asyncio.Lock:
    if not session:
        return asyncio.Lock()
    key = hashlib.sha256(session.encode()).hexdigest()[:16]
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    return lock


@asynccontextmanager
async def connected(session: str, api_id: int, api_hash: str):
    async with _lock_for(session):
        client = make_client(session, api_id, api_hash)
        try:
            await client.connect()
            yield client
        finally:
            await client.disconnect()


def friendly(exc: Exception) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return f"Telegram не ответил за {TIMEOUT} с, попробуйте ещё раз"
    if isinstance(exc, errors.FloodWaitError):
        return f"Telegram просит подождать {exc.seconds} с и не повторять запросы"
    known = (
        (errors.PhoneCodeInvalidError, "Неверный код"),
        (errors.PhoneCodeExpiredError, "Код устарел: запросите новый"),
        (errors.PasswordHashInvalidError, "Неверный пароль двухэтапной проверки"),
        (errors.ApiIdInvalidError, "Неверные api_id или api_hash"),
        (errors.PhoneNumberInvalidError, "Неверный номер телефона"),
        (errors.AuthKeyUnregisteredError, "Сессия отозвана: войдите заново"),
        (errors.SessionRevokedError, "Сессия отозвана: войдите заново"),
        (errors.AuthKeyDuplicatedError, "Сессия сброшена Telegram: войдите заново"),
        (errors.AuthTokenExpiredError, "QR-код устарел: обновите"),
        (errors.AuthTokenInvalidError, "QR-код недействителен: обновите"),
        (errors.SendCodeUnavailableError, "Сейчас нельзя отправить код: попробуйте позже"),
        (errors.ResendCodeUnavailableError, "Повторная отправка пока недоступна: подождите"),
        (errors.PeerFloodError, "Telegram ограничил аккаунт за частые сообщения. Подождите"),
        (errors.UserAlreadyParticipantError, "Вы уже участник этого чата"),
        (errors.InviteHashExpiredError, "Ссылка-приглашение больше не действует"),
        (errors.InviteRequestSentError, "Отправлена заявка на вступление: ждите одобрения"),
        (errors.MessageNotModifiedError, "Текст не изменился"),
        (errors.MessageAuthorRequiredError, "Изменять можно только свои сообщения"),
    )
    for kind, text in known:
        if isinstance(exc, kind):
            return text
    if isinstance(exc, errors.RPCError):
        return f"Telegram отклонил запрос: {exc.__class__.__name__}"
    return "Нет связи с Telegram, попробуйте ещё раз"


async def guarded(work):
    try:
        return await asyncio.wait_for(work, TIMEOUT)
    except (errors.RPCError, ConnectionError, OSError, EOFError, asyncio.TimeoutError) as exc:
        raise ValueError(friendly(exc))


# ---------- вход: общие проверки ----------
def api_credentials(body: dict):
    """Только api_id/api_hash — для QR-входа номер не нужен."""
    api_id = str(body.get("api_id") or "").strip()
    api_hash = str(body.get("api_hash") or "").strip().lower()
    if not re.fullmatch(r"\d{4,10}", api_id):
        raise ValueError("api_id состоит только из цифр (my.telegram.org)")
    if not re.fullmatch(r"[0-9a-f]{32}", api_hash):
        raise ValueError("api_hash состоит из 32 символов 0-9 и a-f (my.telegram.org)")
    return int(api_id), api_hash


def credentials(body: dict):
    """api_id/api_hash + номер — для входа по коду."""
    api_id, api_hash = api_credentials(body)
    phone = re.sub(r"[\s()-]", "", str(body.get("phone") or ""))
    if not PHONE.fullmatch(phone):
        raise ValueError("Номер нужен в международном формате: +49...")
    return api_id, api_hash, phone


def _code_info(sent) -> dict:
    """Разбор auth.SentCode: куда именно Telegram положил код и что будет дальше."""
    kind = type(sent.type).__name__
    next_kind = type(sent.next_type).__name__ if sent.next_type else None
    return {
        "in_app": "App" in kind,
        "type": kind,
        "next_type": next_kind,
        "hint": CODE_HINTS.get(kind, f"Код отправлен ({kind})"),
        "next_hint": CODE_HINTS.get(next_kind) if next_kind else None,
    }


# ---------- вход по коду (Telegram → SMS → звонок) ----------
async def send_code(body: dict) -> dict:
    """По умолчанию (force_sms=False) Telegram СНАЧАЛА пытается доставить код
    в приложение (SentCodeTypeApp, если есть другая активная сессия), и только
    при её отсутствии — SMS/звонок. force_sms=True — принудительно SMS."""
    api_id, api_hash, phone = credentials(body)
    force_sms = bool(body.get("force_sms"))
    async with connected("", api_id, api_hash) as client:
        sent = await client.send_code_request(phone, force_sms=force_sms)
        pending = pack({
            "session": client.session.save(),
            "api_id": api_id,
            "api_hash": api_hash,
            "phone": phone,
            "hash": sent.phone_code_hash,
            "t": time.time(),
        })
    return {"pending": pending, **_code_info(sent)}


async def resend_code(body: dict) -> dict:
    """Просит Telegram повторить код другим каналом (обычно next_type — звонок).
    Используй, если код в приложении/SMS не дошёл."""
    data = unpack(body.get("pending"))
    if time.time() - data.get("t", 0) > CODE_TTL:
        raise ValueError("Код устарел: запросите новый")
    async with connected(data["session"], data["api_id"], data["api_hash"]) as client:
        sent = await client(functions.auth.ResendCodeRequest(
            phone_number=data["phone"],
            phone_code_hash=data["hash"],
        ))
        pending = pack({**data, "hash": sent.phone_code_hash, "t": time.time()})
    return {"pending": pending, **_code_info(sent)}


async def sign_in(body: dict) -> dict:
    data = unpack(body.get("pending"))
    if time.time() - data.get("t", 0) > CODE_TTL:
        raise ValueError("Код устарел: запросите новый")
    password = str(body.get("password") or "")
    code = re.sub(r"\D", "", str(body.get("code") or ""))
    awaiting = bool(data.get("awaiting_password"))

    if awaiting:
        if not password:
            raise ValueError("Введите пароль двухэтапной проверки")
    else:
        if not code:
            raise ValueError("Введите код из Telegram")
        if password:
            raise ValueError("Пароль нужен только после кода")

    async with connected(data["session"], data["api_id"], data["api_hash"]) as client:
        try:
            if awaiting:
                await client.sign_in(password=password)
            else:
                await client.sign_in(data["phone"], code, phone_code_hash=data["hash"])
        except errors.SessionPasswordNeededError:
            if awaiting:
                raise ValueError("Неверный пароль двухэтапной проверки")
            return {
                "need_password": True,
                "pending": pack({
                    **data,
                    "t": time.time(),
                    "awaiting_password": True,
                    "session": client.session.save(),
                }),
            }
        me = await client.get_me()
        box = pack({
            "session": client.session.save(),
            "api_id": data["api_id"],
            "api_hash": data["api_hash"],
        })
    return {"box": box, "name": utils.get_display_name(me) or data["phone"]}


# ---------- вход по QR (номер не нужен) ----------
async def qr_init(body: dict) -> dict:
    api_id, api_hash = api_credentials(body)
    async with connected("", api_id, api_hash) as client:
        qr = await client.qr_login()
        url = qr.url
        pending = pack({
            "session": client.session.save(),
            "api_id": api_id,
            "api_hash": api_hash,
            "token": base64.b64encode(qr.token).decode(),
            "t": time.time(),
        })
    return {"qr_url": url, "qr_pending": pending, "ttl": QR_TTL}


async def qr_poll(body: dict) -> dict:
    data = unpack(body.get("qr_pending"))
    if time.time() - data.get("t", 0) > QR_TTL:
        raise ValueError("QR-код устарел: обновите")
    token = base64.b64decode(data["token"])
    password = str(body.get("password") or "")
    awaiting = bool(data.get("awaiting_password"))

    async with connected(data["session"], data["api_id"], data["api_hash"]) as client:
        if awaiting:
            if not password:
                raise ValueError("Введите пароль двухэтапной проверки")
            try:
                await client.sign_in(password=password)
            except errors.PasswordHashInvalidError:
                raise ValueError("Неверный пароль двухэтапной проверки")
        else:
            if password:
                raise ValueError("Сначала отсканируйте QR в Telegram")
            try:
                result = await client(functions.auth.ImportLoginTokenRequest(token))
            except errors.SessionPasswordNeededError:
                return {
                    "need_password": True,
                    "qr_pending": pack({**data, "t": time.time(), "awaiting_password": True}),
                }
            except errors.AuthTokenExpiredError:
                raise ValueError("QR-код устарел: обновите")
            except errors.AuthTokenInvalidError:
                raise ValueError("QR-код недействителен: обновите")
            if isinstance(result, types.auth.LoginToken):
                return {"pending": True}
        me = await client.get_me()
        box = pack({
            "session": client.session.save(),
            "api_id": data["api_id"],
            "api_hash": data["api_hash"],
        })
    return {"box": box, "name": utils.get_display_name(me) or "вы"}


async def log_out(body: dict) -> dict:
    data = unpack(body.get("box"))
    async with connected(data["session"], data["api_id"], data["api_hash"]) as client:
        await client.log_out()
    return {"ok": True}


STEPS = {
    "code": send_code,
    "resend": resend_code,
    "sign": sign_in,
    "qr_init": qr_init,
    "qr_poll": qr_poll,
    "logout": log_out,
}


async def login_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        body = dict(await request.json())
        step = STEPS.get(body.get("step"))
        if step is None:
            raise ValueError("Неизвестный шаг входа")
        return JSONResponse(await guarded(step(body)))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)
    except Exception as exc:
        print("[telegram]", exc.__class__.__name__, str(exc)[:200], flush=True)
        return JSONResponse({"error": f"Не получилось: {exc.__class__.__name__}"}, 502)


# ---------- инструменты ----------
def number(args: dict, key: str, default: int, top: int) -> int:
    try:
        return min(max(int(args.get(key) or default), 1), top)
    except (TypeError, ValueError):
        return default


def one_chat(args: dict) -> str:
    chat = args.get("chat")
    if isinstance(chat, bool) or not isinstance(chat, (str, int)) or not str(chat).strip():
        raise ValueError("Укажите один чат: id из tg_chats, @username, точное название или me")
    return str(chat).strip()


def message_id(args: dict) -> int:
    value = str(args.get("message_id") or "")
    if not value.isdigit() or int(value) < 1:
        raise ValueError("Нужен один message_id из tg_read или tg_search")
    return int(value)


def message_text(args: dict) -> str:
    text = str(args.get("text") or "")
    if not text.strip() or len(text) > 4096:
        raise ValueError("Текст сообщения: от 1 до 4096 символов")
    return text


def check(tool: str, args: dict):
    if tool == "tg_join":
        link = str(args.get("link") or "").strip()
        if not (INVITE.fullmatch(link) or PUBLIC.fullmatch(link)):
            raise ValueError("Нужны @username или ссылка t.me/…")
        return
    if tool == "tg_chats":
        return
    if tool == "tg_search":
        if not str(args.get("query") or "").strip():
            raise ValueError("Пустой запрос поиска")
        if not args.get("chat"):
            return
    one_chat(args)
    if tool in ("tg_edit", "tg_delete"):
        message_id(args)
    if tool in ("tg_send", "tg_edit"):
        message_text(args)


def throttle(now: float = None):
    now = time.time() if now is None else now
    WRITES[:] = [t for t in WRITES if now - t < max(w for w, _ in RATE)]
    for window, limit in RATE:
        recent = [t for t in WRITES if now - t < window]
        if len(recent) >= limit:
            wait = int(window - (now - recent[-limit])) + 1
            raise ValueError(f"Слишком много действий подряд. Подождите {wait} с (массовые рассылки запрещены)")
    WRITES.append(now)


def kind_of(entity) -> str:
    if isinstance(entity, types.User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, types.Channel) and not entity.megagroup:
        return "channel"
    return "group"


async def resolve(client, chat: str):
    if chat.lower() in ("me", "self"):
        return await client.get_me()
    if NUMBER.fullmatch(chat):
        try:
            return await client.get_entity(int(chat))
        except ValueError:
            pass
    if PUBLIC.fullmatch(chat) or USERNAME.fullmatch(chat) or PHONE.fullmatch(chat):
        try:
            return await client.get_entity(chat)
        except ValueError:
            if PHONE.fullmatch(chat):
                raise ValueError(f"Чат {chat} не найден")
    named = []
    async for dialog in client.iter_dialogs(limit=500):
        if str(dialog.id) == chat:
            return dialog.entity
        if (dialog.name or "").casefold() == chat.casefold():
            named.append(dialog)
    if len(named) == 1:
        return named[0].entity
    if named:
        raise ValueError("Несколько чатов с таким названием, укажите id: " + ", ".join(str(d.id) for d in named))
    raise ValueError(f"Чат «{chat}» не найден. Посмотрите список через tg_chats")


async def own_message(client, entity, mid: int):
    message = await client.get_messages(entity, ids=mid)
    if message is None:
        raise ValueError(f"Сообщения {mid} в этом чате нет")
    return message


def line(message, with_chat: bool = False) -> dict:
    sender = "Я" if message.out else utils.get_display_name(message.sender or message.chat)
    out = {
        "id": message.id,
        "from": sender or "",
        "date": message.date.isoformat() if message.date else "",
        "text": (message.message or "")[:1000],
    }
    if message.media:
        out["media"] = type(message.media).__name__.replace("MessageMedia", "")
    if with_chat:
        out["chat_id"] = message.chat_id
        out["chat"] = utils.get_display_name(message.chat) or ""
    return out


def title_of(entity) -> str:
    if getattr(entity, "is_self", False):
        return "Избранное (вы сами)"
    name = utils.get_display_name(entity) or "без названия"
    username = getattr(entity, "username", None)
    return f"{name} (@{username})" if username else name


async def describe(client, tool: str, args: dict) -> dict:
    if tool == "tg_join":
        link = str(args["link"]).strip()
        invite = INVITE.fullmatch(link)
        if invite:
            found = await client(functions.messages.CheckChatInviteRequest(invite.group(1)))
            chat = getattr(found, "chat", None)
            title = title_of(chat) if chat else getattr(found, "title", "без названия")
        else:
            title = title_of(await client.get_entity(link))
        return {"confirm": link, "title": title}
    entity = await resolve(client, one_chat(args))
    peer = utils.get_peer_id(entity)
    info = {"confirm": str(peer), "title": title_of(entity), "id": peer, "kind": kind_of(entity)}
    if tool == "tg_leave" and not isinstance(entity, (types.Chat, types.Channel)):
        raise ValueError("Выйти можно только из группы или канала")
    if tool in ("tg_edit", "tg_delete"):
        message = await own_message(client, entity, message_id(args))
        info["message"] = (message.message or "[без текста]")[:1000]
    return info


async def act(client, tool: str, args: dict, confirmed: str) -> dict:
    if tool == "tg_chats":
        limit, unread = number(args, "limit", 20, 50), args.get("unread") is True
        chats = []
        async for d in client.iter_dialogs(limit=300 if unread else limit):
            if unread and not d.unread_count:
                continue
            chats.append({
                "id": d.id,
                "title": d.name,
                "kind": kind_of(d.entity),
                "unread": d.unread_count,
                "last": (getattr(d.message, "message", "") or "")[:200],
                "date": d.date.isoformat() if d.date else "",
            })
            if len(chats) >= limit:
                break
        return {"chats": chats}
    if tool == "tg_read":
        entity = await resolve(client, one_chat(args))
        messages = await client.get_messages(entity, limit=number(args, "limit", 20, 50))
        return {"chat": title_of(entity), "messages": [line(m) for m in reversed(messages)]}
    if tool == "tg_search":
        entity = await resolve(client, one_chat(args)) if args.get("chat") else None
        messages = await client.get_messages(entity, search=str(args["query"]).strip(),
                                             limit=number(args, "limit", 20, 30))
        return {"messages": [line(m, with_chat=True) for m in messages]}
    if tool == "tg_resolve":
        return await describe(client, str(args.get("tool") or ""), dict(args.get("args") or {}))

    if tool == "tg_join":
        link = str(args["link"]).strip()
        if confirmed != link:
            raise ValueError("Подтверждение не совпадает с действием")
        invite = INVITE.fullmatch(link)
        if invite:
            await client(functions.messages.ImportChatInviteRequest(invite.group(1)))
        else:
            entity = await client.get_entity(link)
            if not isinstance(entity, types.Channel):
                raise ValueError("Это не канал и не группа")
            await client(functions.channels.JoinChannelRequest(entity))
        return {"joined": link}

    entity = await resolve(client, one_chat(args))
    if confirmed != str(utils.get_peer_id(entity)):
        raise ValueError("Подтверждение не совпадает с получателем: действие отменено")
    if tool == "tg_send":
        reply = str(args.get("reply_to") or "")
        sent = await client.send_message(entity, message_text(args), parse_mode=None,
                                         reply_to=int(reply) if reply.isdigit() and int(reply) else None)
        return {"sent": True, "message_id": sent.id, "chat": title_of(entity)}
    if tool == "tg_edit":
        message = await own_message(client, entity, message_id(args))
        await client.edit_message(entity, message.id, message_text(args), parse_mode=None)
        return {"edited": message.id}
    if tool == "tg_delete":
        message = await own_message(client, entity, message_id(args))
        await client.delete_messages(entity, [message.id], revoke=args.get("for_everyone") is True)
        return {"deleted": message.id}
    if tool == "tg_leave":
        if not isinstance(entity, (types.Chat, types.Channel)):
            raise ValueError("Выйти можно только из группы или канала")
        await client.delete_dialog(entity)
        return {"left": title_of(entity)}
    await client.send_read_acknowledge(entity)
    return {"read": title_of(entity)}


async def run(tool: str, args: dict, conf: dict, confirmed: str = "") -> dict:
    if tool not in READ | WRITE:
        raise ValueError("Неизвестный инструмент")
    if tool in WRITE and not confirmed:
        raise ValueError("Нужно подтверждение в браузере")
    if tool == "tg_resolve":
        target = str(args.get("tool") or "")
        if target not in WRITE or not isinstance(args.get("args"), dict):
            raise ValueError("Нечего подтверждать")
        check(target, args["args"])
    else:
        check(tool, args)
    data = unpack(conf.get("box"))
    if tool in WRITE:
        throttle()

    async def work():
        async with connected(data["session"], data["api_id"], data["api_hash"]) as client:
            if not await client.is_user_authorized():
                raise ValueError("Сессия больше не действует: войдите заново")
            return await act(client, tool, args, confirmed)

    return await guarded(work())

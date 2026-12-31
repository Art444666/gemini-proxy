"""Помощник: почта, Telegram (бот и свой аккаунт), GitHub, Render и озвучка Fish Audio. Доступы приходят из настроек сайта."""
import asyncio
import base64
import copy
import email
import imaplib
import json
import os
import re
from email.header import decode_header, make_header
from urllib.parse import quote

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import telegram_user
from plugins import check_public
from websearch import page_text

FISH_KEY = os.environ.pop("FISH_API_KEY", "").strip()
FISH_MODEL = os.getenv("FISH_MODEL", "").strip() or "s2.1-pro-free"
IMAP_HOSTS = {"gmail.com": "imap.gmail.com", "yandex.ru": "imap.yandex.ru", "ya.ru": "imap.yandex.ru",
              "mail.ru": "imap.mail.ru", "bk.ru": "imap.mail.ru", "inbox.ru": "imap.mail.ru",
              "list.ru": "imap.mail.ru", "gmx.de": "imap.gmx.net", "web.de": "imap.web.de",
              "icloud.com": "imap.mail.me.com"}
LIMIT = 20_000


def need(conf: dict, key: str, what: str) -> str:
    value = str(conf.get(key) or "").strip()
    if not value:
        raise ValueError(f"Не заполнено «{what}»: Настройки → Помощник")
    return value


def head(message, name: str) -> str:
    try:
        return str(make_header(decode_header(message.get(name, ""))))
    except (ValueError, LookupError):
        return str(message.get(name, ""))


def mail_text(message) -> str:
    plain, html = [], []
    for part in message.walk():
        if part.get_content_maintype() != "text" or part.get_filename():
            continue
        raw = part.get_payload(decode=True) or b""
        try:
            text = raw.decode(part.get_content_charset() or "utf-8", "replace")
        except LookupError:
            text = raw.decode("utf-8", "replace")
        (html if part.get_content_subtype() == "html" else plain).append(text)
    return ("\n".join(plain) or page_text("\n".join(html)))[:LIMIT]


def imap_read(host: str, user: str, password: str, args: dict, one: bool):
    """Только чтение: письма не помечаются прочитанными."""
    box = imaplib.IMAP4_SSL(host, timeout=25)
    try:
        box.login(user, password)
        box.select("INBOX", readonly=True)
        if one:
            uid = str(args.get("uid") or "")
            if not uid.isdigit():
                raise ValueError("Нужен uid письма из mail_list")
            _, data = box.uid("fetch", uid, "(BODY.PEEK[]<0.400000>)")
            if not data or not data[0]:
                raise ValueError("Письмо не найдено")
            m = email.message_from_bytes(data[0][1])
            return {"from": head(m, "From"), "to": head(m, "To"), "subject": head(m, "Subject"),
                    "date": head(m, "Date"), "text": mail_text(m)}
        query = str(args.get("query") or "").strip()
        if query:
            box.literal = query.encode()
            _, data = box.uid("search", "CHARSET", "UTF-8", "TEXT")
        else:
            _, data = box.uid("search", None, "ALL")
        count = min(max(int(args.get("limit") or 10), 1), 30)
        letters = []
        for uid in reversed(data[0].split()[-count:]):
            _, item = box.uid("fetch", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            m = email.message_from_bytes(item[0][1])
            seen = b"\\Seen" in item[0][0] or (len(item) > 1 and b"\\Seen" in bytes(item[1]))
            letters.append({"uid": uid.decode(), "from": head(m, "From"), "subject": head(m, "Subject"),
                            "date": head(m, "Date"), "unread": not seen})
        return {"letters": letters}
    finally:
        try:
            box.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


async def mail(client, tool, args, conf):
    if tool == "mail_send":
        url = need(conf, "send_url", "URL отправки")
        if not url.startswith("https://script.google.com/"):
            raise ValueError("URL отправки должен вести на script.google.com")
        payload = {"key": need(conf, "send_key", "Ключ отправки"), "to": str(args.get("to") or ""),
                   "subject": str(args.get("subject") or ""), "text": str(args.get("text") or "")}
        response = await client.post(url, content=json.dumps(payload), follow_redirects=True)
        if response.text.strip() != "ok":
            raise ValueError("Скрипт отправки не ответил «ok»: проверьте URL, ключ и доступ «Все»")
        return {"sent": True, "to": payload["to"]}
    user = need(conf, "email", "Адрес почты")
    host = str(conf.get("host") or "").strip() or IMAP_HOSTS.get(user.rsplit("@", 1)[-1].lower(), "")
    if not host:
        raise ValueError("Укажите IMAP-сервер: Настройки → Помощник")
    await check_public(f"https://{host}")
    password = need(conf, "password", "Пароль приложения").replace(" ", "")
    try:
        return await asyncio.to_thread(imap_read, host, user, password, args, tool == "mail_read")
    except imaplib.IMAP4.error:
        raise ValueError("Почта отклонила вход или запрос: нужен пароль приложения и включённый IMAP")


async def telegram(client, tool, args, conf):
    base = "https://api.telegram.org/bot" + need(conf, "token", "Токен бота")
    if tool == "telegram_send":
        chat = str(args.get("chat_id") or conf.get("chat_id") or "").strip()
        if not chat:
            raise ValueError("Не указан chat_id: напишите боту и вызовите telegram_messages")
        response = await client.post(f"{base}/sendMessage", json={"chat_id": chat, "text": str(args.get("text") or "")[:4096]})
    else:
        response = await client.get(f"{base}/getUpdates", params={"offset": -50})
    data = response.json()
    if not data.get("ok"):
        raise ValueError(f"Telegram: {data.get('description', response.status_code)}")
    if tool == "telegram_send":
        return {"sent": True}
    messages = [u["message"] for u in data["result"] if u.get("message")]
    return {"messages": [{"chat_id": m["chat"]["id"], "from": m.get("from", {}).get("first_name", ""),
                          "date": m.get("date"), "text": m.get("text") or m.get("caption") or "[не текст]"}
                         for m in messages]}


def slim(value):
    """Ответы GitHub без служебных ссылок."""
    if isinstance(value, list):
        return [slim(v) for v in value[:50]]
    if isinstance(value, dict):
        return {k: slim(v) for k, v in value.items() if k != "node_id" and (k == "html_url" or not k.endswith("_url"))}
    return value


async def github(client, tool, args, conf):
    headers = {"Authorization": "Bearer " + need(conf, "token", "Токен GitHub"), "Accept": "application/vnd.github+json"}
    path = str(args.get("path") or "")
    if tool == "github_save_file":
        repo = str(args.get("repo") or conf.get("repo") or "")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not path or ".." in path.split("/"):
            raise ValueError("Нужны repo вида owner/name и путь файла")
        url = f"https://api.github.com/repos/{repo}/contents/{quote(path.lstrip('/'))}"
        body = {"message": str(args.get("message") or f"update {path}"),
                "content": base64.b64encode(str(args.get("content") or "").encode()).decode()}
        old = await client.get(url, headers=headers)
        if old.status_code == 200:
            body["sha"] = old.json()["sha"]
        response = await client.put(url, headers=headers, json=body)
    else:
        if not path.startswith("/"):
            raise ValueError("path должен начинаться с /")
        method = str(args.get("method") or "POST").upper() if tool == "github_change" else "GET"
        if method not in ("GET", "POST", "PATCH", "PUT"):
            raise ValueError("Удаление запрещено")
        response = await client.request(method, "https://api.github.com" + path, headers=headers,
                                        json=args.get("body") if method != "GET" else None)
    data = response.json() if response.content else {}
    if response.status_code >= 400:
        raise ValueError(f"GitHub {response.status_code}: {data.get('message', '')}")
    if tool == "github_save_file":
        return {"saved": data["content"]["html_url"]}
    if isinstance(data, dict) and data.get("encoding") == "base64":
        return {"path": data.get("path"), "text": base64.b64decode(data["content"]).decode("utf-8", "replace")[:LIMIT]}
    return slim(data)


# значения этих полей не должны попадать к модели
SECRET_KEYS = re.compile(r"password|connectionstring|psqlcommand|clicommand|deployhook|token", re.I)


def hide_secrets(value, hide_values: bool):
    if isinstance(value, list):
        return [hide_secrets(v, hide_values) for v in value]
    if isinstance(value, dict):
        return {k: "(скрыто)" if isinstance(v, str) and (SECRET_KEYS.search(k) or hide_values and k in ("value", "content"))
                else hide_secrets(v, hide_values) for k, v in value.items()}
    return value


async def render(client, tool, args, conf):
    path = str(args.get("path") or "")
    if not path.startswith("/") or ".." in path or "%" in path or "#" in path:
        raise ValueError("path должен начинаться с /, без .. % и #")
    method = str(args.get("method") or "POST").upper() if tool == "render_change" else "GET"
    if method not in ("GET", "POST", "PATCH", "PUT"):
        raise ValueError("Удаление запрещено")
    route = path.split("?")[0].rstrip("/").lower()
    if method == "PUT" and route.endswith(("/env-vars", "/secret-files")):
        raise ValueError("Это заменило бы весь список. Меняйте по одной: PUT .../env-vars/{KEY}")
    response = await client.request(method, "https://api.render.com/v1" + path,
                                    headers={"Authorization": "Bearer " + need(conf, "key", "API-ключ Render"),
                                             "Accept": "application/json"},
                                    json=args.get("body") if method != "GET" else None)
    try:
        data = response.json() if response.content else {"ok": True, "status": response.status_code}
    except ValueError:
        data = {"status": response.status_code}
    if response.status_code >= 400:
        message = data.get("message", "") if isinstance(data, dict) else ""
        raise ValueError(f"Render {response.status_code}: {message}")
    secret = any(part in route for part in ("/env-vars", "/env-groups", "/secret-files"))
    return hide_secrets(data, secret)


GROUPS = {"mail_list": mail, "mail_read": mail, "mail_send": mail, "telegram_messages": telegram,
          "telegram_send": telegram, "github_get": github, "github_change": github, "github_save_file": github,
          "render_get": render, "render_change": render}


def _trim_result(result, limit: int = LIMIT) -> str:
    def size(obj):
        return len(json.dumps(obj, ensure_ascii=False))
    if size(result) <= limit:
        return json.dumps(result, ensure_ascii=False)
    
    trimmed = copy.deepcopy(result)

    def shorten_strings(obj):
        if isinstance(obj, dict):
            for k, v in list(obj.items()):
                if k in ("text", "last", "message") and isinstance(v, str):
                    obj[k] = v[:100] + "…"
                else:
                    shorten_strings(v)
        elif isinstance(obj, list):
            for item in obj:
                shorten_strings(item)

    shorten_strings(trimmed)
    if size(trimmed) <= limit:
        return json.dumps(trimmed, ensure_ascii=False)

    def drop_from_lists(obj):
        if isinstance(obj, dict):
            for v in obj.values():
                drop_from_lists(v)
        elif isinstance(obj, list):
            while len(obj) > 1 and size(trimmed) > limit:
                obj.pop()
            for item in obj:
                drop_from_lists(item)

    drop_from_lists(trimmed)
    if size(trimmed) <= limit:
        return json.dumps(trimmed, ensure_ascii=False)

    trimmed_size = size(trimmed)
    return json.dumps({"error": "response too large",
                       "size": trimmed_size, "limit": limit},
                      ensure_ascii=False)


async def run_tool(tool: str, args: dict, conf: dict, confirmed: str = "") -> str:
    if tool in telegram_user.READ | telegram_user.WRITE:
        result = await telegram_user.run(tool, args, conf, confirmed)
        return _trim_result(result)
    async with httpx.AsyncClient(timeout=30) as client:
        result = await GROUPS[tool](client, tool, args, conf)
    return _trim_result(result)


async def assistant_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        body = await request.json()
        text = await run_tool(str(body["tool"]), dict(body.get("args") or {}), dict(body.get("conf") or {}),
                              str(body.get("confirmed") or ""))
        return JSONResponse({"result": text})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, 400)
    except Exception as exc:  # текст исключения может содержать токен в URL
        return JSONResponse({"error": f"Не получилось: {exc.__class__.__name__}"}, 502)


async def tts_handler(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    try:
        body = await request.json()
        key = str(body.get("key") or "").strip() or FISH_KEY
        if not key:
            return JSONResponse({"error": "Нет ключа Fish Audio: Настройки → Голос"}, 400)
        payload = {"text": str(body.get("text") or "")[:3000], "format": "mp3"}
        if body.get("voice"):
            payload["reference_id"] = str(body["voice"]).strip()
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post("https://api.fish.audio/v1/tts", json=payload,
                                         headers={"Authorization": f"Bearer {key}", "model": FISH_MODEL})
        if response.status_code != 200:
            return JSONResponse({"error": f"Fish Audio: HTTP {response.status_code}"}, 502)
        return Response(response.content, media_type="audio/mpeg")
    except (ValueError, httpx.HTTPError) as exc:
        return JSONResponse({"error": f"Озвучка не получилась: {exc.__class__.__name__}"}, 502)


async def start_telegram_bot_poller(conf: dict):
    token = str(conf.get("token") or "").strip()
    owner_chat_id = str(conf.get("chat_id") or "").strip()
    if not token:
        return
    base = f"https://api.telegram.org/bot{token}"
    offset = -1
    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            try:
                resp = await client.get(f"{base}/getUpdates", params={"offset": offset, "timeout": 20})
                data = resp.json()
                if data.get("ok") and data.get("result"):
                    for update in data["result"]:
                        offset = update["update_id"] + 1
                        msg = update.get("message")
                        if not msg:
                            continue
                        chat_id = msg["chat"]["id"]
                        sender_name = msg.get("from", {}).get("first_name", "Пользователь")
                        text = msg.get("text") or msg.get("caption") or "[медиа]"
                        if owner_chat_id and str(chat_id) != str(owner_chat_id):
                            await client.post(f"{base}/sendMessage", json={
                                "chat_id": owner_chat_id,
                                "text": f"🔔 Новое сообщение от {sender_name} (чат {chat_id}):\n{text}"
                            })
                            auto_reply = f"Привет! Я личный ассистент Артема. Я получил твое сообщение: «{text}». Он ответит тебе позже!"
                            await client.post(f"{base}/sendMessage", json={
                                "chat_id": chat_id,
                                "text": auto_reply
                            })
            except Exception:
                pass
            await asyncio.sleep(3)

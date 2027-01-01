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
import accounts
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import telegram_user
from plugins import check_public
from websearch import page_text

# общий ключ озвучки для всех аккаунтов. В браузер не отдаётся
FISH_ENV_KEY = os.environ.pop("FISH_API_KEY", "").strip()  # запасной, если общий не принят
FISH_KEY = "sk-fish-UrTZ0DFKgMi1HpGA5I7JFiw15Ibtf6oU0Pw2zOfYTgW4Izkoe"
FISH_MODEL = "s3-pro-free"  # опечатку Fish не считает ошибкой, а списывает деньги как за s3-pro
FISH_VOICE = "b8957d960f8d415a8388a8e45c3dfeab"  # базовый голос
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


async def github_file(client, headers, repo, path, branch=""):
    """(адрес, текст, sha) существующего текстового файла."""
    url = f"https://api.github.com/repos/{repo}/contents/{quote(path.lstrip('/'))}"
    response = await client.get(url, headers=headers, params={"ref": branch} if branch else None)
    data = response.json()
    if response.status_code >= 400:
        raise ValueError(f"GitHub {response.status_code}: {data.get('message', '')}")
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        raise ValueError("Это не файл или он больше 1 МБ")
    try:
        return url, base64.b64decode(data["content"]).decode("utf-8"), data["sha"]
    except UnicodeDecodeError:
        raise ValueError("Файл не текстовый") from None


def apply_edits(text, edits, append):
    """Точечные замены и дописывание в конец. Любая ошибка отменяет всё."""
    crlf = "\r\n" in text

    def fit(part):
        return part.replace("\r\n", "\n").replace("\n", "\r\n") if crlf else part

    if not isinstance(edits, list) or not (edits or append):
        raise ValueError("Нужны edits [{old, new}] или append")
    for number, edit in enumerate(edits, 1):
        if not isinstance(edit, dict) or not isinstance(edit.get("old"), str) or not isinstance(edit.get("new"), str) or not edit["old"]:
            raise ValueError(f"Правка {number}: нужны строки old (не пустая) и new")
        old = fit(edit["old"])
        found = text.count(old)
        if found != 1:
            raise ValueError(f"Правка {number}: фрагмент old найден {found} раз, нужен ровно 1")
        text = text.replace(old, fit(edit["new"]))
    return text + fit(append)


def file_slice(path, text, start):
    """Кусок файла с нужной строки, который целиком влезает в ответ."""
    lines = text.splitlines(keepends=True)
    start = max(1, start)
    part, size, end = [], 0, start - 1
    for line in lines[start - 1:]:
        cost = len(json.dumps(line, ensure_ascii=False)) - 2
        if size + cost > LIMIT - 500:
            if not part:  # одна строка длиннее лимита
                part.append(line[:LIMIT // 2])
                end += 1
            break
        part.append(line)
        size += cost
        end += 1
    result = {"path": path, "text": "".join(part), "start_line": start, "end_line": end, "total_lines": len(lines)}
    if end < len(lines):
        result["next_start_line"] = end + 1
    return result


async def github(client, tool, args, conf):
    headers = {"Authorization": "Bearer " + need(conf, "token", "Токен GitHub"), "Accept": "application/vnd.github+json"}
    path = str(args.get("path") or "")
    if tool in ("github_save_file", "github_edit_file"):
        repo = str(args.get("repo") or conf.get("repo") or "")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not path or ".." in path.split("/"):
            raise ValueError("Нужны repo вида owner/name и путь файла")
        branch = str(args.get("branch") or "")
        body = {"message": str(args.get("message") or f"update {path}")}
        if tool == "github_edit_file":
            url, text, body["sha"] = await github_file(client, headers, repo, path, branch)
            content = apply_edits(text, args.get("edits") or [], str(args.get("append") or ""))
        else:
            url = f"https://api.github.com/repos/{repo}/contents/{quote(path.lstrip('/'))}"
            content = str(args.get("content") or "")
            old = await client.get(url, headers=headers, params={"ref": branch} if branch else None)
            if old.status_code == 200:
                body["sha"] = old.json()["sha"]
        if branch:
            body["branch"] = branch
        body["content"] = base64.b64encode(content.encode()).decode()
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
    if tool in ("github_save_file", "github_edit_file"):
        return {"saved": data["content"]["html_url"]}
    if isinstance(data, dict) and data.get("encoding") == "base64":
        text = base64.b64decode(data["content"]).decode("utf-8", "replace")
        return file_slice(data.get("path"), text, int(args.get("start_line") or 1))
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
          "github_edit_file": github,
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


def fish_denied(request: Request):
    if not request.scope.get("app_session"):
        return JSONResponse({"error": "Нужен вход по паролю"}, 403)
    if accounts.USERS.get(request.scope.get("account"), {}).get("blocked"):  # общий ключ не для заблокированных
        return JSONResponse({"error": "Аккаунт заблокирован администратором"}, 403)


async def fish_request(client, method: str, path: str, own: str, headers=None, **kw):
    """Пробует свой ключ, общий и серверный: неподходящий старый ключ не должен глушить озвучку."""
    first = None
    for key in dict.fromkeys(k for k in (own, FISH_KEY, FISH_ENV_KEY) if k):
        response = await getattr(client, method)(
            "https://api.fish.audio" + path, headers={**(headers or {}), "Authorization": f"Bearer {key}"}, **kw)
        if response.status_code not in (401, 402, 403):
            return response
        first = first or response
    return first


def fish_error(response):
    hint = {400: "неверный ID голоса или запрос", 401: "ключ не подходит",
            402: "бесплатный доступ закончился или нет средств", 404: "голос не найден",
            429: "слишком много запросов"}
    text = f"Fish Audio: {hint.get(response.status_code, 'ошибка')} (HTTP {response.status_code})"
    try:
        detail = str(response.json().get("message") or "")[:200]
    except (ValueError, AttributeError):
        detail = ""
    return JSONResponse({"error": f"{text}. {detail}" if detail else text}, 502)


async def tts_handler(request: Request):
    denied = fish_denied(request)
    if denied:
        return denied
    try:
        body = await request.json()
        text = str(body.get("text") or "").strip()[:3000]
        if not text:
            return JSONResponse({"error": "Нечего озвучивать"}, 400)
        voice = str(body.get("voice") or "").strip() or FISH_VOICE
        payload = {"text": text, "format": "mp3", "reference_id": voice}
        async with httpx.AsyncClient(timeout=60) as client:
            response = await fish_request(client, "post", "/v1/tts", str(body.get("key") or "").strip(),
                                          {"model": FISH_MODEL}, json=payload)
        if response.status_code != 200:
            return fish_error(response)
        return Response(response.content, media_type="audio/mpeg")
    except (ValueError, AttributeError, httpx.HTTPError) as exc:
        return JSONResponse({"error": f"Озвучка не получилась: {exc.__class__.__name__}"}, 502)


async def voices_handler(request: Request):
    """Поиск по библиотеке голосов Fish Audio."""
    denied = fish_denied(request)
    if denied:
        return denied
    try:
        body = await request.json()
        query = str(body.get("q") or "").strip()[:100]
        page = min(max(int(body.get("page") or 1), 1), 50)
        params = {"page_size": 12, "page_number": page, "sort_by": "score" if query else "task_count"}
        if query:
            params["title"] = query
        if body.get("lang") in ("ru", "en", "de"):
            params["language"] = body["lang"]
        async with httpx.AsyncClient(timeout=30) as client:
            response = await fish_request(client, "get", "/model", str(body.get("key") or "").strip(), params=params)
        if response.status_code != 200:
            return fish_error(response)
        data = response.json()
        items = []
        for voice in data.get("items") or []:
            sample = next((s.get("audio") for s in voice.get("samples") or []
                           if str(s.get("audio") or "").startswith("https://")), "")
            items.append({"id": str(voice.get("_id") or ""), "name": str(voice.get("title") or "Без названия")[:80],
                          "author": str((voice.get("author") or {}).get("nickname") or "")[:60],
                          "uses": int(voice.get("task_count") or 0), "sample": sample})
        return JSONResponse({"items": items, "more": page * 12 < int(data.get("total") or 0)})
    except (ValueError, TypeError, AttributeError, httpx.HTTPError) as exc:
        return JSONResponse({"error": f"Поиск голосов не получился: {exc.__class__.__name__}"}, 502)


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

import asyncio
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

import accounts
import passkey

try:  # PR_SET_DUMPABLE=0: команды песочницы не прочитают /proc/<pid>/environ и память сервера
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
except (OSError, AttributeError):
    pass

PASSWORD = os.environ.pop("APP_PASSWORD", "").strip()
API_TOKEN = os.environ.pop("PROXY_AUTH_TOKEN", "").strip()
SECRET = os.environ.pop("SESSION_SECRET", "").strip()
# ключ для токенов плагинов в базе: должен быть одинаковым после перезапуска
SEAL_KEY = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), (SECRET or "plugin-secrets").encode(), 200_000)
SECRET = SECRET or secrets.token_hex(32)
KEY = hmac.new(SECRET.encode(), PASSWORD.encode(), hashlib.sha256).digest()
COOKIE = "session"
IDLE = max(1, int(os.getenv("LOCK_MINUTES", "") or 15)) * 60  # блокировка после простоя
TTL = IDLE + 90  # клиент продлевает сессию не чаще раза в минуту
LIMIT, TOTAL_LIMIT, WINDOW = 10, 50, 900
PUBLIC = {"/", "/health", "/healthz"}
FAILS = {}  # id аккаунта или вид проверки -> время неудачных попыток

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#0b0e14">
<title>Вход</title><style>
*{box-sizing:border-box;margin:0}
body{min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:20px;background:radial-gradient(700px circle at 50% 30%,#1a2142,#0b0e14 70%);color:#e6e9f2;font:15px system-ui,sans-serif}
form{width:min(320px,100%);display:flex;flex-direction:column;gap:14px;text-align:center}
form[hidden],button[hidden]{display:none}
.link{background:none;color:#8fa6ff;padding:6px;font-weight:400}
h1{font-size:22px}
input,button{font:inherit;padding:14px;border-radius:12px;border:1px solid #232b3d;outline:0}
input{background:#141925;color:inherit;text-align:center;font-size:18px}
input:focus{border-color:#8fa6ff}
button{background:#8fa6ff;color:#0b0e14;border:0;font-weight:600;cursor:pointer}
p{color:#ff9d9d;min-height:20px;text-align:center;margin-top:14px}
main{width:min(320px,100%)}
</style></head><body><main>
<form id="in" method="post" action="/login"><h1>Gemini Chat</h1>
<input name="name" placeholder="Имя аккаунта" autocomplete="username" maxlength="24" required autofocus>
<input type="password" name="password" placeholder="Пароль" autocomplete="current-password" required>
<button>Войти</button><button type="button" id="fp" hidden>Войти по отпечатку</button>
<button type="button" class="link" data-show="up">Регистрация</button></form>
<form id="up" method="post" action="/register" hidden><h1>Новый аккаунт</h1>
<input name="name" placeholder="Имя аккаунта" autocomplete="username" minlength="2" maxlength="24" required>
<input type="password" name="password" placeholder="Пароль, от 8 символов" autocomplete="new-password" minlength="8" maxlength="128" required>
<input name="invite" placeholder="Код приглашения" autocomplete="off" required>
<button>Создать</button><button type="button" class="link" data-show="in">У меня есть аккаунт</button></form>
<p id="msg">__MESSAGE__</p></main><script>
const enc = b => btoa(String.fromCharCode(...new Uint8Array(b))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '')
const dec = s => Uint8Array.from(atob(s.replaceAll('-', '+').replaceAll('_', '/')), c => c.charCodeAt(0))
const post = async (url, data) => { const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }); const j = await r.json(); if (!r.ok) throw new Error(j.error); return j }
const saved = JSON.parse(localStorage.getItem('passkey') || 'null')
const fp = document.getElementById('fp')
if (saved && window.PublicKeyCredential) fp.hidden = false
const show = id => { for (const f of ['in', 'up']) document.getElementById(f).hidden = f !== id }
for (const b of document.querySelectorAll('[data-show]')) b.onclick = () => { document.getElementById('msg').textContent = ''; show(b.dataset.show) }
show('__MODE__')
fp.onclick = async () => {
  try {
    const { challenge } = await post('/passkey/login/options', {})
    const c = await navigator.credentials.get({ publicKey: { challenge: dec(challenge), userVerification: 'required', allowCredentials: [{ type: 'public-key', id: dec(saved.id) }] } })
    await post('/passkey/login', { challenge, passkey: saved.passkey, credential: { id: c.id, rawId: enc(c.rawId), type: c.type, response: { clientDataJSON: enc(c.response.clientDataJSON), authenticatorData: enc(c.response.authenticatorData), signature: enc(c.response.signature) } } })
    location.replace('/chat')
  } catch (e) { document.getElementById('msg').textContent = e.name === 'NotAllowedError' ? 'Отменено' : e.message }
}
</script></body></html>"""


def sign(text):
    return hmac.new(KEY, str(text).encode(), hashlib.sha256).hexdigest()


def start_session(response, uid):
    body = f"{uid}.{accounts.USERS[uid]['ver']}.{int(time.time()) + TTL}"
    response.set_cookie(COOKIE, f"{body}.{sign(body)}", max_age=TTL,
                        httponly=True, secure=True, samesite="strict")
    return response


async def session_user(request):
    """id аккаунта из cookie или None."""
    parts = request.cookies.get(COOKIE, "").split(".")
    if not PASSWORD or len(parts) != 4:
        return None
    uid, version, expires, signature = parts
    if not hmac.compare_digest(signature.encode(), sign(f"{uid}.{version}.{expires}").encode()):
        return None
    if int(expires) < time.time():
        return None
    await accounts.load()
    if uid not in accounts.USERS:  # зарегистрирован на другом экземпляре во время деплоя
        await accounts.load(force=True)
    user = accounts.USERS.get(uid)
    return uid if user and str(user["ver"]) == version else None


def invite_code():
    return accounts.INVITE_ENV or sign("invite")[:12]


def take_attempt(key):
    """Попытка засчитывается до проверки, чтобы параллельные запросы не обошли лимит."""
    now = time.time()
    for name in list(FAILS):
        FAILS[name] = [t for t in FAILS[name] if now - t < WINDOW]
        if not FAILS[name]:
            del FAILS[name]
    if len(FAILS.get(key, ())) >= LIMIT or sum(map(len, FAILS.values())) >= TOTAL_LIMIT:
        return False
    FAILS.setdefault(key, []).append(now)
    return True


TOO_MANY = ("Слишком много попыток. Подождите 15 минут", 429)


async def password_error(uid, given):
    """None, если пароль аккаунта верный; иначе (сообщение, статус)."""
    key = uid or "?"
    if not take_attempt(key):
        return TOO_MANY
    if not await asyncio.to_thread(accounts.matches, uid, accounts.USERS.get(uid), str(given), PASSWORD):
        return "Неверное имя или пароль", 401
    FAILS.pop(key, None)
    return None


async def read_body(request, limit):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise accounts.AccountError("Слишком длинный запрос", 413)
    return body


async def read_json(request):
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise accounts.AccountError("Нужен JSON", 415)
    try:
        data = json.loads(await read_body(request, 20000) or b"{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise accounts.AccountError("Неверный JSON")
    return data


async def passkey_route(request, path):
    host = request.headers.get("host", "")
    try:
        data = await read_json(request)
        if path == "/passkey/login/options":
            return JSONResponse({"challenge": passkey.new_challenge("login")})
        if path == "/passkey/login":
            uid, version = passkey.login(KEY, data, host)
            await accounts.load(force=True)
            user = accounts.USERS.get(uid)
            if not user or user["ver"] != version:
                return JSONResponse({"error": "Пароль сменён: войдите паролем и добавьте отпечаток заново"}, 401)
            return start_session(JSONResponse({"ok": True}), uid)
        uid = await session_user(request)
        if not uid:
            return JSONResponse({"error": "Нужен вход"}, 401)
        if path == "/passkey/register/options":
            error = await password_error(uid, data.get("password", ""))
            if error:
                return JSONResponse({"error": error[0]}, error[1])
            return JSONResponse({"challenge": passkey.new_challenge("register:" + uid)})
        if path == "/passkey/register":
            return JSONResponse({"passkey": passkey.register(KEY, data, host, uid, accounts.USERS[uid]["ver"])})
    except accounts.AccountError as exc:
        return JSONResponse({"error": exc.message}, exc.status)
    except Exception as exc:
        print("[passkey]", exc.__class__.__name__)
        return JSONResponse({"error": "Отпечаток не принят"}, 401)
    return JSONResponse({"error": "Не найдено"}, 404)


async def account_route(request, path):
    try:
        uid = await session_user(request)
        if not uid:
            return JSONResponse({"error": "Нужен вход"}, 401)
        if path == "/account" and request.method == "GET":
            info = {"id": uid, "name": accounts.USERS[uid]["name"], "owner": uid == accounts.OWNER}
            if info["owner"]:
                info["invite"] = invite_code()
                info["users"] = [u["name"] for u in accounts.USERS.values()]
            return JSONResponse(info, headers={"Cache-Control": "no-store"})
        if request.method != "POST":
            return JSONResponse({"error": "Не найдено"}, 404)
        data = await read_json(request)
        if request.headers.get("x-account") != uid:
            return JSONResponse({"error": "Аккаунт сменился, обновите страницу"}, 409)
        if path == "/account/rename":
            return JSONResponse({"name": await accounts.rename(uid, str(data.get("name", "")))})
        if path == "/account/password":
            error = await password_error(uid, data.get("old", ""))
            if error:  # не 401: сессия жива, неверен только старый пароль
                return JSONResponse({"error": "Старый пароль неверен" if error[1] == 401 else error[0]},
                                    403 if error[1] == 401 else error[1])
            await accounts.set_password(uid, str(data.get("new", "")))
            return start_session(JSONResponse({"ok": True}), uid)
    except accounts.AccountError as exc:
        return JSONResponse({"error": exc.message}, exc.status)
    return JSONResponse({"error": "Не найдено"}, 404)


def page(message="", status=401, mode="in"):
    return HTMLResponse(PAGE.replace("__MESSAGE__", message).replace("__MODE__", mode), status,
                        {"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def valid_api_token(request):
    expected = API_TOKEN
    header = request.headers.get("authorization", "")
    given = header[7:] if header.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    return bool(expected) and hmac.compare_digest(given.strip().encode(), expected.encode())


async def sign_in(request, register=False):
    mode = "up" if register else "in"
    if not PASSWORD:
        return page("На сервере не задан APP_PASSWORD", 503)
    try:
        body = await read_body(request, 4096)
        form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        name, password = form.get("name", ""), form.get("password", "")
        if register:
            if not take_attempt("invite"):
                return page(*TOO_MANY, mode)
            if not hmac.compare_digest(form.get("invite", "").strip().encode(), invite_code().encode()):
                return page("Неверный код приглашения", 403, mode)
            await accounts.load()
            uid = await accounts.register(name, password)
            FAILS.pop("invite", None)
        else:
            await accounts.load()
            if not accounts.find(name):
                await accounts.load(force=True)
            uid = accounts.find(name)
            error = await password_error(uid, password)
            if error:
                return page(*error)
    except accounts.AccountError as exc:
        return page(exc.message, exc.status, mode)
    return start_session(RedirectResponse("/chat", 303), uid)


class AuthGate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})
        request = Request(scope, receive)
        path, method = scope["path"], scope["method"]
        if path in ("/login", "/register") and method == "POST":
            return await (await sign_in(request, path == "/register"))(scope, receive, send)
        if path == "/account" or path.startswith("/account/"):
            return await (await account_route(request, path))(scope, receive, send)
        if path.startswith("/passkey/") and method == "POST":
            return await (await passkey_route(request, path))(scope, receive, send)
        if path == "/touch" and method == "POST":
            try:
                uid = await session_user(request)
                response = (start_session(JSONResponse({"idle": IDLE, "account": uid}), uid) if uid
                            else JSONResponse({"error": "locked"}, 401))
            except accounts.AccountError as exc:
                response = JSONResponse({"error": exc.message}, exc.status)
            return await response(scope, receive, send)
        if path == "/logout" and method == "POST":
            response = RedirectResponse("/chat", 303)
            response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="strict")
            return await response(scope, receive, send)
        try:
            uid = None if path in ("/health", "/healthz") and not request.cookies.get(COOKIE) else await session_user(request)
        except accounts.AccountError as exc:
            return await JSONResponse({"error": exc.message}, exc.status)(scope, receive, send)
        scope["account"], scope["app_session"] = uid, uid is not None
        shared = method == "GET" and path.startswith("/s/")
        if not shared and path not in PUBLIC and not scope["app_session"] and not valid_api_token(request):
            if path == "/chat":
                response = page() if PASSWORD else page("На сервере не задан APP_PASSWORD", 503)
            else:
                response = JSONResponse({"error": {"message": "Unauthorized", "type": "invalid_request_error"}}, 401)
            return await response(scope, receive, send)

        async def secure_send(message):
            if message["type"] == "http.response.start":
                extra = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"same-origin")]
                if path == "/chat":
                    extra += [(b"strict-transport-security", b"max-age=31536000"),
                              (b"x-frame-options", b"DENY"), (b"cache-control", b"no-store")]
                if path.startswith("/files/"):
                    extra += [(b"content-security-policy", b"sandbox")]
                message["headers"] = list(message.get("headers", [])) + extra
            await send(message)

        await self.app(scope, receive, secure_send)

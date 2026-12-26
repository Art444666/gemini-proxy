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
LIMIT, WINDOW = 10, 900
PUBLIC = {"/", "/health", "/healthz"}
FAILS = []

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#0b0e14">
<title>Вход</title><style>
*{box-sizing:border-box;margin:0}
body{min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:20px;background:radial-gradient(700px circle at 50% 30%,#1a2142,#0b0e14 70%);color:#e6e9f2;font:15px system-ui,sans-serif}
form{width:min(320px,100%);display:flex;flex-direction:column;gap:14px;text-align:center}
h1{font-size:22px}
input,button{font:inherit;padding:14px;border-radius:12px;border:1px solid #232b3d;outline:0}
input{background:#141925;color:inherit;text-align:center;font-size:18px}
input:focus{border-color:#8fa6ff}
button{background:#8fa6ff;color:#0b0e14;border:0;font-weight:600;cursor:pointer}
p{color:#ff9d9d;min-height:20px}
</style></head><body><form method="post" action="/login"><h1>Gemini Chat</h1>
<input type="password" name="password" placeholder="Пароль" autocomplete="current-password" autofocus required>
<button>Войти</button><button type="button" id="fp" hidden>Войти по отпечатку</button>
<p id="msg">__MESSAGE__</p></form><script>
const enc = b => btoa(String.fromCharCode(...new Uint8Array(b))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '')
const dec = s => Uint8Array.from(atob(s.replaceAll('-', '+').replaceAll('_', '/')), c => c.charCodeAt(0))
const post = async (url, data) => { const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }); const j = await r.json(); if (!r.ok) throw new Error(j.error); return j }
const saved = JSON.parse(localStorage.getItem('passkey') || 'null')
const fp = document.getElementById('fp')
if (saved && window.PublicKeyCredential) fp.hidden = false
fp.onclick = async () => {
  try {
    const { challenge } = await post('/passkey/login/options', {})
    const c = await navigator.credentials.get({ publicKey: { challenge: dec(challenge), userVerification: 'required', allowCredentials: [{ type: 'public-key', id: dec(saved.id) }] } })
    await post('/passkey/login', { challenge, passkey: saved.passkey, credential: { id: c.id, rawId: enc(c.rawId), type: c.type, response: { clientDataJSON: enc(c.response.clientDataJSON), authenticatorData: enc(c.response.authenticatorData), signature: enc(c.response.signature) } } })
    location.replace('/chat')
  } catch (e) { document.getElementById('msg').textContent = e.name === 'NotAllowedError' ? 'Отменено' : e.message }
}
</script></body></html>"""


def start_session(response):
    expires = int(time.time()) + TTL
    response.set_cookie(COOKIE, f"{expires}.{sign(expires)}", max_age=TTL,
                        httponly=True, secure=True, samesite="strict")
    return response


def password_error(given):
    """None, если пароль верный; иначе (сообщение, статус). Общий лимит попыток."""
    now = time.time()
    FAILS[:] = [t for t in FAILS if now - t < WINDOW]
    if len(FAILS) >= LIMIT:
        return "Слишком много попыток. Подождите 15 минут", 429
    if not PASSWORD or not hmac.compare_digest(str(given).encode(), PASSWORD.encode()):
        FAILS.append(now)
        return "Неверный пароль", 401
    FAILS.clear()
    return None


async def passkey_route(request, path):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 20000:
            return JSONResponse({"error": "Слишком длинный запрос"}, 413)
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        return JSONResponse({"error": "Нужен JSON"}, 415)
    host = request.headers.get("host", "")
    try:
        data = json.loads(body or b"{}")
        if path == "/passkey/login/options":
            return JSONResponse({"challenge": passkey.new_challenge("login")})
        if path == "/passkey/login":
            passkey.login(KEY, data, host)
            return start_session(JSONResponse({"ok": True}))
        if not valid_session(request):
            return JSONResponse({"error": "Нужен вход"}, 401)
        if path == "/passkey/register/options":
            error = password_error(data.get("password", ""))
            if error:
                return JSONResponse({"error": error[0]}, error[1])
            return JSONResponse({"challenge": passkey.new_challenge("register")})
        if path == "/passkey/register":
            return JSONResponse({"passkey": passkey.register(KEY, data, host)})
    except Exception as exc:
        print("[passkey]", exc.__class__.__name__)
        return JSONResponse({"error": "Отпечаток не принят"}, 401)
    return JSONResponse({"error": "Не найдено"}, 404)


def page(message="", status=401):
    return HTMLResponse(PAGE.replace("__MESSAGE__", message), status,
                        {"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def sign(expires):
    return hmac.new(KEY, str(expires).encode(), hashlib.sha256).hexdigest()


def valid_session(request):
    expires, _, signature = request.cookies.get(COOKIE, "").partition(".")
    if not PASSWORD or not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(signature.encode(), sign(int(expires)).encode())


def valid_api_token(request):
    expected = API_TOKEN
    header = request.headers.get("authorization", "")
    given = header[7:] if header.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    return bool(expected) and hmac.compare_digest(given.strip().encode(), expected.encode())


async def login(request):
    if not PASSWORD:
        return page("На сервере не задан APP_PASSWORD", 503)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 4096:
            return page("Слишком длинный запрос", 413)
    given = parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0]
    error = password_error(given)
    if error:
        return page(*error)
    return start_session(RedirectResponse("/chat", 303))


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
        if path == "/login" and method == "POST":
            return await (await login(request))(scope, receive, send)
        if path.startswith("/passkey/") and method == "POST":
            return await (await passkey_route(request, path))(scope, receive, send)
        if path == "/touch" and method == "POST":
            response = (start_session(JSONResponse({"idle": IDLE})) if valid_session(request)
                        else JSONResponse({"error": "locked"}, 401))
            return await response(scope, receive, send)
        if path == "/logout" and method == "POST":
            response = RedirectResponse("/chat", 303)
            response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="strict")
            return await response(scope, receive, send)
        scope["app_session"] = valid_session(request)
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

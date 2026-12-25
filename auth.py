import ctypes
import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

try:  # PR_SET_DUMPABLE=0: команды песочницы не прочитают /proc/<pid>/environ и память сервера
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
except (OSError, AttributeError):
    pass

PASSWORD = os.environ.pop("APP_PASSWORD", "").strip()
API_TOKEN = os.environ.pop("PROXY_AUTH_TOKEN", "").strip()
SECRET = os.environ.pop("SESSION_SECRET", "").strip() or secrets.token_hex(32)
KEY = hmac.new(SECRET.encode(), PASSWORD.encode(), hashlib.sha256).digest()
COOKIE = "session"
TTL = 30 * 24 * 3600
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
<button>Войти</button><p>__MESSAGE__</p></form></body></html>"""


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
    now = time.time()
    FAILS[:] = [t for t in FAILS if now - t < WINDOW]
    if len(FAILS) >= LIMIT:
        return page("Слишком много попыток. Подождите 15 минут", 429)
    given = parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0]
    if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
        FAILS.append(now)
        return page("Неверный пароль")
    FAILS.clear()
    expires = int(now) + TTL
    response = RedirectResponse("/chat", 303)
    response.set_cookie(COOKIE, f"{expires}.{sign(expires)}", max_age=TTL,
                        httponly=True, secure=True, samesite="strict")
    return response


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
        if path == "/logout" and method == "POST":
            response = RedirectResponse("/chat", 303)
            response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="strict")
            return await response(scope, receive, send)
        scope["app_session"] = valid_session(request)
        if path not in PUBLIC and not scope["app_session"] and not valid_api_token(request):
            if path == "/chat":
                response = page() if PASSWORD else page("На сервере не задан APP_PASSWORD", 503)
            else:
                response = JSONResponse({"error": {"message": "Unauthorized", "type": "invalid_request_error"}}, 401)
            return await response(scope, receive, send)

        async def secure_send(message):
            if message["type"] == "http.response.start":
                extra = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"same-origin")]
                if path == "/chat":
                    extra += [(b"x-frame-options", b"DENY"), (b"cache-control", b"no-store")]
                if path.startswith("/files/"):
                    extra += [(b"content-security-policy", b"sandbox")]
                message["headers"] = list(message.get("headers", [])) + extra
            await send(message)

        await self.app(scope, receive, secure_send)

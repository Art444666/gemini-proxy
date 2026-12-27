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
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0b0e14">
<title>Вход — Gemini Chat</title>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Source+Serif+4:opsz,wght@8..60,400&display=swap">
<style>
:root{--bg:#0b0e14;--elev:#141925;--border:#232b3d;--strong:#38435e;--text:#f0f2f8;--mute:#a3a9bb;--accent:#8fa6ff;color-scheme:dark}
*{box-sizing:border-box;margin:0}
[hidden]{display:none!important}
body{min-height:100vh;min-height:100dvh;display:flex;padding:24px 16px;background:radial-gradient(90% 60% at 50% 0,color-mix(in srgb,var(--accent) 20%,transparent),transparent 70%),var(--bg);color:var(--text);font:15px/1.5 Inter,system-ui,sans-serif}
main{margin:auto;width:min(380px,100%)}
header{text-align:center;margin-bottom:24px}
header svg{width:120px;height:72px;overflow:visible;color:var(--accent)}
.ink{fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-dasharray:1;animation:ink 1.6s .2s ease-in-out both}
.quill{fill:currentColor;animation:write 1.6s .2s ease-in-out both}
@keyframes ink{from{stroke-dashoffset:1}to{stroke-dashoffset:0}}
@keyframes write{0%{transform:translate(-62px,4px) rotate(-8deg)}50%{transform:translate(-30px,-3px) rotate(6deg)}100%{transform:none}}
h1{font:400 34px/1.2 "Source Serif 4",Georgia,serif;letter-spacing:-.02em;margin-top:8px}
header p{color:var(--mute)}
.card{padding:20px;border:1px solid var(--border);border-radius:22px;background:color-mix(in srgb,var(--elev) 70%,transparent);box-shadow:0 20px 50px rgba(0,0,0,.4),inset 0 1px 0 color-mix(in srgb,var(--text) 7%,transparent)}
.tabs{display:grid;grid-template-columns:1fr 1fr;gap:4px;padding:4px;margin-bottom:18px;border-radius:14px;background:var(--bg)}
form{display:flex;flex-direction:column;gap:14px}
label{display:flex;flex-direction:column;gap:6px;color:var(--mute);font-size:13px}
input,button{font:inherit;border-radius:11px;min-height:46px}
input{width:100%;padding:10px 14px;background:var(--bg);color:var(--text);font-size:16px;border:1px solid var(--strong);transition:border-color .15s,box-shadow .15s}
input:focus{outline:0;border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 25%,transparent)}
button{border:1px solid transparent;cursor:pointer;font-weight:600}
button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button:disabled{opacity:.6;cursor:wait}
.tabs button{min-height:38px;background:none;color:var(--mute);border-radius:10px}
.tabs button[aria-pressed=true]{background:var(--elev);color:var(--text);border-color:var(--strong)}
.pass{position:relative;display:block}
.pass input{padding-right:96px}
.eye{position:absolute;right:4px;top:4px;min-height:38px;padding:0 10px;background:none;color:var(--mute);font-size:13px;font-weight:500}
.go{margin-top:4px;background:var(--accent);color:var(--bg)}
.go:hover{filter:brightness(1.08)}
#fp{width:100%;margin-top:10px;background:none;color:var(--text);border-color:var(--strong)}
#msg{margin-top:14px;padding:10px 14px;border-radius:11px;background:rgba(232,92,92,.14);border:1px solid rgba(232,92,92,.4);color:#ffb3b3;text-align:center}
#msg:empty{display:none}
@media(prefers-reduced-motion:reduce){*{animation:none!important}}
</style></head><body><main>
<header><svg viewBox="0 0 120 72" aria-hidden="true"><path class="ink" pathLength="1" d="M14 60C30 48 40 70 56 60S76 54 82 58"/><g class="quill"><path d="M112 4C86 6 72 24 76 44l-8 16 3 2 10-13c19 0 29-17 31-45z"/></g></svg>
<h1>Gemini Chat</h1><p id="sub">С возвращением</p></header>
<div class="card">
<nav class="tabs"><button type="button" data-show="in">Вход</button><button type="button" data-show="up">Регистрация</button></nav>
<form id="in" method="post" action="/login">
<label>Имя аккаунта<input name="name" autocomplete="username" maxlength="24" required autofocus></label>
<label>Пароль<span class="pass"><input type="password" name="password" autocomplete="current-password" required><button type="button" class="eye">Показать</button></span></label>
<button class="go">Войти</button></form>
<form id="up" method="post" action="/register" hidden>
<label>Имя аккаунта<input name="name" autocomplete="username" minlength="2" maxlength="24" required></label>
<label>Пароль, от 8 символов<span class="pass"><input type="password" name="password" autocomplete="new-password" minlength="8" maxlength="128" required><button type="button" class="eye">Показать</button></span></label>
<label>Код приглашения<input name="invite" autocomplete="off" required></label>
<button class="go">Создать аккаунт</button></form>
<button type="button" id="fp" hidden>Войти по отпечатку</button>
<p id="msg" role="alert">__MESSAGE__</p>
</div></main><script>
// те же тема и акцент, что выбраны в чате
try {
  const ui = JSON.parse(localStorage.getItem('ui_prefs') || '{}')
  const chat = { warm: ['#262624', '#30302e', '#3d3d3a', '#55544f'], amoled: ['#000000', '#0c0c0e', '#1f1f24', '#34343c'], forest: ['#0d1512', '#15211c', '#24362e', '#385246'] }
  const root = document.documentElement.style
  if (chat[ui.theme]) {
    ['--bg', '--elev', '--border', '--strong'].forEach((k, i) => root.setProperty(k, chat[ui.theme][i]))
    document.querySelector('meta[name=theme-color]').content = chat[ui.theme][0]
  }
  if (ui.accent) root.setProperty('--accent', ui.accent)
} catch {}
const enc = b => btoa(String.fromCharCode(...new Uint8Array(b))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '')
const dec = s => Uint8Array.from(atob(s.replaceAll('-', '+').replaceAll('_', '/')), c => c.charCodeAt(0))
const post = async (url, data) => { const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }); const j = await r.json(); if (!r.ok) throw new Error(j.error); return j }
const saved = JSON.parse(localStorage.getItem('passkey') || 'null')
const fp = document.getElementById('fp')
const canFp = saved && window.PublicKeyCredential
const show = id => {
  for (const f of ['in', 'up']) document.getElementById(f).hidden = f !== id
  for (const b of document.querySelectorAll('[data-show]')) b.setAttribute('aria-pressed', b.dataset.show === id)
  document.getElementById('sub').textContent = id === 'in' ? 'С возвращением' : 'Новый аккаунт по приглашению'
  fp.hidden = !canFp || id !== 'in'
}
for (const b of document.querySelectorAll('[data-show]')) b.onclick = () => { document.getElementById('msg').textContent = ''; show(b.dataset.show) }
for (const b of document.querySelectorAll('.eye')) b.onclick = e => {
  e.preventDefault()
  const i = b.previousElementSibling, hidden = i.type === 'password'
  i.type = hidden ? 'text' : 'password'
  b.textContent = hidden ? 'Скрыть' : 'Показать'
}
for (const f of document.forms) f.onsubmit = () => { const b = f.querySelector('.go'); b.disabled = true; b.textContent = f.id === 'in' ? 'Входим…' : 'Создаём…' }
addEventListener('pageshow', e => { if (e.persisted) location.reload() })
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

import asyncio
import base64
import ctypes
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from urllib.parse import parse_qs

import httpx
from cryptography.fernet import Fernet, InvalidToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

import accounts
import mailer
import usage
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
STABLE_SECRET = bool(SECRET)  # без SESSION_SECRET ключ подписи берётся из базы, см. load_key
SECRET = SECRET or secrets.token_hex(32)
KEY = hmac.new(SECRET.encode(), PASSWORD.encode(), hashlib.sha256).digest()
KEY_LOCK = asyncio.Lock()
COOKIE = "session"
# 0 — не блокировать после простоя: вход сохраняется на устройстве
IDLE = max(0, int(os.getenv("LOCK_MINUTES", "") or 0)) * 60
DAYS = max(1, int(os.getenv("SESSION_DAYS", "") or 30))
TTL = IDLE + 90 if IDLE else DAYS * 86400  # клиент продлевает сессию не чаще раза в минуту
LIMIT, WINDOW = 10, 900
# только для незнакомых устройств: потолок на случай подбора с множества адресов
ACCOUNT_LIMIT, INVITE_LIMIT, TOTAL_LIMIT = 100, 200, 1000
ON_RENDER = bool(os.getenv("RENDER"))
DEVICE_AGE = 365 * 86400
PUBLIC = {"/", "/health", "/healthz"}
FAILS = {}  # (кто, что проверяет) -> время неудачных попыток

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
header svg{width:128px;height:128px;overflow:visible;filter:drop-shadow(0 6px 18px color-mix(in srgb,var(--accent) 35%,transparent))}
.quill{transform-origin:60px 60px;animation:float 7s ease-in-out infinite}
.quill path{fill:none;stroke:url(#g);stroke-linecap:round}
.barbs path{stroke-width:1.15;animation:shine 4.2s ease-in-out infinite;animation-delay:calc(var(--i)*55ms)}
.down path{stroke-width:.7;opacity:.55}
.quill .spine{stroke:color-mix(in srgb,var(--accent) 35%,#fff);stroke-width:1.5}
.s1{stop-color:color-mix(in srgb,var(--accent) 55%,var(--bg))}.s2{stop-color:var(--accent)}.s3{stop-color:color-mix(in srgb,var(--accent) 30%,#fff)}
@keyframes float{0%,100%{transform:translateY(3px) rotate(-3deg)}50%{transform:translateY(-5px) rotate(4deg)}}
@keyframes shine{0%,35%,100%{opacity:.62}18%{opacity:1}}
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
<header><svg viewBox="0 0 120 120" aria-hidden="true"><defs><linearGradient id="g" gradientUnits="userSpaceOnUse" x1="40" y1="110" x2="80" y2="6"><stop offset="0" class="s1"/><stop offset=".55" class="s2"/><stop offset="1" class="s3"/></defs><g class="quill"><g transform="rotate(28 60 60)"><g class="barbs"><path style="--i:0" d="M58.3 91.0Q52.9 89.6 49.6 84.2"/><path style="--i:1" d="M58.1 88.7Q51.5 86.9 47.6 80.2"/><path style="--i:2" d="M57.9 86.4Q49.7 84.0 44.9 75.6"/><path style="--i:3" d="M57.8 84.1Q49.4 81.5 44.5 72.7"/><path style="--i:4" d="M57.7 81.7Q47.9 78.6 42.4 68.3"/><path style="--i:5" d="M57.6 79.4Q47.5 76.0 41.8 65.1"/><path style="--i:6" d="M57.5 77.1Q47.4 73.5 41.8 62.4"/><path style="--i:7" d="M57.5 74.7Q46.2 70.6 40.2 58.1"/><path style="--i:8" d="M57.6 72.4Q46.7 68.2 41.0 56.1"/><path style="--i:9" d="M57.6 70.0Q45.8 65.3 39.8 52.0"/><path style="--i:10" d="M57.7 67.7Q46.4 62.9 40.7 50.0"/><path style="--i:11" d="M57.8 65.3Q46.4 60.3 40.8 47.1"/><path style="--i:12" d="M58.0 62.9Q45.9 57.5 40.1 43.4"/><path style="--i:13" d="M58.2 60.5Q45.3 54.6 39.4 39.5"/><path style="--i:14" d="M58.4 58.2Q46.9 52.6 41.7 38.9"/><path style="--i:15" d="M58.6 55.8Q47.1 50.0 42.0 36.1"/><path style="--i:16" d="M58.9 53.4Q46.8 47.2 41.7 32.5"/><path style="--i:17" d="M59.2 51.0Q46.8 44.4 41.8 29.1"/><path style="--i:18" d="M59.6 48.6Q48.1 42.3 43.5 28.0"/><path style="--i:21" d="M60.8 41.4Q50.7 35.3 47.1 22.3"/><path style="--i:22" d="M61.3 38.9Q50.7 32.5 47.1 18.8"/><path style="--i:23" d="M61.8 36.5Q53.0 31.0 50.1 19.5"/><path style="--i:24" d="M62.3 34.1Q53.0 28.0 50.0 15.6"/><path style="--i:25" d="M62.9 31.7Q54.8 26.3 52.4 15.4"/><path style="--i:26" d="M63.5 29.2Q56.1 24.2 54.0 14.2"/><path style="--i:27" d="M64.1 26.8Q57.3 22.0 55.5 12.7"/><path style="--i:28" d="M64.8 24.3Q58.4 19.8 56.8 11.0"/><path style="--i:29" d="M65.5 21.9Q59.4 17.4 57.9 8.8"/><path style="--i:30" d="M66.2 19.4Q61.3 15.7 60.1 8.7"/><path style="--i:31" d="M67.0 16.9Q62.5 13.5 61.6 7.1"/><path style="--i:32" d="M67.8 14.5Q64.1 11.6 63.4 6.3"/><path style="--i:33" d="M68.6 12.0Q65.9 9.9 65.4 6.0"/><path style="--i:0" d="M58.3 91.0Q64.4 88.1 67.1 80.9"/><path style="--i:1" d="M58.1 88.7Q65.3 85.4 68.7 76.9"/><path style="--i:2" d="M57.9 86.4Q66.4 82.6 70.5 72.8"/><path style="--i:3" d="M57.8 84.1Q67.6 79.9 72.4 68.7"/><path style="--i:4" d="M57.7 81.7Q69.2 77.0 75.0 63.9"/><path style="--i:5" d="M57.6 79.4Q69.6 74.7 75.8 61.3"/><path style="--i:6" d="M57.5 77.1Q70.1 72.3 76.7 58.5"/><path style="--i:7" d="M57.5 74.7Q71.3 69.8 78.7 54.8"/><path style="--i:8" d="M57.6 72.4Q71.6 67.5 79.3 52.4"/><path style="--i:9" d="M57.6 70.0Q71.8 65.3 79.8 50.2"/><path style="--i:10" d="M57.7 67.7Q73.3 62.7 82.3 46.2"/><path style="--i:12" d="M58.0 62.9Q73.9 58.3 83.5 41.9"/><path style="--i:13" d="M58.2 60.5Q73.2 56.4 82.4 41.1"/><path style="--i:14" d="M58.4 58.2Q74.2 54.1 84.1 38.1"/><path style="--i:15" d="M58.6 55.8Q74.4 51.9 84.4 36.3"/><path style="--i:16" d="M58.9 53.4Q75.4 49.6 86.0 33.4"/><path style="--i:17" d="M59.2 51.0Q75.2 47.5 85.7 32.0"/><path style="--i:18" d="M59.6 48.6Q74.3 45.6 84.2 31.4"/><path style="--i:19" d="M59.9 46.2Q75.9 43.1 86.8 27.9"/><path style="--i:20" d="M60.4 43.8Q74.1 41.3 83.6 28.4"/><path style="--i:21" d="M60.8 41.4Q74.8 39.1 84.6 26.0"/><path style="--i:22" d="M61.3 38.9Q75.5 36.8 85.5 23.7"/><path style="--i:23" d="M61.8 36.5Q74.3 34.8 83.2 23.4"/><path style="--i:24" d="M62.3 34.1Q74.8 32.5 84.0 21.2"/><path style="--i:25" d="M62.9 31.7Q74.0 30.4 82.2 20.5"/><path style="--i:26" d="M63.5 29.2Q74.9 28.0 83.5 18.0"/><path style="--i:27" d="M64.1 26.8Q74.9 25.8 83.1 16.4"/><path style="--i:28" d="M64.8 24.3Q74.4 23.6 81.8 15.3"/><path style="--i:29" d="M65.5 21.9Q74.6 21.2 81.6 13.5"/><path style="--i:30" d="M66.2 19.4Q73.7 19.0 79.5 12.7"/><path style="--i:31" d="M67.0 16.9Q73.7 16.6 79.1 11.0"/><path style="--i:32" d="M67.8 14.5Q73.2 14.3 77.6 9.8"/><path style="--i:33" d="M68.6 12.0Q72.7 11.9 76.0 8.6"/></g><g class="down"><path d="M58.4 92.0q-9 -1 -13 -6"/><path d="M58.2 90.1q9 -1 13 -9"/><path d="M58.7 94.8q-9 -1 -13 2"/><path d="M58.6 93.8q9 -1 13 0"/></g><path class="spine" d="M62.0 117.0Q60 111 60.0 104.0Q52.0 58.0 70.0 8.0"/></g></g></svg>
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
<label>Код приглашения, если есть<input name="invite" autocomplete="off"></label>
<label>Почта, если кода нет<input type="email" name="email" autocomplete="email" maxlength="254" required></label>
<button class="go">Создать аккаунт</button></form>
<form id="code" method="post" action="/register/verify" hidden>
<input type="hidden" name="token" value="__TOKEN__">
<label>Код из письма, 6 цифр<input name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]{6,7}" maxlength="7" required></label>
<button class="go">Подтвердить</button></form>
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
// раз открыт вход, прежние отметки блокировки не нужны
try { localStorage.removeItem('last-active'); localStorage.removeItem('logout-pending') } catch {}
// отпечаток у каждого аккаунта свой; 'passkey' — запись прежней версии
let saved = []
try { saved = [...Object.values(JSON.parse(localStorage.getItem('passkeys') || '{}')), JSON.parse(localStorage.getItem('passkey') || 'null')].filter(Boolean) } catch {}
const fp = document.getElementById('fp')
const canFp = saved.length && window.PublicKeyCredential
const show = id => {
  for (const f of ['in', 'up', 'code']) document.getElementById(f).hidden = f !== id
  for (const b of document.querySelectorAll('[data-show]')) b.setAttribute('aria-pressed', b.dataset.show === (id === 'code' ? 'up' : id))
  document.getElementById('sub').textContent = { in: 'С возвращением', up: 'Новый аккаунт', code: 'Подтвердите почту' }[id]
  fp.hidden = !canFp || id !== 'in'
}
for (const b of document.querySelectorAll('[data-show]')) b.onclick = () => { document.getElementById('msg').textContent = ''; show(b.dataset.show) }
for (const b of document.querySelectorAll('.eye')) b.onclick = e => {
  e.preventDefault()
  const i = b.previousElementSibling, hidden = i.type === 'password'
  i.type = hidden ? 'text' : 'password'
  b.textContent = hidden ? 'Скрыть' : 'Показать'
}
for (const f of document.forms) f.onsubmit = () => { const b = f.querySelector('.go'); b.disabled = true; b.textContent = { in: 'Входим…', up: 'Отправляем…', code: 'Проверяем…' }[f.id] }
addEventListener('pageshow', e => { if (e.persisted) location.reload() })
// с кодом приглашения почта не нужна
const up = document.getElementById('up')
const needMail = () => {
  const mail = up.elements.email, off = !!up.elements.invite.value.trim()
  mail.required = !off
  mail.disabled = off
  mail.closest('label').hidden = off
}
up.elements.invite.oninput = needMail
needMail()
show('__MODE__')
const invite = new URLSearchParams(location.hash.slice(1)).get('invite')
if (invite && '__MODE__' !== 'code') {
  up.elements.invite.value = invite
  needMail()
  up.elements.invite.closest('label').hidden = true
  up.action = '/register' + location.hash  // код не теряется, если имя занято
  show('up')
}
fp.onclick = async () => {
  // при нескольких отпечатках аккаунт выбирается по имени в поле входа
  const field = document.querySelector('#in [name=name]'), typed = field.value.trim().toLowerCase()
  let list = saved
  if (typed) {
    list = saved.filter(s => s.name?.toLowerCase() === typed)
    if (!list.length) list = saved.filter(s => !s.name)
  }
  const ask = !typed && saved.length > 1 ? 'Впишите имя аккаунта и нажмите ещё раз' : !list.length ? 'Для этого аккаунта отпечаток не добавлен' : ''
  if (ask) { document.getElementById('msg').textContent = ask; field.focus(); return }
  try {
    const { challenge } = await post('/passkey/login/options', {})
    const c = await navigator.credentials.get({ publicKey: { challenge: dec(challenge), userVerification: 'required', allowCredentials: list.map(s => ({ type: 'public-key', id: dec(s.id) })) } })
    await post('/passkey/login', { challenge, passkey: list.find(s => s.id === c.id).passkey, credential: { id: c.id, rawId: enc(c.rawId), type: c.type, response: { clientDataJSON: enc(c.response.clientDataJSON), authenticatorData: enc(c.response.authenticatorData), signature: enc(c.response.signature) } } })
    location.replace('/chat')
  } catch (e) { document.getElementById('msg').textContent = e.name === 'NotAllowedError' ? 'Отменено' : e.message }
}
</script></body></html>"""


def sign(text):
    return hmac.new(KEY, str(text).encode(), hashlib.sha256).hexdigest()


async def load_key():
    """Ключ подписи, переживающий перезапуск: случайное число, зашифрованное в базе.
    Ошибка базы — 503, а не новый ключ: иначе клиент счёл бы вход недействительным и стёр cookie."""
    global KEY, STABLE_SECRET
    if STABLE_SECRET or not PASSWORD:
        return
    async with KEY_LOCK:
        # Double-checked locking pattern
        if STABLE_SECRET:
            return
        import sync_store  # здесь, а не сверху: sync_store сам импортирует auth
        cipher = Fernet(base64.urlsafe_b64encode(SEAL_KEY))
        try:
            if sync_store.TOKEN:
                seed = await _database_seed(sync_store, cipher)
            elif accounts.FILE is not None:
                seed = _file_seed(accounts.FILE.with_name("session.key"), cipher)
            else:
                return  # без базы и аккаунты не переживают перезапуск
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            print(f"[auth] ключ входа не прочитан: {exc.__class__.__name__}", flush=True)
            raise accounts.AccountError("База недоступна, попробуйте позже", 503)
        KEY = hmac.new(seed, PASSWORD.encode(), hashlib.sha256).digest()
        STABLE_SECRET = True


def _open_seed(cipher, data: bytes):
    try:
        return cipher.decrypt(data)
    except InvalidToken:  # сменили APP_PASSWORD: создаём новый, все входят заново
        return None


def _file_seed(path, cipher) -> bytes:
    if path.exists() and (seed := _open_seed(cipher, path.read_bytes())):
        return seed
    seed = secrets.token_bytes(32)
    path.write_bytes(cipher.encrypt(seed))
    return seed


async def _database_seed(sync_store, cipher) -> bytes:
    url = f"{sync_store.API}/repos/{sync_store.REPO}/contents/session.key"
    headers = {"Authorization": f"Bearer {sync_store.TOKEN}", "Accept": "application/vnd.github+json"}
    async with httpx.AsyncClient(headers=headers, timeout=30) as client:
        for _ in range(3):
            response = await client.get(url)
            body = {"message": "session key"}
            if response.status_code != 404:
                response.raise_for_status()
                info = response.json()
                seed = _open_seed(cipher, base64.b64decode(info["content"]))
                if seed:
                    return seed
                body["sha"] = info["sha"]
            seed = secrets.token_bytes(32)
            body["content"] = base64.b64encode(cipher.encrypt(seed)).decode()
            response = await client.put(url, json=body)
            if response.status_code not in (409, 422):  # иначе ключ создал другой экземпляр
                response.raise_for_status()
                return seed
    raise ValueError("session.key")


def start_session(response, uid):
    body = f"{uid}.{accounts.USERS[uid]['ver']}.{int(time.time()) + TTL}"
    response.set_cookie(COOKIE, f"{body}.{sign(body)}", max_age=TTL,
                        httponly=True, secure=True, samesite="lax")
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


def client_ip(request) -> str:
    """CF-Connecting-IP ставит Cloudflare перед Render и чужой не пропускает.
    X-Forwarded-For не берём: его начало пишет сам клиент."""
    peer = request.client.host if request.client else ""
    if ON_RENDER or peer in ("127.0.0.1", "::1"):  # локальный прокси: туннель cloudflared
        peer = request.headers.get("cf-connecting-ip", "").strip() or peer
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return peer or "?"
    if address.version == 6 and address.ipv4_mapped is None:
        return str(ipaddress.ip_network(f"{peer}/64", strict=False))  # у одного устройства вся /64
    return str(address)


def device_sign(uid: str, rand: str) -> str:
    return sign(f"device.{uid}.{accounts.USERS[uid]['ver']}.{rand}")


def known_device(request, uid):
    """Метка устройства, с которого в этот аккаунт уже входили, или None."""
    if uid not in accounts.USERS:
        return None
    rand, _, signature = request.cookies.get(f"device_{uid}", "").partition(".")
    return rand if hmac.compare_digest(signature.encode(), device_sign(uid, rand).encode()) else None


def trust_device(response, uid):
    rand = secrets.token_hex(12)
    response.set_cookie(f"device_{uid}", f"{rand}.{device_sign(uid, rand)}", max_age=DEVICE_AGE,
                        httponly=True, secure=True, samesite="lax")
    return response


def take_attempt(key, shared=()) -> bool:
    """Попытка засчитывается до проверки, чтобы параллельные запросы не обошли лимит."""
    now = time.time()
    for name in list(FAILS):
        FAILS[name] = [t for t in FAILS[name] if now - t < WINDOW]
        if not FAILS[name]:
            del FAILS[name]
    limits = ((key, LIMIT), *shared)
    if any(len(FAILS.get(name, ())) >= limit for name, limit in limits):
        return False
    for name, _ in limits:
        FAILS.setdefault(name, []).append(now)
    return True


def succeeded(key, shared=()):
    FAILS.pop(key, None)
    for name, _ in shared:  # верный пароль не расходует общий потолок
        if FAILS.get(name):
            FAILS[name].pop()


TOO_MANY = ("Слишком много попыток с этого устройства. Подождите 15 минут", 429)


async def password_error(request, uid, given):
    """None, если пароль аккаунта верный; иначе (сообщение, статус)."""
    account = uid or "?"
    device = known_device(request, uid)
    if device:  # своё устройство не зависит от чужих попыток
        key, shared = ("device", device, account), ()
    else:
        key = ("ip", client_ip(request), account)
        shared = ((("account", account), ACCOUNT_LIMIT), ("all", TOTAL_LIMIT))
    if not take_attempt(key, shared):
        return TOO_MANY
    if not await asyncio.to_thread(accounts.matches, uid, accounts.USERS.get(uid), str(given), PASSWORD):
        return "Неверное имя или пароль", 401
    succeeded(key, shared)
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
            return trust_device(start_session(JSONResponse({"ok": True}), uid), uid)
        uid = await session_user(request)
        if not uid:
            return JSONResponse({"error": "Нужен вход"}, 401)
        if path == "/passkey/register/options":
            error = await password_error(request, uid, data.get("password", ""))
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


# пароль админки: ADMIN_PASSWORD из окружения, иначе стандартный (в коде только хэш)
ADMIN_HASH = os.environ.pop("ADMIN_PASSWORD", "").strip()
ADMIN_HASH = accounts.hash_password(ADMIN_HASH) if ADMIN_HASH else '1030564807d5a7077cf40ab7e3cfc8e8:f01f1855020c9b1a199d2d9ba18a86187ba962c1372ec9bf80f4019a78c334cb'


async def admin_denied(request, uid):
    if uid != accounts.OWNER:
        return JSONResponse({"error": "Только для владельца"}, 403)
    given = request.headers.get("x-admin-password", "")
    key = ("admin", client_ip(request))
    if not given or not take_attempt(key):
        return JSONResponse({"error": "Введите пароль админки" if not given else "Слишком много попыток, подождите"}, 403)
    salt = bytes.fromhex(ADMIN_HASH.partition(":")[0])
    if await asyncio.to_thread(accounts.hash_password, given, salt) != ADMIN_HASH:
        return JSONResponse({"error": "Неверный пароль админки"}, 403)
    succeeded(key)


async def account_route(request, path):
    try:
        uid = await session_user(request)
        if not uid:
            return JSONResponse({"error": "Нужен вход"}, 401)
        if path in ("/account/stats", "/account/admin") and request.method == "GET":
            await usage.load()
            if path == "/account/stats":
                return JSONResponse(usage.stats(uid), headers={"Cache-Control": "no-store"})
            denied = await admin_denied(request, uid)
            if denied:
                return denied
            return JSONResponse({"users": usage.admin_list()}, headers={"Cache-Control": "no-store"})
        if path == "/account" and request.method == "GET":
            info = {"id": uid, "name": accounts.USERS[uid]["name"], "owner": uid == accounts.OWNER,
                    "badge": usage.badge(uid),
                    "blocked": bool(accounts.USERS[uid].get("blocked")),
                    "notice": bool(accounts.USERS[uid].get("notice")),
                    "messages": accounts.USERS[uid].get("messages", []),
                    "sandbox": bool(uid == accounts.OWNER or accounts.USERS[uid].get("sandbox_enabled", True)),
                    # ключ шифрования чатов этого аккаунта: выводится из секретов сервера, в базе его нет
                    "key": base64.b64encode(hmac.new(SEAL_KEY, b"chats:" + uid.encode(), hashlib.sha256).digest()).decode(), "limit": usage.limit_of(uid)}
            if info["owner"]:
                info["invite"] = invite_code()
                info["users"] = [u["name"] for u in accounts.USERS.values()]
            return JSONResponse(info, headers={"Cache-Control": "no-store"})
        if request.method != "POST":
            return JSONResponse({"error": "Не найдено"}, 404)
        data = await read_json(request)
        if request.headers.get("x-account") != uid:
            return JSONResponse({"error": "Аккаунт сменился, обновите страницу"}, 409)
        if path == "/account/admin":
            denied = await admin_denied(request, uid)
            if denied:
                return denied
            await usage.load()
            await usage.admin_change(data)
            return JSONResponse({"ok": True})
        if path == "/account/seen":
            await accounts.change(lambda users: users[uid].pop("notice", None))
            return JSONResponse({"ok": True})
        if path == "/account/seen_message":
            seen = str(data.get("id", ""))

            def forget(users):
                users[uid]["messages"] = [m for m in users[uid].get("messages", []) if m["id"] != seen]

            await accounts.change(forget)
            return JSONResponse({"ok": True})
        if path == "/account/rename":
            return JSONResponse({"name": await accounts.rename(uid, str(data.get("name", "")))})
        if path == "/account/password":
            error = await password_error(request, uid, data.get("old", ""))
            if error:  # не 401: сессия жива, неверен только старый пароль
                return JSONResponse({"error": "Старый пароль неверен" if error[1] == 401 else error[0]},
                                    403 if error[1] == 401 else error[1])
            await accounts.set_password(uid, str(data.get("new", "")))
            return trust_device(start_session(JSONResponse({"ok": True}), uid), uid)
    except accounts.AccountError as exc:
        return JSONResponse({"error": exc.message}, exc.status)
    return JSONResponse({"error": "Не найдено"}, 404)


def page(message="", status=401, mode="in", token=""):
    html = PAGE.replace("__MESSAGE__", message).replace("__MODE__", mode).replace("__TOKEN__", token)
    return HTMLResponse(html, status,
                        {"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def valid_api_token(request):
    expected = API_TOKEN
    header = request.headers.get("authorization", "")
    given = header[7:] if header.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    return bool(expected) and hmac.compare_digest(given.strip().encode(), expected.encode())


PENDING = {}  # токен -> заявка на регистрацию по почте; в базу попадает только после кода
CODE_TTL, CODE_TRIES = accounts.VERIFICATION_CODE_TTL, 5
MAIL_PER_ADDRESS, MAIL_PER_WINDOW, MAIL_PER_DAY = 3, 30, 90  # у Apps Script около 100 писем в сутки
MAILED = []  # время отправленных писем за сутки


def prune_pending():
    now = time.time()
    for token in [t for t, p in PENDING.items() if p["expires"] < now]:
        del PENDING[token]
    MAILED[:] = [t for t in MAILED if now - t < 86400]


async def request_code(request, name, password, email):
    """Шаг 1 без приглашения: проверяет данные и шлёт код на почту."""
    if not mailer.configured():
        return page("Регистрация по почте не настроена. Попросите ссылку-приглашение", 503, "up")
    if not take_attempt(("signup", client_ip(request))):
        return page(*TOO_MANY, "up")
    await accounts.load(force=True)
    name = accounts.check_name(name, accounts.USERS)
    accounts.check_password(password)
    if not email:
        raise accounts.AccountError("Укажите почту или код приглашения")
    email = accounts.check_email(email, accounts.USERS)
    hashed = await asyncio.to_thread(accounts.hash_password, password)
    prune_pending()
    limits = ((("mail-to", email), MAIL_PER_ADDRESS), ("mail-all", MAIL_PER_WINDOW))
    if len(MAILED) >= MAIL_PER_DAY or not take_attempt(("mail", client_ip(request)), limits):
        return page("Слишком много писем. Попробуйте позже", 429, "up")
    MAILED.append(time.time())
    code, token = f"{secrets.randbelow(1000000):06d}", secrets.token_hex(16)
    if not await mailer.send(email, "Код подтверждения Gemini Chat",
                             f"Ваш код: {code}\nОн действует {CODE_TTL // 60} минут.\n"
                             "Если вы не регистрировались, ничего делать не нужно."):
        return page("Не удалось отправить письмо. Попробуйте позже", 502, "up")
    for old in [t for t, p in PENDING.items() if p["email"] == email]:  # действует только последний код
        del PENDING[old]
    PENDING[token] = {"name": name, "hashed": hashed, "email": email, "code": code,
                      "expires": time.time() + CODE_TTL, "tries": 0}
    return page("Код отправлен на почту. Проверьте и папку «Спам»", 200, "code", token)


async def confirm_code(request):
    """Шаг 2: верный код создаёт аккаунт без привилегий и сразу впускает."""
    body = await read_body(request, 4096)
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
    token, code = form.get("token", ""), form.get("code", "").replace(" ", "")
    prune_pending()
    entry = PENDING.get(token)
    if not entry:
        return page("Код истёк. Заполните регистрацию заново", 400, "up")
    entry["tries"] += 1
    if not hmac.compare_digest(code.encode(), entry["code"].encode()):
        if entry["tries"] >= CODE_TRIES:
            del PENDING[token]
            return page("Слишком много неверных кодов. Заполните регистрацию заново", 429, "up")
        return page("Неверный код", 403, "code", token)
    del PENDING[token]  # до записи в базу: двойное нажатие не создаст два аккаунта
    try:
        uid = await accounts.register(entry["name"], email=entry["email"], hashed=entry["hashed"])
    except accounts.AccountError as exc:
        if exc.status != 503:  # имя или почту успели занять
            return page(exc.message, exc.status, "up")
        PENDING[token] = entry  # база недоступна: код ещё пригодится
        return page(exc.message, exc.status, "code", token)
    return trust_device(start_session(RedirectResponse("/chat", 303), uid), uid)


async def sign_in(request, register=False):
    mode = "up" if register else "in"
    if not PASSWORD:
        return page("На сервере не задан APP_PASSWORD", 503)
    try:
        body = await read_body(request, 4096)
        form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        name, password = form.get("name", ""), form.get("password", "")
        if register and not form.get("invite", "").strip():
            return await request_code(request, name, password, form.get("email", ""))
        if register:
            key, shared = ("invite", client_ip(request)), (("invite-all", INVITE_LIMIT),)
            if not take_attempt(key, shared):
                return page(*TOO_MANY, mode)
            if not hmac.compare_digest(form.get("invite", "").strip().encode(), invite_code().encode()):
                return page("Неверный код приглашения", 403, mode)
            await accounts.load()
            uid = await accounts.register(name, password)
            succeeded(key, shared)
        else:
            await accounts.load()
            if not accounts.find(name):
                await accounts.load(force=True)
            uid = accounts.find(name)
            error = await password_error(request, uid, password)
            if error:
                return page(*error)
    except accounts.AccountError as exc:
        return page(exc.message, exc.status, mode)
    return trust_device(start_session(RedirectResponse("/chat", 303), uid), uid)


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
        if path not in ("/health", "/healthz"):
            try:
                await load_key()
            except accounts.AccountError as exc:
                failed = (page(exc.message, exc.status) if path in ("/chat", "/login", "/register", "/register/verify")
                          else JSONResponse({"error": exc.message}, exc.status))
                return await failed(scope, receive, send)
        # чужой сайт не должен входить за пользователя в свой аккаунт или разлогинивать его
        if (method == "POST" and path in ("/login", "/register", "/register/verify", "/logout")
                and request.headers.get("sec-fetch-site") == "cross-site"):
            return await JSONResponse({"error": "Запрос с другого сайта отклонён"}, 403)(scope, receive, send)
        if path in ("/login", "/register") and method == "POST":
            return await (await sign_in(request, path == "/register"))(scope, receive, send)
        if path == "/register/verify" and method == "POST":
            try:
                response = await confirm_code(request)
            except accounts.AccountError as exc:
                response = page(exc.message, exc.status, "up")
            return await response(scope, receive, send)
        if path == "/register" and method == "GET":  # ссылка-приглашение: код в #, в логи не попадает
            return await page(status=200, mode="up")(scope, receive, send)
        if path == "/account" or path.startswith("/account/"):
            return await (await account_route(request, path))(scope, receive, send)
        if path.startswith("/passkey/") and method == "POST":
            return await (await passkey_route(request, path))(scope, receive, send)
        if path == "/touch" and method == "POST":
            try:
                uid = await session_user(request)
                response = (start_session(JSONResponse({"idle": IDLE, "account": uid}), uid) if uid
                            else JSONResponse({"error": "locked"}, 401))
                if uid and not known_device(request, uid):  # вошли раньше: запоминаем устройство
                    trust_device(response, uid)
            except accounts.AccountError as exc:
                response = JSONResponse({"error": exc.message}, exc.status)
            return await response(scope, receive, send)
        if path == "/logout" and method == "POST":
            response = RedirectResponse("/chat", 303)
            response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="lax")
            return await response(scope, receive, send)
        try:
            if path in ("/health", "/healthz") and request.cookies.get(COOKIE):
                await load_key()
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
                              (b"x-frame-options", b"DENY"), (b"cache-control", b"private, no-cache")]
                if path.startswith("/files/"):
                    extra += [(b"content-security-policy", b"sandbox")]
                message["headers"] = list(message.get("headers", [])) + extra
            await send(message)

        await self.app(scope, receive, secure_send)
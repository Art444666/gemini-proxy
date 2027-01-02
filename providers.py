"""Агрегаторы с OpenAI-совместимым API из переменных окружения.

AGG_<ИМЯ>_URL     базовый адрес, например https://openrouter.ai/api/v1
AGG_<ИМЯ>_KEY     ключ или несколько через запятую
AGG_<ИМЯ>_MODELS  (необязательно) список моделей через запятую; иначе берётся из <URL>/models
Модели называются <имя>/<модель>.
"""
import asyncio
import time
import os
import re

import httpx

import effort as effort_levels
import session_cache

TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=300.0, pool=30.0)
NEXT_KEY = {401, 402, 403, 429}
PATTERN = re.compile(r"AGG_([A-Z0-9_]+?)_(URL|KEY|MODELS)")


def _split(raw: str) -> list:
    return [x for x in re.split(r"[,;\s]+", raw or "") if x]


def load() -> dict:
    """Читает и убирает переменные из окружения, чтобы их не увидела песочница."""
    raw = {}
    for env in list(os.environ):
        match = PATTERN.fullmatch(env)
        if match:
            raw.setdefault(match[1].lower(), {})[match[2]] = os.environ.pop(env).strip()
    found = {}
    for name, conf in raw.items():
        url = conf.get("URL", "").rstrip("/").removesuffix("/chat/completions")
        keys = _split(conf.get("KEY", ""))
        if not url.startswith(("https://", "http://")) or not keys:
            print(f"[providers] {name}: нужны AGG_{name.upper()}_URL (с https://) и AGG_{name.upper()}_KEY")
            continue
        # google/ и gemini/ заняты прямым подключением к Google
        if name in ("google", "gemini", "models"):
            print(f"[providers] имя {name} занято, выберите другое")
            continue
        found[name] = {"name": name, "url": url, "keys": keys, "models": _split(conf.get("MODELS", ""))}
    return found


PROVIDERS = load()
LEVELS = {}  # "имя/модель" -> уровни размышлений, которые сообщил сам агрегатор
LOADED = set()  # агрегаторы, чей /models уже прочитан
LAST = {}  # имя -> последний удачно полученный список моделей


def parse_levels(info: dict) -> list:
    """Уровни из записи /models (формат OpenRouter: reasoning.supported_efforts)."""
    reasoning = info.get("reasoning")
    if not isinstance(reasoning, dict):
        return []
    found = reasoning.get("supported_efforts", effort_levels.BASE)
    if found is None:  # ограничений нет: принимаются все уровни
        found = effort_levels.ORDER[1:]
    if not isinstance(found, list):
        return []
    found = {"disabled" if x == "none" else x for x in found if isinstance(x, str)}
    if reasoning.get("mandatory"):
        found.discard("disabled")
    elif found and reasoning.get("mandatory") is False:
        found.add("disabled")
    return [x for x in effort_levels.ORDER if x in found]


def resolve(model: str):
    """'имя/модель' -> (настройки, модель) или None, если это не агрегатор."""
    name, _, rest = str(model or "").partition("/")
    provider = PROVIDERS.get(name.lower())
    return (provider, rest) if provider and rest else None


def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


async def pick_effort(provider: dict, model: str, effort):
    """Значение reasoning_effort для агрегатора. None: поле не отправлять."""
    if not effort:
        return None
    name = provider["name"]
    if name not in LOADED:  # после перезапуска список моделей мог ещё не читаться
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            await _fetch_models(client, name, provider)
    levels = LEVELS.get(f"{name}/{model}") or []
    if effort == "ultra":
        level = levels[-1] if levels else None
    else:
        level = effort_levels.clamp(effort, levels)
    return "none" if level == "disabled" else level


def payload(body: dict, model: str, stream: bool, url: str = "", session: str = "", effort=None) -> dict:
    """Убирает поля, которые понимают только Google и наш сайт: строгие API на них отвечают 400."""
    out = {k: v for k, v in body.items() if k not in ("reasoning_effort", "stream_id")}
    out["model"], out["stream"] = model, stream
    if effort:
        out["reasoning_effort"] = effort
    messages = []
    for message in out.get("messages") or []:
        if isinstance(message, dict) and message.get("tool_calls"):
            message = {**message, "tool_calls": [
                {k: v for k, v in call.items() if k != "extra_content"} for call in message["tool_calls"]]}
        messages.append(message)
    out["messages"] = messages
    out.update(session_cache.hints(url, model, session))
    return out


def _error(status: int, text: str) -> str:
    return f"{status}: {' '.join(text.split())[:300]}"


async def complete(provider: dict, body: dict, model: str, session: str = ""):
    """Ответ без потока: (status, content, content_type)."""
    status, content = 502, b'{"error":{"message":"no response"}}'
    effort = await pick_effort(provider, model, body.get("reasoning_effort"))
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for key in session_cache.order(session, provider["keys"]):
            try:
                resp = await client.post(f"{provider['url']}/chat/completions",
                                         json=payload(body, model, False, provider["url"], session, effort),
                                         headers=_headers(key))
            except httpx.HTTPError as exc:
                return 502, f'{{"error":{{"message":"{exc.__class__.__name__}"}}}}'.encode(), "application/json"
            status, content = resp.status_code, resp.content
            if status not in NEXT_KEY:
                if status < 300:
                    session_cache.remember(session, key)
                break
    return status, content, "application/json"


async def stream(st: dict, provider: dict, body: dict, model: str, append_sse, emit_error):
    """Пересылает SSE агрегатора в буфер потока. Следующий ключ пробуется только до начала ответа."""
    last = "нет ответа"
    session = st.get("session", "")
    try:
        effort = await pick_effort(provider, model, body.get("reasoning_effort"))
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            for key in session_cache.order(session, provider["keys"]):
                async with client.stream("POST", f"{provider['url']}/chat/completions",
                                         json=payload(body, model, True, provider["url"], session, effort),
                                         headers=_headers(key)) as resp:
                    if resp.status_code >= 300:
                        last = _error(resp.status_code, (await resp.aread()).decode("utf-8", "ignore"))
                        if resp.status_code in NEXT_KEY:
                            continue
                        break
                    session_cache.remember(session, key)
                    async for line in resp.aiter_lines():
                        if st.get("cancelled"):
                            return
                        if line.startswith("data:"):  # служебные комментарии пропускаем
                            append_sse(st, line + "\n\n")
                    return
        emit_error(st, last)
    except asyncio.CancelledError:
        st["cancelled"] = True
    except Exception as exc:
        emit_error(st, f"Stream error: {exc.__class__.__name__}")
    finally:
        if st.get("managed"):  # поток закрывает тот, кто повторяет запрос
            return
        if not st.get("saw_done"):
            append_sse(st, "data: [DONE]\n\n")
        st["done"] = True
        st["event"].set()


MODELS_TTL = 600
MODELS_CACHE = {}  # только удачные ответы


async def _fetch_models(client, name: str, provider: dict, fresh: bool = False) -> list:
    """Модели агрегатора; заодно запоминает их уровни размышлений."""
    ids = provider["models"]
    key = (name, provider["url"], provider["keys"][0], tuple(ids or ()))
    hit = MODELS_CACHE.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < MODELS_TTL:
        return hit[1]
    ok = False
    try:
        resp = await client.get(f"{provider['url']}/models", headers=_headers(provider["keys"][0]))
        resp.raise_for_status()
        data = [m for m in resp.json()["data"] if isinstance(m, dict) and m.get("id")]
        for m in data:
            LEVELS[f"{name}/{m['id']}"] = parse_levels(m)
        LOADED.add(name)
        ids = ids or [str(m["id"]) for m in data]
        LAST[name] = ids
        ok = True
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        print(f"[providers] {name}: список моделей не получен ({exc.__class__.__name__})")
        ids = ids or LAST.get(name, [])
    result = [{"id": f"{name}/{i}", "object": "model", "created": 0, "owned_by": name,
               "efforts": LEVELS.get(f"{name}/{i}", [])} for i in ids]
    if ok:
        MODELS_CACHE[key] = (time.monotonic(), result)
    return result


async def list_models(fresh: bool = False) -> list:
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        lists = await asyncio.gather(*(_fetch_models(client, n, p, fresh) for n, p in PROVIDERS.items()))
    return [item for items in lists for item in items]

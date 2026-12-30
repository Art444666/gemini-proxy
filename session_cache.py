"""Кеш промпта у провайдеров: один чат — один ключ API и неизменное начало запроса.

Кеш у провайдера привязан к проекту ключа. Перебор ключей по кругу терял его на каждом запросе.
"""
import hashlib
import json
from collections import OrderedDict
from urllib.parse import urlsplit

SIZE = 2000
_keys: "OrderedDict[str, str]" = OrderedDict()  # сессия -> последний рабочий ключ


def _digest(*parts) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()[:32]


def session_id(headers, body: dict, account: str = "") -> str:
    """Считать до сжатия истории: после него первое сообщение заменено сводкой."""
    given = headers.get("x-session-id") or body.get("session_id") or body.get("prompt_cache_key")
    if not given:
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        first = next((m.get("content") for m in messages
                      if isinstance(m, dict) and m.get("role") == "user"), "")
        given = json.dumps(first, ensure_ascii=False, sort_keys=True, default=str)
    return "s-" + _digest(account or "", str(given))


def order(session: str, keys) -> list:
    """Ключи по порядку: сначала тот, что уже держит кеш этой сессии."""
    keys = list(keys)
    if not keys or not session:
        return keys
    known = _keys.get(session)
    start = keys.index(known) if known in keys else int(_digest(session), 16) % len(keys)
    return keys[start:] + keys[:start]


def remember(session: str, key: str):
    if session:
        _keys[session] = key
        _keys.move_to_end(session)
        while len(_keys) > SIZE:
            _keys.popitem(last=False)


def hints(url: str, model: str, session: str) -> dict:
    """Поля кеша только тем API, которые их понимают: остальные могут ответить 400.

    DeepSeek, Gemini и прочие кешируют неизменное начало запроса сами.
    """
    if not session:
        return {}
    host = (urlsplit(url).hostname or "").lower()
    if host == "openrouter.ai":
        extra = {"session_id": session}
        if model.lower().startswith("anthropic/"):  # Claude кеширует только по явной просьбе
            extra["cache_control"] = {"type": "ephemeral"}
        return extra
    if host == "api.openai.com":
        return {"prompt_cache_key": session}
    return {}

"""Что доступно обычным пользователям (не владельцу): бесплатные модели агрегаторов
(с припиской :free) и простые модели Google из GUEST_MODELS.
"""
import os
import re

import providers

MODELS = [m for m in re.split(r"[,;\s]+", os.getenv("GUEST_MODELS", "")) if m] or [
    "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
DEFAULT = MODELS[0]
DENIED = "Эта модель вам недоступна. Можно выбрать модели с припиской :free или: " + ", ".join(MODELS)
# остальные поля отбрасываются: через models, plugins, route и extra_body агрегатор может включить платное
FIELDS = {"model", "messages", "stream", "stream_options", "stream_id", "quiet_tools", "reasoning_effort",
          "temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed", "response_format",
          "tools", "tool_choice", "parallel_tool_calls", "prompt_cache_key"}


def allowed(model: str) -> bool:
    """model: 'имя/модель' для агрегатора или уже нормализованное имя модели Google."""
    external = providers.resolve(model)
    if external:
        # ровно одна приписка: 'x:online:free' и подобные не проходят
        name = external[1]
        return name.endswith(":free") and name.count(":") == 1
    return model in MODELS


def clean(body: dict) -> dict:
    out = {k: v for k, v in body.items() if k in FIELDS}
    if isinstance(out.get("tools"), list):  # серверные инструменты агрегаторов платные
        out["tools"] = [t for t in out["tools"] if isinstance(t, dict) and t.get("type") == "function"]
        if not out["tools"]:
            del out["tools"]
            out.pop("tool_choice", None)
    return out

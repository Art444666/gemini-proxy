"""Какие уровни размышлений понимает каждая модель и как передать их в Google.

Таблица по документации Gemini (декабрь 2026). Новая незнакомая модель Gemini 3+
получает low/medium/high: их принимают все такие модели.
"""
import re

ORDER = ["disabled", "minimal", "low", "medium", "high", "xhigh", "max"]
BASE = ["low", "medium", "high"]
BUDGETS_25 = {"disabled": 0, "low": 1024, "medium": 4096, "high": 16384}


def _is_25(name: str) -> bool:
    return name.startswith(("gemini-2.5", "gemini-2-5"))


def levels(model: str) -> list:
    """Уровни модели по возрастанию. Пустой список: модель не умеет их менять."""
    name = (model or "").lower()
    if _is_25(name):
        return list(BASE) if "pro" in name else ["disabled", *BASE]
    if not name.startswith("gemini-") or re.match(r"gemini-[12]\\b", name):
        return []
    if name.startswith("gemini-helium"):
        return ["minimal", *BASE, "xhigh"]
    if re.match(r"gemini-4-(neon|hydrogen)", name):
        return [*BASE, "xhigh"]
    if "flash-lite" in name or re.match(r"gemini-3(\\.0|\\.5|\\.6)?-flash", name):
        return ["minimal", *BASE]
    return list(BASE)


def clamp(effort, available: list):
    """Ближайший доступный уровень; при равенстве берётся больший."""
    if not available or effort not in ORDER:
        return None
    want = ORDER.index(effort)
    return min(available, key=lambda x: (abs(ORDER.index(x) - want), -ORDER.index(x)))


def thinking_config(model: str, effort) -> dict:
    """thinkingConfig для нативного API Google."""
    config = {"includeThoughts": True}
    available = levels(model)
    if effort == "ultra":
        if not available:
            return config
        if _is_25(model.lower()):
            config["thinkingBudget"] = 32768 if "pro" in model.lower() else 24576
        else:
            config["thinkingLevel"] = available[-1]
        return config
    level = clamp(effort, available)
    if level is None:
        return config
    if _is_25(model.lower()):
        config["thinkingBudget"] = BUDGETS_25[level]
    else:
        config["thinkingLevel"] = level
    return config


def compat(model: str, effort):
    """reasoning_effort для OpenAI-совместимого API Google. None: поле не отправлять."""
    available = levels(model)
    if not available:
        return None
    if effort == "ultra":
        return "high"
    level = clamp(effort, available)
    return {"xhigh": "high", "disabled": "none"}.get(level, level)
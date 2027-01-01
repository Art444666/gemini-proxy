"""Письма с кодом регистрации через Google Apps Script (бесплатный Render не пускает SMTP).

MAIL_SCRIPT_URL  адрес веб-приложения https://script.google.com/macros/s/.../exec
MAIL_SCRIPT_KEY  тот же секрет, что вписан в скрипт
"""
import json
import os

import httpx

# pop: песочница не должна их видеть
URL = os.environ.pop("MAIL_SCRIPT_URL", "").strip()
KEY = os.environ.pop("MAIL_SCRIPT_KEY", "").strip()


def configured() -> bool:
    return URL.startswith("https://script.google.com/") and bool(KEY)


async def send(to: str, subject: str, text: str) -> bool:
    payload = {"key": KEY, "to": to, "subject": subject, "text": text}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(URL, content=json.dumps(payload), follow_redirects=True)
    except httpx.HTTPError as exc:
        print(f"[mail] не отправлено: {exc.__class__.__name__}", flush=True)
        return False
    if response.text.strip() != "ok":
        print(f"[mail] скрипт не ответил ok: HTTP {response.status_code}", flush=True)
        return False
    return True

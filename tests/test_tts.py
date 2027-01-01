import asyncio
import json

import accounts
import assistant


class Request:
    def __init__(self, body, account="u1"):
        self.scope, self.body = {"app_session": True, "account": account}, body

    async def json(self):
        return self.body


def run(body, monkeypatch, blocked=False):
    sent = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, url, json, headers):
            sent.append((json, headers))
            return type("R", (), {"status_code": 200, "content": b"mp3"})()

    monkeypatch.setattr(assistant.httpx, "AsyncClient", Client)
    monkeypatch.setitem(accounts.USERS, "u1", {"name": "u1", "blocked": blocked})
    return asyncio.run(assistant.tts_handler(Request(body))), sent


def test_default_model_and_voice(monkeypatch):
    response, sent = run({"text": "привет"}, monkeypatch)
    assert response.status_code == 200
    assert sent[0][1]["model"] == "s3-pro-free"
    assert sent[0][0]["reference_id"] == assistant.FISH_VOICE


def test_chosen_voice(monkeypatch):
    _, sent = run({"text": "привет", "voice": "abc"}, monkeypatch)
    assert sent[0][0]["reference_id"] == "abc"


def test_blocked_and_empty(monkeypatch):
    response, sent = run({"text": "привет"}, monkeypatch, blocked=True)
    assert response.status_code == 403 and not sent
    response, sent = run({"text": "  "}, monkeypatch)
    assert response.status_code == 400 and not sent and json.loads(response.body)["error"]

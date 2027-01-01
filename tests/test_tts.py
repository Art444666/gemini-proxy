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


def test_bad_own_key_falls_back_and_search(monkeypatch):
    seen = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, headers, params):
            seen.append((headers["Authorization"], params))
            bad = headers["Authorization"] == "Bearer old"
            data = {"total": 30, "items": [{"_id": "abc", "title": "Голос", "samples": [{"audio": "https://a/b.mp3"}]}]}
            return type("R", (), {"status_code": 401 if bad else 200, "json": lambda self: data})()

    monkeypatch.setattr(assistant.httpx, "AsyncClient", Client)
    monkeypatch.setitem(accounts.USERS, "u1", {"name": "u1"})
    response = asyncio.run(assistant.voices_handler(Request({"q": "гол", "lang": "ru", "key": "old"})))
    data = json.loads(response.body)
    assert response.status_code == 200 and data["more"]
    assert data["items"][0]["id"] == "abc" and data["items"][0]["sample"] == "https://a/b.mp3"
    assert [auth for auth, _ in seen] == ["Bearer old", f"Bearer {assistant.FISH_KEY}"]
    assert seen[-1][1]["title"] == "гол" and seen[-1][1]["language"] == "ru"

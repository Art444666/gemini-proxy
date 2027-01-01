import os
import unittest
from unittest import mock

os.environ.setdefault("APP_PASSWORD", "pass1234")

from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

import accounts
import auth
import guest_models
import main
import providers

FAKE = {"name": "openrouter", "url": "https://example.invalid/v1", "keys": ["k"], "models": []}


def sign_in(name, password):
    c = TestClient(main.app, base_url="https://testserver", follow_redirects=False)
    c.post("/login", data={"name": name, "password": password})
    return c


class GuestModelsTest(unittest.TestCase):
    def setUp(self):
        accounts.USERS.clear()
        accounts.USERS.update(accounts.with_owner({}))
        accounts.USERS["u1"] = {"name": "friend", "hash": accounts.hash_password("secret-pass"), "ver": 0,
                                "plan": "free", "limit": None, "blocked": False}
        accounts.LOADED = True
        auth.FAILS.clear()
        self.sent = []

        async def complete(provider, body, name, session=""):
            self.sent.append((name, body))
            return 200, b"{}", "application/json"

        async def gemini(body, candidates, effort, session):
            self.sent.append((candidates, body))
            return JSONResponse({})

        async def listed():
            return [{"id": f"openrouter/{m}", "object": "model", "created": 0, "owned_by": "openrouter",
                     "efforts": []} for m in ("a/paid", "a/free:free")]

        async def no_google(client):
            return [{"id": "gemini-2.5-pro", "created": 0, "owned_by": "google"}]

        for patch in (mock.patch.dict(providers.PROVIDERS, {"openrouter": FAKE}),
                      mock.patch.object(providers, "complete", complete),
                      mock.patch.object(providers, "list_models", listed),
                      mock.patch.object(main, "complete_gemini", gemini),
                      mock.patch.object(main, "fetch_gemini_models", no_google),
                      mock.patch.object(main, "GEMINI_FALLBACK_MODELS", ["gemini-2.5-pro"]),
                      mock.patch.object(main.gemini_pool, "keys", ["k"]),
                      mock.patch.object(main.gemini_pool, "refresh", lambda: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, client, model, **extra):
        body = {"messages": [{"role": "user", "content": "hi"}], **extra}
        if model:
            body["model"] = model
        return client.post("/v1/chat/completions", json=body)

    def test_guest_denied(self):
        guest = sign_in("friend", "secret-pass")
        for model in ("gemini-2.5-pro", "google/gemini-3.5-flash", "gpt-5", "gemini-x:free",
                      "openrouter/a/paid", "openrouter/a/paid:online:free", "nobody/a:free"):
            self.assertEqual(self.ask(guest, model).status_code, 403, model)
        self.assertEqual(self.sent, [])

    def test_guest_allowed(self):
        guest = sign_in("friend", "secret-pass")
        for model in ("", "gemini-3.1-flash-lite", "models/gemini-3.5-flash-lite", "openrouter/a/free:free"):
            self.assertEqual(self.ask(guest, model).status_code, 200, model)
        self.assertEqual(self.sent[0][0], ["gemini-3.1-flash-lite"])  # без платной запасной

    def test_guest_cannot_smuggle_paid_features(self):
        guest = sign_in("friend", "secret-pass")
        self.ask(guest, "openrouter/a/free:free", models=["openai/gpt-5"], plugins=[{"id": "web"}],
                 tools=[{"type": "openrouter:web_search"}])
        body = self.sent[0][1]
        for key in ("models", "plugins", "tools"):
            self.assertNotIn(key, body)

    def test_anthropic_bridge(self):
        guest = sign_in("friend", "secret-pass")
        response = guest.post("/v1/messages", json={"model": "gemini-2.5-pro", "max_tokens": 10,
                                                    "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(response.status_code, 403, response.text)

    def test_owner_has_everything(self):
        owner = sign_in(accounts.OWNER_NAME, auth.PASSWORD)
        for model in ("gemini-2.5-pro", "openrouter/a/paid"):
            self.assertEqual(self.ask(owner, model).status_code, 200, model)
        self.assertIn("gemini-2.5-pro", self.sent[0][0])

    def test_model_list(self):
        ids = lambda c: {m["id"] for m in c.get("/v1/models").json()["data"]}
        guest, owner = sign_in("friend", "secret-pass"), sign_in(accounts.OWNER_NAME, auth.PASSWORD)
        self.assertEqual(ids(guest), {"openrouter/a/free:free", *guest_models.MODELS})
        self.assertIn("openrouter/a/paid", ids(owner))
        self.assertEqual(guest.get("/healthz").json()["default_model"], guest_models.DEFAULT)


if __name__ == "__main__":
    unittest.main()

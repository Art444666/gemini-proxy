"""Модели обычных аккаунтов и скрытие платных копий бесплатных моделей."""
import os
import unittest

os.environ.setdefault("APP_PASSWORD", "pass1234")

from fastapi.testclient import TestClient

import accounts
import auth
import main
import models_policy
import providers
import usage


class ModelsPolicyTest(unittest.TestCase):
    def setUp(self):
        accounts.USERS.clear()
        accounts.USERS.update(accounts.with_owner({}))
        accounts.USERS["u1"] = {"name": "kin", "ver": 0, "plan": "free"}
        accounts.USERS["u2"] = {"name": "vip", "ver": 0, "plan": "pro"}
        accounts.LOADED = True
        usage.DATA.clear()
        self.saved = dict(providers.PROVIDERS)
        providers.PROVIDERS["or"] = {"name": "or", "url": "http://127.0.0.1:9/v1", "keys": ["k"], "models": []}

    def tearDown(self):
        providers.PROVIDERS.clear()
        providers.PROVIDERS.update(self.saved)

    def test_allowed(self):
        for model in ("gemini-3.5-flash-lite", "gemma-4-31b-it", "or/nvidia/nemotron-3-ultra:free",
                      "or/nvidia/nemotron-nano-12b-v2-vl", "or/meta/llama-free"):
            self.assertTrue(models_policy.allowed(model), model)
        for model in ("gemini-3.5-flash", "gemini-4-hydrogen", "or/nvidia/nemotron-3-ultra",
                      "gemini-3.1-flash-lite-image", "gemini-4-hydrogen:generateContent#:free",
                      "gemma-x/../gemini-4-hydrogen:free", "gemini-4-hydrogen-free", "no/model:free"):
            self.assertFalse(models_policy.allowed(model), model)

    def test_paid_twins_hidden(self):
        ids = ["or/nvidia/nemotron-3-ultra", "or/nvidia/nemotron-3-ultra:free", "other/nemotron-3-ultra:batch",
               "or/a/only-paid", "gemini-3.5-flash"]
        left = [m["id"] for m in models_policy.drop_paid_twins([{"id": i} for i in ids])]
        self.assertEqual(left, ["or/nvidia/nemotron-3-ultra:free", "or/a/only-paid", "gemini-3.5-flash"])

    def test_limited(self):
        self.assertEqual([models_policy.limited(u) for u in (None, accounts.OWNER, "u1", "u2")],
                         [False, False, True, False])

    def test_http(self):
        client = TestClient(main.app, base_url="https://testserver")
        response = auth.start_session(main.JSONResponse({}), "u1")
        client.cookies.set(auth.COOKIE, response.headers["set-cookie"].split("=", 1)[1].split(";")[0])
        for path, model in (("/v1/chat/completions", "gemini-4-hydrogen"), ("/v1/chat/completions", "unknown-x"),
                            ("/v1/chat/completions", "or/a/only-paid"), ("/v1/messages", "gemini-4-hydrogen")):
            answer = client.post(path, json={"model": model, "max_tokens": 5,
                                             "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(answer.status_code, 403, (path, model, answer.text))
        listed = client.get("/v1/models")
        self.assertEqual(listed.status_code, 200)
        self.assertTrue(listed.json()["data"])
        self.assertTrue(all(models_policy.allowed(m["id"]) for m in listed.json()["data"]))

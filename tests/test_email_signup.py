"""Регистрация без приглашения: почта и код из письма."""
import os
import re
import unittest

os.environ.setdefault("APP_PASSWORD", "pass1234")

from fastapi.testclient import TestClient

import accounts
import auth
import mailer
import sync_store
from main import app


class EmailSignupTest(unittest.TestCase):
    def setUp(self):
        accounts.USERS.clear()
        accounts.USERS.update(accounts.with_owner({}))
        accounts.LOADED = True
        for store in (auth.FAILS, auth.PENDING, sync_store.MEMORY):
            store.clear()
        auth.MAILED.clear()
        self.sent, self.works = [], True
        self.saved = mailer.send, mailer.configured

        async def send(to, subject, text):
            self.sent.append((to, re.search(r"\d{6}", text)[0]))
            return self.works

        mailer.send, mailer.configured = send, lambda: True

    def tearDown(self):
        mailer.send, mailer.configured = self.saved

    def client(self):
        return TestClient(app, base_url="https://testserver", follow_redirects=False)

    def start(self, c, name="kin", email="Kin@Example.com", **extra):
        return c.post("/register", data={"name": name, "password": "password1", "email": email, **extra})

    def token(self, response):
        return re.search(r'name="token" value="(\w+)"', response.text)[1]

    def verify(self, c, token, code):
        return c.post("/register/verify", data={"token": token, "code": code})

    def test_account_appears_only_after_code(self):
        c = self.client()
        r = self.start(c)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("session", c.cookies)
        self.assertIsNone(accounts.find("kin"))
        to, code = self.sent[0]
        self.assertEqual(to, "kin@example.com")
        wrong = "000000" if code != "000000" else "111111"
        self.assertEqual(self.verify(c, self.token(r), wrong).status_code, 403)
        self.assertEqual(self.verify(c, self.token(r), code).status_code, 303)
        info = c.get("/account").json()
        self.assertFalse(info["owner"] or info["sandbox"])
        self.assertNotIn("invite", info)
        self.assertEqual(c.post("/sandbox/run", json={"command": "id"}).status_code, 403)
        user = accounts.USERS[info["id"]]
        self.assertEqual((user["plan"], user["email"], user["email_verified"]), ("free", "kin@example.com", True))
        self.assertEqual(self.verify(self.client(), self.token(r), code).status_code, 400)  # код одноразовый
        self.assertEqual(self.start(self.client(), "other").status_code, 409)  # почта занята

    def test_limits_and_bad_input(self):
        for email in ("", "no-at", "a@b.com,c@d.com", "x" * 300 + "@b.com"):
            self.assertEqual(self.start(self.client(), email=email).status_code, 400, email)
        self.assertEqual(self.sent, [])
        c = self.client()
        token = self.token(self.start(c))
        codes = [self.verify(c, token, "bad").status_code for _ in range(5)]
        self.assertEqual(codes, [403] * 4 + [429])
        self.assertEqual(self.verify(c, token, self.sent[0][1]).status_code, 400)
        auth.FAILS.clear()
        self.assertEqual([self.start(c).status_code for _ in range(4)], [200, 200, 200, 429])

    def test_expired_mail_failure_and_invite(self):
        c = self.client()
        token = self.token(self.start(c))
        auth.PENDING[token]["expires"] = 0
        self.assertEqual(self.verify(c, token, self.sent[0][1]).status_code, 400)
        self.works = False
        self.assertEqual(self.start(c).status_code, 502)
        self.assertEqual(auth.PENDING, {})
        mailer.configured = lambda: False
        self.assertEqual(self.start(c).status_code, 503)
        self.assertEqual(self.start(c, invite=auth.invite_code(), email="").status_code, 303)
        self.assertTrue(c.get("/account").json()["sandbox"] or accounts.USERS[accounts.find("kin")]["sandbox_enabled"])


if __name__ == "__main__":
    unittest.main()

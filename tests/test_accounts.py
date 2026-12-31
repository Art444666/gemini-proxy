import asyncio
import base64
import json
import os
import unittest

os.environ.setdefault("APP_PASSWORD", "pass1234")

import httpx
from fastapi.testclient import TestClient

import accounts
import auth
import passkey
import sync_store
from main import app

HTTPS = "https://testserver"


def client():
    return TestClient(app, base_url=HTTPS, follow_redirects=False)


def sign_in(c, name, password):
    return c.post("/login", data={"name": name, "password": password})


def register(c, name, password="secret-pass", invite=None):
    return c.post("/register", data={"name": name, "password": password, "invite": invite or auth.invite_code()})


def uid_of(c):
    return c.get("/account").json()["id"]


def sync(c, chats=None, header=None):
    return c.post("/sync", json={"chats": chats or {}}, headers={"X-Account": header or uid_of(c)})


class AccountsTest(unittest.TestCase):
    def setUp(self):
        accounts.USERS.clear()
        accounts.USERS.update(accounts.with_owner({}))
        accounts.LOADED = True
        auth.FAILS.clear()
        sync_store.MEMORY.clear()

    def test_owner_login_and_old_data(self):
        sync_store.MEMORY[accounts.OWNER] = {"chats": {"a": {"id": "a", "updated": 1}}}
        c = client()
        self.assertEqual(sign_in(c, "1F", "wrong").status_code, 401)
        self.assertEqual(sign_in(c, "1F", auth.PASSWORD).status_code, 303)
        self.assertEqual(uid_of(c), accounts.OWNER)
        self.assertIn("a", sync(c).json()["chats"])
        self.assertIn('"name": "1f"', c.get("/chat").text)

    def test_owner_password_from_env(self):
        accounts.OWNER_PASSWORD = "own-password-1"
        try:
            self.assertEqual(sign_in(client(), "1f", "own-password-1").status_code, 303)
            self.assertEqual(sign_in(client(), "1f", auth.PASSWORD).status_code, 401)
        finally:
            accounts.OWNER_PASSWORD = ""

    def test_register_and_isolation(self):
        owner, friend = client(), client()
        sign_in(owner, "1f", auth.PASSWORD)
        sync(owner, {"a": {"id": "a", "updated": 1}})
        self.assertEqual(register(friend, "friend", invite="nope").status_code, 403)
        self.assertEqual(register(friend, "1F").status_code, 409)
        self.assertEqual(register(friend, "<script>").status_code, 400)
        self.assertEqual(register(friend, "friend", "short").status_code, 400)
        self.assertEqual(register(friend, "friend").status_code, 303)
        self.assertEqual(sync(friend).json()["chats"], {})
        self.assertEqual(sync(friend, header=accounts.OWNER).status_code, 409)
        self.assertNotIn("invite", friend.get("/account").json())
        self.assertIn("invite", owner.get("/account").json())
        uid = friend.get("/account").json()["id"]
        asyncio.run(accounts.admin_update_user(uid, {"sandbox_enabled": False}))
        self.assertEqual(friend.post("/sandbox/run", json={"command": "id"}).status_code, 403)
        self.assertFalse(friend.get("/healthz").json()["sandbox"])

    def test_share_links_are_separate(self):
        owner, friend = client(), client()
        sign_in(owner, "1f", auth.PASSWORD)
        register(friend, "friend")
        body = {"title": "t", "messages": [{"role": "user", "content": "x"}]}
        urls = [c.put("/share/same", json=body, headers={"X-Account": uid_of(c)}).json()["url"] for c in (owner, friend)]
        self.assertNotEqual(*urls)

    def test_rename_keeps_data(self):
        c = client()
        register(c, "friend")
        uid = uid_of(c)
        sync(c, {"b": {"id": "b", "updated": 1}})
        self.assertEqual(c.post("/account/rename", json={"name": "1f"}, headers={"X-Account": uid}).status_code, 409)
        self.assertEqual(c.post("/account/rename", json={"name": "новое_имя"}, headers={"X-Account": uid}).status_code, 200)
        other = client()
        self.assertEqual(sign_in(other, "friend", "secret-pass").status_code, 401)
        self.assertEqual(sign_in(other, "Новое_Имя", "secret-pass").status_code, 303)
        self.assertIn("b", sync(other).json()["chats"])

    def test_password_change_ends_other_sessions(self):
        first, second = client(), client()
        sign_in(first, "1f", auth.PASSWORD)
        sign_in(second, "1f", auth.PASSWORD)
        head = {"X-Account": accounts.OWNER}
        self.assertEqual(first.post("/account/password", json={"old": "bad", "new": "brand-new-pass"}, headers=head).status_code, 403)
        self.assertEqual(first.post("/account/password", json={"old": auth.PASSWORD, "new": "brand-new-pass"}, headers=head).status_code, 200)
        self.assertEqual(first.get("/account").status_code, 200)
        self.assertEqual(second.get("/account").status_code, 401)
        self.assertEqual(sign_in(client(), "1f", auth.PASSWORD).status_code, 401)
        self.assertEqual(sign_in(client(), "1f", "brand-new-pass").status_code, 303)

    def test_forged_cookie_and_limit(self):
        c = client()
        c.cookies.set("session", "owner.0.9999999999.bad")
        self.assertEqual(c.get("/account").status_code, 401)
        codes = [sign_in(client(), "1f", "x").status_code for _ in range(11)]
        self.assertEqual(codes[-1], 429)

    def test_old_fingerprint_belongs_to_owner(self):
        old = passkey.seal(auth.KEY, json.dumps(["id", passkey.b64(b"key")]).encode())
        real = passkey.verify_authentication_response
        passkey.verify_authentication_response = lambda **kw: None
        try:
            challenge = passkey.new_challenge("login")
            data = {"passkey": old, "challenge": challenge, "credential": {"id": "id"}}
            self.assertEqual(passkey.login(auth.KEY, data, "testserver"), ("owner", 0))
        finally:
            passkey.verify_authentication_response = real


if __name__ == "__main__":
    unittest.main()


class GitHubStorageTest(unittest.TestCase):
    """Запись в репозиторий-базу на имитации GitHub API."""

    def test_accounts_and_data_paths(self):
        files = {"sync.json": ({"chats": {"old": {"id": "old", "updated": 1}}}, 1)}

        def handler(request):
            path = request.url.path.split("/contents/")[1]
            if request.method == "GET":
                if path not in files:
                    return httpx.Response(404)
                data, sha = files[path]
                return httpx.Response(200, json={"sha": str(sha), "encoding": "base64",
                                                 "content": base64.b64encode(json.dumps(data).encode()).decode()})
            if path == "session.key":
                return httpx.Response(200, json={})
            body, sha = json.loads(request.content), files.get(path, (None, 0))[1]
            if body.get("sha") != (str(sha) if sha else None):
                return httpx.Response(409)
            files[path] = (json.loads(base64.b64decode(body["content"])), sha + 1)
            return httpx.Response(200, json={})

        real, token = httpx.AsyncClient, sync_store.TOKEN
        httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        sync_store.TOKEN, accounts.LOADED = "t", False
        accounts.USERS.clear()
        auth.FAILS.clear()
        try:
            owner, friend = client(), client()
            self.assertEqual(sign_in(owner, "1f", auth.PASSWORD).status_code, 303)
            self.assertNotIn("users.json", files)  # вход ничего не пишет
            self.assertIn("old", sync(owner).json()["chats"])
            self.assertEqual(register(friend, "friend").status_code, 303)
            uid = uid_of(friend)
            self.assertEqual(sync(friend, {"n": {"id": "n", "updated": 1}}).json()["chats"].keys(), {"n"})
            self.assertIn(f"users/{uid}/sync.json", files)
            self.assertEqual(set(files["sync.json"][0]["chats"]), {"old"})
            self.assertNotIn("secret-pass", json.dumps(files["users.json"][0]))
        finally:
            httpx.AsyncClient, sync_store.TOKEN = real, token


class RememberLoginTest(unittest.TestCase):
    """Вход переживает перезапуск сервера, у каждого аккаунта свой."""

    def test_cookie_survives_restart(self):
        files = {}

        def handler(request):
            path = request.url.path.split("/contents/")[1]
            if request.method == "GET":
                if path not in files:
                    return httpx.Response(404)
                return httpx.Response(200, json={"sha": "1", "encoding": "base64", "content": files[path]})
            files[path] = json.loads(request.content)["content"]
            return httpx.Response(200, json={})

        def restart():
            auth.KEY, auth.STABLE_SECRET = os.urandom(32), False
            accounts.USERS.clear()
            accounts.LOADED = False

        real, token, key, stable = httpx.AsyncClient, sync_store.TOKEN, auth.KEY, auth.STABLE_SECRET
        httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        sync_store.TOKEN = "t"
        auth.FAILS.clear()
        try:
            restart()
            owner, friend = client(), client()
            response = sign_in(owner, "1f", auth.PASSWORD)
            self.assertIn(f"Max-Age={30 * 86400}", response.headers["set-cookie"])
            self.assertEqual(register(friend, "friend").status_code, 303)
            ids = uid_of(owner), uid_of(friend)
            restart()
            self.assertEqual((uid_of(owner), uid_of(friend)), ids)
            self.assertNotEqual(*ids)
            self.assertEqual(owner.post("/touch").json()["idle"], 0)

            restart()  # база недоступна: 503, вход не сбрасывается
            works = httpx.AsyncClient
            httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(500)), **kw)
            self.assertEqual(friend.post("/touch").status_code, 503)
            httpx.AsyncClient = works
            self.assertEqual(uid_of(friend), ids[1])

            self.assertEqual(friend.post("/logout").status_code, 303)
            self.assertEqual(friend.get("/account").status_code, 401)
            self.assertEqual(uid_of(owner), ids[0])
        finally:
            httpx.AsyncClient, sync_store.TOKEN, auth.KEY, auth.STABLE_SECRET = real, token, key, stable

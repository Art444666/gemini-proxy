"""Ссылка-приглашение и разделение данных аккаунтов."""
import os
import subprocess
import sys
import unittest

SCRIPT = r'''
import os, re
os.environ.update(APP_PASSWORD="pw-123456789", GEMINI_API_KEYS="k")
os.environ.pop("GITHUB_DB_TOKEN", None)
from fastapi.testclient import TestClient
import main
async def nocheck(*a): pass
main.websearch.selfcheck = nocheck
with TestClient(main.app, base_url="https://testserver") as owner, TestClient(main.app, base_url="https://testserver") as kin:
    page = kin.get("/register"); assert page.status_code == 200 and "invite" in page.text
    owner.post("/login", data={"name": "1f", "password": "pw-123456789"})
    code = owner.get("/account").json()["invite"]
    bad = kin.post("/register", data={"name": "kin", "password": "password1", "invite": "no"}); assert bad.status_code == 403
    r = kin.post("/register", data={"name": "kin", "password": "password1", "invite": code}, follow_redirects=False)
    assert r.status_code == 303, r.text
    info = kin.get("/account").json(); uid = info["id"]; assert "invite" not in info and "users" not in info
    mine = {"X-Account": "owner"}; his = {"X-Account": uid}
    secret = {"plugins": {"v": '[{"name":"p","t":1}]', "t": 1}, "secrets": {"v": '[{"name":"u","token":"OWNER-SECRET","t":1}]', "t": 1},
              "memory": {"v": "OWNER-NOTE", "t": 1}, "chats": {"c1": {"updated": 1, "messages": []}}}
    assert owner.post("/sync", json=secret, headers=mine).status_code == 200
    got = kin.post("/sync", json={}, headers=his).text
    assert "OWNER" not in got and '"c1"' not in got and '"p"' not in got, got
    assert kin.post("/sync", json={}, headers=mine).status_code == 409
    owner.post("/memory", json={"action": "save", "text": "OWNER-FACT"}, headers=mine)
    assert kin.post("/memory", json={"action": "list"}, headers=his).json()["items"] == []
    assert kin.post("/sandbox/run", json={"command": "id"}).status_code == 403
    assert kin.get("/healthz").json()["sandbox"] is False
print("isolation ok")
'''


class InviteIsolationTest(unittest.TestCase):
    def test_second_account_sees_nothing_of_owner(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        env = {k: v for k, v in os.environ.items() if k not in ("SYNC_FILE", "ACCOUNTS_FILE", "INVITE_CODE", "OWNER_NAME")}
        run = subprocess.run([sys.executable, "-c", SCRIPT], cwd=root, env=env, capture_output=True, text=True, timeout=60)
        self.assertIn("isolation ok", run.stdout, run.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()

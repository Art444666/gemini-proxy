"""Блокируется только тот, кто подбирает пароль."""
import os
import subprocess
import sys
import unittest

SCRIPT = r'''
import os
os.environ.update(APP_PASSWORD="pw-123456789", GEMINI_API_KEYS="k", RENDER="true")
os.environ.pop("GITHUB_DB_TOKEN", None)
from fastapi.testclient import TestClient
import main, auth
async def nocheck(*a): pass
main.websearch.selfcheck = nocheck
def new():
    return TestClient(main.app, base_url="https://testserver")
def login(c, ip, password="pw-123456789", name="1f", **extra):
    return c.post("/login", data={"name": name, "password": password},
                  headers={"cf-connecting-ip": ip, **extra}, follow_redirects=False).status_code
with new() as mine:
    assert login(mine, "1.1.1.1") == 303
    assert any(n.startswith("device_") for n in mine.cookies.keys())
    bad = new()
    codes = [login(bad, "6.6.6.6", "wrong-pass", **{"x-forwarded-for": f"9.9.9.{n}"}) for n in range(14)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429] * 4, codes
    assert login(bad, "6.6.6.6") == 429          # и верный пароль с этого адреса ждёт
    assert login(new(), "2.2.2.2") == 303        # остальные входят
    for n in range(200):                          # подбор с множества адресов
        login(new(), f"10.0.{n}.1", "wrong-pass")
    assert login(new(), "3.3.3.3") == 429        # незнакомое устройство под защитой
    mine.cookies.delete("session")
    assert login(mine, "6.6.6.6") == 303         # своё устройство входит, даже с того же адреса
    forged = new(); forged.cookies.set("device_owner", "aa.bb")
    assert login(forged, "4.4.4.4") == 429
    # регистрация: чужие неверные коды не мешают родственнику
    auth.FAILS.clear()
    def reg(c, ip, code, name):
        return c.post("/register", data={"name": name, "password": "password1", "invite": code},
                      headers={"cf-connecting-ip": ip}, follow_redirects=False).status_code
    assert [reg(new(), "6.6.6.6", "no", "x1") for _ in range(11)][-1] == 429
    assert reg(new(), "5.5.5.5", auth.invite_code(), "kin") == 303
print("lockout ok")
'''


class LockoutTest(unittest.TestCase):
    def test_only_attacker_is_blocked(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        env = {k: v for k, v in os.environ.items() if k not in ("SYNC_FILE", "ACCOUNTS_FILE", "INVITE_CODE", "OWNER_NAME", "OWNER_PASSWORD")}
        run = subprocess.run([sys.executable, "-c", SCRIPT], cwd=root, env=env, capture_output=True, text=True, timeout=120)
        self.assertIn("lockout ok", run.stdout, run.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()

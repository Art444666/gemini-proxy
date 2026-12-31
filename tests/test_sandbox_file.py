"""send_file из песочницы: файл отдаётся целиком, за пределы папки не выйти."""
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = r'''
import os
os.environ.update(GEMINI_API_KEYS="k", PROXY_AUTH_TOKEN="t")
for key in ("GITHUB_DB_TOKEN", "APP_PASSWORD", "SESSION_SECRET"):
    os.environ.pop(key, None)
from fastapi.testclient import TestClient
import main
main.SANDBOX_LEAK = False
root = main.SANDBOX_CWD
with open(os.path.join(root, "a.bin"), "wb") as f:
    f.write(b"\x00\x01ok")
os.symlink("/etc/passwd", os.path.join(root, "link"))
client = TestClient(main.app, headers={"Authorization": "Bearer t"})
for path in ("a.bin", os.path.join(root, "a.bin")):
    r = client.post("/sandbox/file", json={"path": path}); assert r.status_code == 200, r.text
    assert client.get(r.json()["url"]).content == b"\x00\x01ok"
for path in ("/etc/passwd", "../../etc/passwd", "link", "missing", ".", "\x00"):
    r = client.post("/sandbox/file", json={"path": path}); assert r.status_code == 404, (path, r.status_code, r.text)
print("files ok")
'''


class SandboxFileTest(unittest.TestCase):
    def test_send_from_sandbox(self):
        repo = os.path.join(os.path.dirname(__file__), "..")
        with tempfile.TemporaryDirectory() as box:
            run = subprocess.run([sys.executable, "-c", SCRIPT], cwd=repo, env={**os.environ, "SANDBOX_CWD": box},
                                 capture_output=True, text=True, timeout=60)
        self.assertIn("files ok", run.stdout, run.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()

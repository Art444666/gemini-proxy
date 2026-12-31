"""Агрегаторы против поддельного сервера. В отдельном процессе: переменные читаются при импорте."""
import json, os, subprocess, sys, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ProvidersTest(unittest.TestCase):
    def test_providers(self):
        result = subprocess.run([sys.executable, __file__], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])


SEEN = []


def check():


    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, status, data):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(data.encode())

        def do_GET(self):
            self.send(200, json.dumps({"data": [{"id": "vendor/model-a"}, {"id": "vendor/smart", "reasoning": {
                "supported_efforts": ["max", "high", "low"], "mandatory": False}}]}))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            SEEN.append(body)
            if self.headers["authorization"] == "Bearer bad":
                return self.send(401, "bad key")
            if body["stream"]:
                return self.send(200, ': ping\r\n\r\ndata: {"choices":[{"delta":{"content":"hi"}}]}\r\n\r\ndata: [DONE]\r\n\r\n')
            self.send(200, '{"ok":true}')


    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["AGG_TEST_URL"] = f"http://127.0.0.1:{server.server_port}/v1"
    os.environ["AGG_TEST_KEY"] = "bad, good"
    os.environ["PROXY_AUTH_TOKEN"] = "t" * 30
    os.environ.pop("GEMINI_API_KEY", None)
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from fastapi.testclient import TestClient
    import main

    assert "AGG_TEST_KEY" not in os.environ
    auth = {"Authorization": "Bearer " + "t" * 30}
    with TestClient(main.app) as c:
        ids = [m["id"] for m in c.get("/v1/models", headers=auth).json()["data"]]
        assert "test/vendor/model-a" in ids, ids
        req = {"model": "test/vendor/model-a", "messages": [{"role": "user", "content": "x"}], "reasoning_effort": "low"}
        r = c.post("/v1/chat/completions", json=req, headers=auth)
        assert r.json() == {"ok": True}, r.text
        assert SEEN[-1]["model"] == "vendor/model-a" and "reasoning_effort" not in SEEN[-1]
        r = c.post("/v1/chat/completions", json={**req, "stream": True}, headers=auth)
        assert '"hi"' in r.text and r.text.count("[DONE]") == 1 and "ping" not in r.text, r.text
        smart = {**req, "model": "test/vendor/smart"}
        for asked, sent in (("ultra", "max"), ("medium", "high"), ("disabled", "none"), (None, None)):
            c.post("/v1/chat/completions", json={**smart, "reasoning_effort": asked}, headers=auth)
            assert SEEN[-1].get("reasoning_effort") == sent, (asked, SEEN[-1])
        c.post("/v1/chat/completions", json={**smart, "reasoning_effort": "ultra"}, headers=auth)
        assert "[Режим Ultra]" in SEEN[-1]["messages"][0]["content"]
        listed = c.get("/v1/models", headers=auth).json()["data"]
        got = next(m for m in listed if m["id"] == "test/vendor/smart")["efforts"]
        assert got == ["disabled", "low", "high", "max"], got
    print("providers ok")


if __name__ == "__main__":
    check()

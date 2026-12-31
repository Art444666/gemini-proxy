import asyncio
import os
import unittest

os.environ.setdefault("APP_PASSWORD", "pass1234")

from fastapi.testclient import TestClient

import main
import telegram_user as tg


class AuditTest(unittest.TestCase):
    def test_abandoned_stream_is_cancelled_only_without_own_id(self):
        async def scenario(cancel_on_close):
            st, _ = main.register_stream(f"audit-{cancel_on_close}")
            worker = asyncio.create_task(asyncio.sleep(30))
            main.STREAM_TASKS[f"audit-{cancel_on_close}"] = worker
            body = main.stream_attach_response(f"audit-{cancel_on_close}", 0, cancel_on_close).body_iterator
            main.append_sse(st, "data: 1")
            await body.__anext__()
            await body.aclose()
            await asyncio.sleep(0)
            cancelled = worker.cancelled()
            worker.cancel()
            return cancelled

        self.assertTrue(asyncio.run(scenario(True)))
        self.assertFalse(asyncio.run(scenario(False)))

    def test_cross_site_login_rejected(self):
        client = TestClient(main.app, base_url="https://testserver")
        for path in ("/login", "/register", "/logout"):
            r = client.post(path, headers={"sec-fetch-site": "cross-site"}, follow_redirects=False)
            self.assertEqual(r.status_code, 403, path)
        r = client.post("/logout", headers={"sec-fetch-site": "same-origin"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)

    def test_foreign_file_hidden(self):
        main.store_file("f1", {"filename": "a.txt", "content": "x", "is_binary": False, "account": "alice"})

        class Req:
            def __init__(self, account):
                self.scope = {"account": account}

        get = lambda who: asyncio.run(main.download_artifact_file(Req(who), "f1")).status_code
        self.assertEqual(get("bob"), 404)
        self.assertEqual(get("alice"), 200)
        self.assertEqual(get(None), 200)

    def test_native_keeps_stop_and_tool_choice(self):
        _, native = main.convert_to_native({
            "model": "gemini-3.5-flash", "messages": [{"role": "user", "content": "hi"}], "stop": "END",
            "tools": [{"type": "function", "function": {"name": "f"}}],
            "tool_choice": {"type": "function", "function": {"name": "f"}}})
        self.assertEqual(native["generationConfig"]["stopSequences"], ["END"])
        self.assertEqual(native["toolConfig"]["functionCallingConfig"],
                         {"mode": "ANY", "allowedFunctionNames": ["f"]})

    def test_telegram_limits_are_separate(self):
        tg.WRITES.clear()
        for _ in range(5):
            tg.throttle(1000, "a")
        with self.assertRaises(ValueError):
            tg.throttle(1000, "a")
        tg.throttle(1000, "b")
        tg.WRITES.clear()

    def test_qr_flow_belongs_to_account(self):
        tg._QR["k"] = {"account": "alice", "url": "tg://x"}
        try:
            with self.assertRaises(ValueError):
                asyncio.run(tg.qr_poll({"qr_pending": "k", "_account": "bob"}))
            self.assertIn("k", tg._QR)
        finally:
            tg._QR.clear()


if __name__ == "__main__":
    unittest.main()

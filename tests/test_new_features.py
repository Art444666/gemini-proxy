"""Повторы после ошибок, изоляция песочницы и сообщения пользователям."""
import asyncio
import os
import tempfile
import unittest
from unittest import mock

import accounts
import main
import usage
import user_isolation


class RetryTest(unittest.TestCase):
    def run_stream(self, failures, partial=False):
        calls = []
        st = {"chunks": [], "done": False, "saw_done": False, "event": None, "cancelled": False}

        async def once():
            calls.append(1)
            if len(calls) <= failures:
                if partial:
                    main.append_sse(st, 'data: {"choices":[{"delta":{}}]}\n\n')
                raise ValueError("boom")
            main.append_sse(st, 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')

        async def go():
            st["event"] = asyncio.Event()
            with mock.patch.object(main.asyncio, "sleep", mock.AsyncMock()):
                await main.run_with_retry(st, once)

        asyncio.run(go())
        self.assertTrue(st["done"] and st["saw_done"])
        return len(calls), b"".join(st["chunks"])

    def test_recovers(self):
        calls, out = self.run_stream(2)
        self.assertEqual(calls, 3)
        self.assertIn(b'"ok"', out)
        self.assertNotIn(b"upstream_error", out)

    def test_gives_up(self):
        calls, out = self.run_stream(99)
        self.assertEqual(calls, main.CRITICAL_RETRIES + 1)
        self.assertIn(b"upstream_error", out)

    def test_partial_answer_is_not_repeated(self):
        self.assertEqual(self.run_stream(99, partial=True)[0], 1)


class MessageTest(unittest.TestCase):
    def test_one_and_all(self):
        accounts.USERS.clear()
        accounts.USERS.update(accounts.with_owner({"a": {"name": "a"}, "b": {"name": "b"}}))

        async def go():
            await usage.admin_change({"id": "all", "message": "всем"})
            await usage.admin_change({"id": "a", "message": "одному"})
            with self.assertRaises(accounts.AccountError):
                await usage.admin_change({"id": "нет", "message": "x"})

        asyncio.run(go())
        self.assertEqual([m["text"] for m in accounts.USERS["a"]["messages"]], ["всем", "одному"])
        self.assertEqual(len(accounts.USERS["b"]["messages"]), 1)
        self.assertNotIn("messages", accounts.USERS["owner"])
        accounts.USERS.clear()


@unittest.skipUnless(user_isolation.available(), "нет Landlock")
class IsolationTest(unittest.TestCase):
    def test_guest_sees_only_own_folder(self):
        with tempfile.TemporaryDirectory() as top:
            mine, other = os.path.join(top, "a"), os.path.join(top, "b")
            os.mkdir(mine)
            os.mkdir(other)
            with open(os.path.join(other, "secret"), "w") as f:
                f.write("topsecret")

            def run(command):
                return main._run_bash_subprocess(command, 10, mine, True)

            self.assertEqual(run("echo hi > f && cat f")[1].strip(), "hi")
            self.assertEqual(main._run_python_subprocess("print(2+2)", 10, mine, True)[1].strip(), "4")
            for command in (f"cat {other}/secret", f"echo x > {other}/new", f"truncate -s 0 {other}/secret",
                            f"ls {os.path.dirname(os.path.abspath(main.__file__))}", "cat /proc/1/environ"):
                ok, output, _ = run(command)
                self.assertFalse(ok, command)
                self.assertNotIn("topsecret", output)


if __name__ == "__main__":
    unittest.main()

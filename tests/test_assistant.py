import asyncio
import json
import os
import unittest

import httpx

os.environ.setdefault("APP_PASSWORD", "pass1234")

import assistant

LETTER = b"From: =?utf-8?b?0JDQvdGP?= <a@x.de>\r\nSubject: Hi\r\nDate: today\r\n\r\nText body"


class FakeImap:
    calls = []

    def __init__(self, host, timeout):
        pass

    def login(self, user, password):
        pass

    def select(self, box, readonly):
        assert readonly

    def uid(self, command, *args):
        FakeImap.calls.append((command, args))
        if command == "search":
            return "OK", [b"1 7"]
        return "OK", [(b"7 (FLAGS () BODY[] {1}", LETTER), b")"]

    def logout(self):
        pass


class AssistantTest(unittest.TestCase):
    def test_mail_list_and_read(self):
        real, assistant.imaplib.IMAP4_SSL = assistant.imaplib.IMAP4_SSL, FakeImap
        try:
            listed = assistant.imap_read("h", "u", "p", {"limit": 1}, False)
            letter = assistant.imap_read("h", "u", "p", {"uid": "7"}, True)
        finally:
            assistant.imaplib.IMAP4_SSL = real
        self.assertEqual(listed["letters"][0], {"uid": "7", "from": "Аня <a@x.de>", "subject": "Hi",
                                                "date": "today", "unread": True})
        self.assertEqual(letter["text"], "Text body")

    def call(self, tool, args, conf):
        real = httpx.AsyncClient

        def handler(request):
            self.assertEqual(request.url.host, "api.github.com")
            return httpx.Response(200, json={"login": "u", "repos_url": "x", "node_id": "n"})

        assistant.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler))
        try:
            return asyncio.run(assistant.run_tool(tool, args, conf))
        finally:
            assistant.httpx.AsyncClient = real

    def test_github_is_slimmed_and_cannot_leave_api_or_delete(self):
        self.assertEqual(json.loads(self.call("github_get", {"path": "/user"}, {"token": "t"})), {"login": "u"})
        for args in ({"path": "@evil.com/x"}, {"path": "/repos/a/b", "method": "DELETE"}):
            with self.assertRaises(ValueError):
                self.call("github_change", args, {"token": "t"})

    def test_apply_edits(self):
        self.assertEqual(assistant.apply_edits("a\r\nb\r\n", [{"old": "a\nb", "new": "c\nd"}], "e\n"), "c\r\nd\r\ne\r\n")
        for edits in ([{"old": "x", "new": "y"}], [{"old": "a", "new": "y"}], [{"old": "", "new": "y"}], []):
            with self.assertRaises(ValueError):
                assistant.apply_edits("a a", edits, "")

    def test_big_file_is_read_in_parts(self):
        text = "".join(f"line \"{i}\"\n" for i in range(20000))
        got, start = "", 1
        while start:
            part = assistant.file_slice("f", text, start)
            self.assertEqual(assistant._trim_result(part), json.dumps(part, ensure_ascii=False))
            got, start = got + part["text"], part.get("next_start_line")
        self.assertEqual(got, text)

    def test_edit_file_commits_with_sha(self):
        sent = []
        real = httpx.AsyncClient

        def handler(request):
            if request.method == "PUT":
                sent.append(json.loads(request.content))
                return httpx.Response(200, json={"content": {"html_url": "u"}})
            return httpx.Response(200, json={"encoding": "base64", "content": "b2xk", "sha": "s1"})

        assistant.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler))
        try:
            asyncio.run(assistant.run_tool("github_edit_file", {"repo": "a/b", "path": "f", "append": "!"}, {"token": "t"}))
        finally:
            assistant.httpx.AsyncClient = real
        self.assertEqual((sent[0]["sha"], sent[0]["content"]), ("s1", "b2xkIQ=="))

    def test_send_url_must_be_google_script(self):
        with self.assertRaises(ValueError):
            self.call("mail_send", {"to": "a@b.c"}, {"send_url": "https://evil.com", "send_key": "k"})

    def test_render_hides_secrets_and_blocks_destructive_calls(self):
        data = [{"envVar": {"key": "API_KEY", "value": "s3cret"}}]
        self.assertNotIn("s3cret", json.dumps(assistant.hide_secrets(data, True)))
        for args in ({"path": "/services/s/env-vars", "method": "PUT"}, {"path": "/services/s", "method": "DELETE"},
                     {"path": "@evil.com"}):
            with self.assertRaises(ValueError):
                asyncio.run(assistant.run_tool("render_change", args, {"key": "k"}))


if __name__ == "__main__":
    unittest.main()

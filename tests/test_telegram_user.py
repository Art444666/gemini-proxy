import asyncio
import datetime
import json
import os
import unittest

os.environ.setdefault("APP_PASSWORD", "pass1234")

from telethon import errors, types

import assistant
import telegram_user as tg

NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
HASH = "0123456789abcdef0123456789abcdef"


def user(uid, name, **kw):
    return types.User(id=uid, first_name=name, **kw)


class Message:
    def __init__(self, mid, text, out=False):
        self.id, self.message, self.out, self.date = mid, text, out, NOW
        self.sender = self.chat = user(7, "Мама")
        self.media, self.chat_id = None, 7


class Dialog:
    def __init__(self, entity, name, unread=0):
        self.entity, self.name, self.unread_count, self.date = entity, name, unread, NOW
        self.id = entity.id
        self.message = Message(1, "привет")


class Session:
    def save(self):
        return "SESSION"


class FakeClient:
    log = []
    need_password = False
    error = None
    authorized = True

    def __init__(self, session="", api_id=0, api_hash=""):
        self.session = Session()

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def send_code_request(self, phone, force_sms=False):
        self.log.append(("code", phone))
        return types.auth.SentCode(type=types.auth.SentCodeTypeApp(5), phone_code_hash="h")

    async def sign_in(self, phone=None, code=None, password=None, phone_code_hash=None):
        if self.need_password and not password:
            raise errors.SessionPasswordNeededError(None)
        self.log.append(("sign", code, password))

    async def get_me(self):
        return user(1, "Я", is_self=True)

    async def is_user_authorized(self):
        return self.authorized

    async def get_entity(self, key):
        raise ValueError(key)  # как Telethon: не в кэше, поиск идёт по диалогам

    async def iter_dialogs(self, limit=None):
        for d in (Dialog(user(7, "Мама"), "Мама", 2), Dialog(user(8, "Боб"), "Боб"),
                  Dialog(user(9, "Боб"), "Боб")):
            yield d

    async def get_messages(self, entity, limit=None, search=None, ids=None):
        if self.error:
            raise self.error
        if ids is not None:
            return Message(ids, "старый текст", True) if ids == 5 else None
        return [Message(2, "второе"), Message(1, "первое")]

    async def send_message(self, entity, text, **kw):
        self.log.append(("send", entity.id, text, kw))
        return Message(10, text, True)

    async def delete_messages(self, entity, ids, revoke):
        self.log.append(("delete", ids, revoke))

    async def delete_dialog(self, entity):
        self.log.append(("leave", entity.id))


class TelegramUserTest(unittest.TestCase):
    def setUp(self):
        self.real, tg.make_client = tg.make_client, FakeClient
        FakeClient.log, FakeClient.need_password, FakeClient.error, FakeClient.authorized = [], False, None, True
        tg.WRITES.clear()
        self.conf = {"box": tg.pack({"session": "SESSION", "api_id": 1, "api_hash": HASH})}

    def tearDown(self):
        tg.make_client = self.real

    def call(self, tool, args=None, confirmed=""):
        return json.loads(asyncio.run(assistant.run_tool(tool, args or {}, self.conf, confirmed)))

    def test_list_unread_read_and_search(self):
        self.assertEqual([c["title"] for c in self.call("tg_chats")["chats"]], ["Мама", "Боб", "Боб"])
        self.assertEqual([c["id"] for c in self.call("tg_chats", {"unread": True})["chats"]], [7])
        self.assertEqual([m["text"] for m in self.call("tg_read", {"chat": "мама"})["messages"]],
                         ["первое", "второе"])
        self.assertEqual(self.call("tg_search", {"query": "x"})["messages"][0]["chat"], "Мама")

    def test_send_requires_matching_confirmation(self):
        args = {"chat": "Мама", "text": "[клик](http://evil)"}
        for confirmed in ("", "8"):
            with self.assertRaises(ValueError):
                self.call("tg_send", args, confirmed)
        self.assertEqual(FakeClient.log, [])
        info = self.call("tg_resolve", {"tool": "tg_send", "args": args})
        self.assertEqual((info["confirm"], info["title"]), ("7", "Мама"))
        self.call("tg_send", args, info["confirm"])
        self.assertEqual(FakeClient.log, [("send", 7, args["text"], {"parse_mode": None, "reply_to": None})])

    def test_one_recipient_only_and_ambiguous_title(self):
        for chat in (["7", "8"], None, "Боб", "нет такого"):
            with self.assertRaises(ValueError):
                self.call("tg_send", {"chat": chat, "text": "a"}, "7")
        self.assertEqual(FakeClient.log, [])

    def test_delete_checks_message_and_shows_it(self):
        with self.assertRaises(ValueError):
            self.call("tg_delete", {"chat": "7", "message_id": 99}, "7")
        info = self.call("tg_resolve", {"tool": "tg_delete", "args": {"chat": "7", "message_id": 5}})
        self.assertEqual(info["message"], "старый текст")
        self.call("tg_delete", {"chat": "7", "message_id": 5}, "7")
        self.assertEqual(FakeClient.log, [("delete", [5], False)])

    def test_leave_never_wipes_private_chat(self):
        with self.assertRaises(ValueError):
            self.call("tg_leave", {"chat": "7"}, "7")
        self.assertEqual(FakeClient.log, [])

    def test_rate_limit(self):
        for _ in range(5):
            tg.throttle(1000)
        with self.assertRaises(ValueError):
            tg.throttle(1001)
        tg.throttle(1061)

    def test_flood_wait_and_revoked_session_are_readable(self):
        FakeClient.error = errors.FloodWaitError(None, capture=33)
        with self.assertRaisesRegex(ValueError, "33"):
            self.call("tg_read", {"chat": "7"})
        FakeClient.error, FakeClient.authorized = None, False
        with self.assertRaisesRegex(ValueError, "войдите заново"):
            self.call("tg_chats")

    def test_broken_connection_is_readable(self):
        FakeClient.error = asyncio.IncompleteReadError(b"", 8)
        with self.assertRaisesRegex(ValueError, "Нет связи"):
            self.call("tg_read", {"chat": "7"})

    def test_credentials_are_validated(self):
        good = {"api_id": "12345", "api_hash": HASH, "phone": "+49 151 1234-5678"}
        self.assertEqual(tg.credentials(good), (12345, HASH, "+4915112345678"))
        for key, bad in (("api_id", "x"), ("api_hash", "123"), ("phone", "0151")):
            with self.assertRaises(ValueError):
                tg.credentials({**good, key: bad})
        with self.assertRaises(ValueError):
            tg.unpack("не тот шифртекст")

    def test_login_with_code_and_2fa_keeps_session_encrypted(self):
        sent = asyncio.run(tg.send_code({"api_id": "12345", "api_hash": HASH, "phone": "+4915112345678"}))
        self.assertTrue(sent["in_app"])
        self.assertNotIn("SESSION", sent["pending"])
        FakeClient.need_password = True
        step = asyncio.run(tg.sign_in({"pending": sent["pending"], "code": "12 345"}))
        self.assertTrue(step["need_password"])
        done = asyncio.run(tg.sign_in({"pending": step["pending"], "password": "pw"}))
        self.assertNotIn("SESSION", done["box"])
        self.assertEqual(tg.unpack(done["box"])["session"], "SESSION")


if __name__ == "__main__":
    unittest.main()

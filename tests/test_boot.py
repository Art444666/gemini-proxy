import asyncio
import unittest

import chat_store


class BootTest(unittest.TestCase):
    def test_current_chat_limit_and_empty(self):
        async def run():
            chat_store.STATE.pop("boot-u", None)
            self.assertIsNone(await chat_store.boot("boot-u"))
            st = chat_store._state("boot-u")
            st["index"] = {"chats": {"old": {"title": "a", "updated": 1}, "new": {"title": "b", "updated": 2}}}
            st["chats"]["new"] = {"messages": [{"role": "user", "content": str(i)} for i in range(50)]}
            st["loaded"].add("new")
            data = await chat_store.boot("boot-u")
            self.assertEqual((data["id"], data["total"], len(data["messages"])), ("new", 50, 40))
            st["chats"]["new"]["messages"] = [{"role": "user", "content": "x" * (chat_store.BOOT_LIMIT + 1)}]
            data = await chat_store.boot("boot-u")
            self.assertNotIn("messages", data)  # слишком большой чат страница запросит сама
            chat_store.STATE.pop("boot-u")

        asyncio.run(run())

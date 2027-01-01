import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main  # noqa: F401
import accounts
import agent
import chat_store
import models_policy


class ResumeModelTest(unittest.TestCase):
    def test_saved_model_wins(self):
        self.assertEqual(agent.resume_model(accounts.OWNER, {"model": "gemini-3.5-flash"}), "gemini-3.5-flash")

    def test_old_chat_without_model(self):
        self.assertEqual(agent.resume_model(accounts.OWNER, {}), models_policy.FREE_DEFAULT)

    def test_set_model_is_stored(self):
        async def go():
            meta = {}
            async def fake_index(uid):
                return {"chats": {"c": meta}}
            old, chat_store.load_index = chat_store.load_index, fake_index
            try:
                await chat_store.set_model("u-resume", "c", "gemini-3.5-flash")
            finally:
                chat_store.load_index = old
                chat_store.STATE.pop("u-resume", None)
            return meta
        self.assertEqual(asyncio.run(go()), {"model": "gemini-3.5-flash"})

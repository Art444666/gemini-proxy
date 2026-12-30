"""Кеш сессий и долгосрочная память."""
import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import anthropic_compat
import memory_store
import session_cache


class SessionCacheTest(unittest.TestCase):
    def test_session_is_stable_and_separate(self):
        body = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "привет"}]}
        longer = {"messages": body["messages"] + [{"role": "user", "content": "ещё"}]}
        one = session_cache.session_id({}, body, "owner")
        self.assertEqual(one, session_cache.session_id({}, longer, "owner"))
        self.assertNotEqual(one, session_cache.session_id({}, body, "other"))
        self.assertLessEqual(len(one), 64)

    def test_key_sticks_and_moves_after_failure(self):
        keys = ["a", "b", "c"]
        first = session_cache.order("sticky", keys)
        self.assertEqual(first, session_cache.order("sticky", keys))
        session_cache.remember("sticky", first[1])
        self.assertEqual(session_cache.order("sticky", keys)[0], first[1])
        self.assertEqual(sorted(session_cache.order("sticky", keys)), keys)
        self.assertEqual(session_cache.order("sticky", []), [])

    def test_hints_only_for_known_apis(self):
        hints = session_cache.hints
        self.assertEqual(hints("https://api.deepseek.com/v1", "x", "s"), {})
        self.assertEqual(hints("https://api.openai.com/v1", "x", "s"), {"prompt_cache_key": "s"})
        self.assertIn("cache_control", hints("https://openrouter.ai/api/v1", "anthropic/claude", "s"))
        self.assertNotIn("cache_control", hints("https://openrouter.ai/api/v1", "openai/gpt", "s"))

    def test_claude_code_prefix_and_usage(self):
        def system(cch):
            payload = {"system": [{"type": "text", "text": f"x-anthropic-billing-header: cch={cch};"},
                                  {"type": "text", "text": "Ты агент."}], "messages": []}
            return anthropic_compat._convert_messages(payload)[0]["content"]

        self.assertEqual(system("1"), system("2"))
        self.assertIn("Ты агент.", system("1"))
        usage = anthropic_compat._usage({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 80}})
        self.assertEqual((usage["input_tokens"], usage["cache_read_input_tokens"]), (20, 80))


class MemoryTest(unittest.TestCase):
    def run_action(self, uid="mem", **data):
        return asyncio.run(memory_store.run(data, uid))

    def test_save_search_delete(self):
        saved = self.run_action(action="save", text="Проект gemini-proxy на Render")["saved"]
        self.run_action(action="save", text="Любит тёмную тему")
        self.assertEqual(self.run_action(action="save", text="любит тёмную тему")["saved"]["text"], "Любит тёмную тему")
        found = self.run_action(action="search", query="что с проектом?")
        self.assertEqual([i["id"] for i in found["items"]], [saved["id"]])
        self.assertFalse(self.run_action(action="search", query="zzz")["matched"])
        self.assertEqual(len(self.run_action(action="list")["items"]), 2)
        self.assertEqual(self.run_action("stranger", action="list")["items"], [])
        self.run_action(action="delete", id=saved["id"])
        with self.assertRaises(ValueError):
            self.run_action(action="delete", id=saved["id"])

    def test_bad_input(self):
        for data in ({"action": "save"}, {"action": "save", "text": "x" * 1001}, {"action": "drop"}):
            with self.assertRaises(ValueError):
                self.run_action(**data)


if __name__ == "__main__":
    unittest.main()

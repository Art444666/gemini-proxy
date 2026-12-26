import asyncio
import unittest

import compact


def chat(n):
    roles = ("user", "assistant")
    return [{"role": "system", "content": "s"}] + [{"role": roles[i % 2], "content": f"m{i}"} for i in range(n)]


class CompactTest(unittest.TestCase):
    def setUp(self):
        compact._cache.clear()
        self.calls = []

    def run_compact(self, messages, answer="сводка"):
        async def summarize(text):
            self.calls.append(text)
            return answer
        return asyncio.run(compact.compact({"messages": messages}, summarize, 40, 20))["messages"]

    def test_short_chat_untouched(self):
        self.assertEqual(self.run_compact(chat(40)), chat(40))
        self.assertEqual(self.calls, [])

    def test_old_part_replaced_by_summary(self):
        out = self.run_compact(chat(45))
        self.assertEqual(out[0]["content"], "s")
        self.assertIn("сводка", out[1]["content"])
        self.assertEqual(out[2:], chat(45)[21:])

    def test_summary_is_cached_then_extended(self):
        self.run_compact(chat(45))
        self.run_compact(chat(47))
        self.assertEqual(len(self.calls), 1)
        self.run_compact(chat(61))
        self.assertEqual(len(self.calls), 2)
        self.assertIn("Прежняя сводка", self.calls[1])
        self.assertNotIn("m5\n", self.calls[1])

    def test_failure_keeps_everything(self):
        self.assertEqual(self.run_compact(chat(45), None), chat(45))

    def test_tool_answer_stays_with_its_call(self):
        messages = chat(45)
        messages[21] = {"role": "tool", "content": "r"}
        messages[20] = {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "run_bash"}}]}
        self.assertEqual(self.run_compact(messages)[2]["role"], "user")


if __name__ == "__main__":
    unittest.main()


class SearchCompressTest(unittest.TestCase):
    def test_summary_and_fallback(self):
        import asyncio
        import websearch
        result = {"answer": "x" * 50000, "sources": [{"title": "t", "url": "https://a.example"}]}

        async def good(text):
            return "факт [1]"

        async def bad(text):
            return None

        done = asyncio.run(websearch.compress(result, "q", good))
        self.assertIn("факт [1]", done["answer"])
        self.assertIn("https://a.example", done["answer"])
        self.assertEqual(len(asyncio.run(websearch.compress(result, "q", bad))["answer"]), websearch.RAW_LIMIT)

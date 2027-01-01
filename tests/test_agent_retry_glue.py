"""Ретрай: оборванный ответ + продолжение = полный ответ, клиент получает начало через prefix."""
import asyncio
import json
import unittest

import agent


def fake_run():
    return {"uid": "u", "chat_id": "c", "payload": {"retry": True}, "cancel": asyncio.Event(),
            "resumed": False, "events": [], "ids": 0, "event": asyncio.Event()}


class GlueScrapTest(unittest.TestCase):
    def test_content_glued(self):
        glue = {"content": "половина ответа, который оборв"}
        a, r, c = agent.glue_scrap(glue, "ался на середине", "", [])
        self.assertEqual(a, "половина ответа, который оборвался на середине")
        self.assertEqual(r, "")
        self.assertEqual(c, [])

    def test_reasoning_glued(self):
        glue = {"content": "", "reasoning": "мысль1"}
        a, r, c = agent.glue_scrap(glue, "ответ", "мысль2", [])
        self.assertEqual(a, "ответ")
        self.assertEqual(r, "мысль1\nмысль2")

    def test_calls_taken_from_glue_when_model_gave_none(self):
        glue = {"content": "", "tool_calls": [{"id": "x"}]}
        a, r, c = agent.glue_scrap(glue, "ок", "", [])
        self.assertEqual(c, [{"id": "x"}])

    def test_model_calls_win(self):
        glue = {"content": "a", "tool_calls": [{"id": "old"}]}
        a, r, c = agent.glue_scrap(glue, "b", "", [{"id": "new"}])
        self.assertEqual(c, [{"id": "new"}])
        self.assertEqual(a, "ab")

    def test_no_glue_passthrough(self):
        a, r, c = agent.glue_scrap(None, "a", "r", [{"id": "y"}])
        self.assertEqual((a, r, c), ("a", "r", [{"id": "y"}]))


class FullRetryFlowTest(unittest.TestCase):
    """Сценарий: попытка 1 выдала «полотен» и упала, попытка 2 дописала «це готово»."""
    def test_scrapped_then_continued_gives_full_answer(self):
        run = fake_run()
        scraps = {}
        agent.turn_with_retry.scraps = scraps
        scraps[id(run)] = {"content": "полотен", "reasoning": "дум", "tool_calls": []}

        # то, что делает turn_with_retry при ретрае: событие с prefix обрыва
        scrap = scraps.get(id(run))
        agent.emit(run, {"gateway_retry": {"attempt": 1, "wait_ms": 2000, "error": "обрыв", "reset": True,
                                           "prefix": ({"content": scrap.get("content") or "",
                                                       "reasoning": scrap.get("reasoning") or "",
                                                       "calls": scrap.get("tool_calls") or []}
                                                      if scrap else None)}}, "delta")
        data = json.loads(run["events"][0][1].decode().split("data: ", 1)[1])
        prefix = data["gateway_retry"]["prefix"]
        self.assertEqual(prefix["content"], "полотен")
        self.assertEqual(prefix["reasoning"], "дум")
        self.assertEqual(prefix["calls"], [])

        # клиент: reset по prefix, затем приходят новые дельты
        live = {"content": prefix["content"], "reasoning": prefix["reasoning"], "calls": prefix["calls"]}
        live["content"] += "це готово"
        self.assertEqual(live["content"], "полотенце готово")

        # сервер: model_turn берёт scrap и склеивает полный ответ для истории
        glue = scraps.pop(id(run))
        a, r, c = agent.glue_scrap(glue, "це готово", "", [])
        self.assertEqual(a, "полотенце готово")
        self.assertEqual(r, "дум")


if __name__ == "__main__":
    unittest.main()

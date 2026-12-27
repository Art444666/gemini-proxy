import unittest

from narration import HOLD, Narration


def text(s):
    return {"content": s}


class NarrationTest(unittest.TestCase):
    def test_comment_before_tool_call_becomes_reasoning(self):
        n = Narration(True)
        self.assertEqual(n.text(text("Сейчас посмотрю.")), [])
        self.assertEqual(n.call(), [{"reasoning_content": "Сейчас посмотрю."}])
        self.assertEqual(n.text(text(" И ещё")), [{"reasoning_content": " И ещё"}])
        self.assertEqual(n.flush(), [])

    def test_short_answer_is_flushed_at_the_end(self):
        n = Narration(True)
        n.text(text("Да."))
        self.assertEqual(n.flush(), [text("Да.")])

    def test_long_answer_streams_and_medium_comment_is_retracted(self):
        n = Narration(True)
        long = "а" * (HOLD + 1)
        self.assertEqual(n.text(text(long)), [text(long)])
        self.assertEqual(n.text(text("б")), [text("б")])
        self.assertEqual(n.call(), [{"narration": True}])

    def test_code_is_never_retracted(self):
        n = Narration(True)
        n.text(text("```py\n" + "x" * HOLD + "\n```"))
        self.assertEqual(n.call(), [])

    def test_disabled_passes_everything(self):
        n = Narration(False)
        self.assertEqual(n.text(text("a")), [text("a")])
        self.assertEqual(n.call(), [])


if __name__ == "__main__":
    unittest.main()

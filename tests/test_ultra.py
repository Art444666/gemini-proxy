import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main


def run(effort, messages, model="gemini-3.5-flash"):
    return main.process_reasoning_and_sandbox({"model": model, "reasoning_effort": effort, "messages": messages})


class UltraTest(unittest.TestCase):
    def test_prompt_added_once(self):
        body = run("ultra", [{"role": "user", "content": "сделай красиво"}])
        body = main.process_reasoning_and_sandbox(body)
        self.assertEqual(body["messages"][0]["content"].count(main.ULTRA_MARK), 1)

    def test_keeps_user_system_prompt(self):
        for content in ("моё", [{"type": "text", "text": "моё"}], "", None):
            body = run("ultra", [{"role": "system", "content": content}])
            text = str(body["messages"][0]["content"])
            self.assertIn(main.ULTRA_MARK, text)
            if content:
                self.assertIn("моё", text)

    def test_other_levels_untouched(self):
        body = run("high", [{"role": "user", "content": "x"}])
        self.assertEqual(len(body["messages"]), 1)

    def test_thinking_config(self):
        for model, key, value in (("gemini-3.5-flash", "thinkingLevel", "high"),
                                  ("gemini-2.5-pro", "thinkingBudget", 32768),
                                  ("gemini-2.5-flash-lite", "thinkingBudget", 24576)):
            _, native = main.convert_to_native(run("ultra", [{"role": "user", "content": "x"}], model))
            config = native["generationConfig"]["thinkingConfig"]
            self.assertEqual(config[key], value)
            self.assertIn(main.ULTRA_MARK, native["systemInstruction"]["parts"][0]["text"])

    def test_google_never_gets_ultra(self):
        self.assertEqual(main.compat_effort("ultra"), "high")
        self.assertEqual(main.compat_effort("low"), "low")


if __name__ == "__main__":
    unittest.main()

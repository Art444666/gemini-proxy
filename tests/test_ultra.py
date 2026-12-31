import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import effort
import main


def run(level, messages, model="gemini-3.5-flash"):
    return main.process_reasoning_and_sandbox({"model": model, "reasoning_effort": level, "messages": messages})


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

    def test_developer_prompt_reaches_gemini(self):
        body = run("ultra", [{"role": "developer", "content": "моё"}, {"role": "user", "content": "x"}])
        _, native = main.convert_to_native(body)
        text = native["systemInstruction"]["parts"][0]["text"]
        self.assertIn("моё", text)
        self.assertIn(main.ULTRA_MARK, text)

    def test_directive_names_real_tools(self):
        def directive(*names):
            body = main.process_reasoning_and_sandbox({
                "messages": [{"role": "user", "content": "x"}],
                "tools": [{"type": "function", "function": {"name": n}} for n in names] + [{"function": None}]})
            body = main.process_reasoning_and_sandbox(body)
            return body["messages"][0]["content"]

        self.assertIn("'python'", directive("python"))
        self.assertNotIn("send_file", directive("python"))
        self.assertIn("send_file", directive("run_bash", "send_file"))
        self.assertEqual(directive("web_search").count("web_search"), 1)

    def test_thinking_config(self):
        for model, key, value in (("gemini-3.5-flash", "thinkingLevel", "high"),
                                  ("gemini-2.5-pro", "thinkingBudget", 32768),
                                  ("gemini-2.5-flash-lite", "thinkingBudget", 24576)):
            _, native = main.convert_to_native(run("ultra", [{"role": "user", "content": "x"}], model))
            config = native["generationConfig"]["thinkingConfig"]
            self.assertEqual(config[key], value)
            self.assertIn(main.ULTRA_MARK, native["systemInstruction"]["parts"][0]["text"])

    def test_levels_per_model(self):
        cases = {"gemini-2.5-pro": ["low", "medium", "high"],
                 "gemini-2.5-flash": ["disabled", "low", "medium", "high"],
                 "gemini-3.5-flash-lite": ["minimal", "low", "medium", "high"],
                 "gemini-3-flash-preview": ["minimal", "low", "medium", "high"],
                 "gemini-3.8-flash": ["low", "medium", "high"],
                 "gemini-3.1-pro-preview": ["low", "medium", "high"],
                 "gemini-4-neon": ["low", "medium", "high", "xhigh"],
                 "gemini-2.0-flash": [], "gemma-3-27b-it": [], "test/gemini-3": []}
        for model, expected in cases.items():
            self.assertEqual(effort.levels(model), expected, model)

    def test_unsupported_level_is_clamped(self):
        self.assertEqual(effort.thinking_config("gemini-3.8-flash", "minimal")["thinkingLevel"], "low")
        self.assertEqual(effort.thinking_config("gemini-3.5-flash", "xhigh")["thinkingLevel"], "high")
        self.assertEqual(effort.thinking_config("gemini-4-neon", "ultra")["thinkingLevel"], "xhigh")
        self.assertEqual(effort.thinking_config("gemini-2.5-flash", "disabled")["thinkingBudget"], 0)
        self.assertEqual(effort.thinking_config("gemini-2.5-pro", "disabled")["thinkingBudget"], 1024)
        self.assertEqual(effort.thinking_config("gemini-3.8-flash", None), {"includeThoughts": True})

    def test_compat_values(self):
        self.assertEqual(effort.compat("gemini-4-neon", "ultra"), "high")
        self.assertEqual(effort.compat("gemini-4-neon", "xhigh"), "high")
        self.assertEqual(effort.compat("gemini-2.5-flash", "disabled"), "none")
        self.assertEqual(effort.compat("gemini-3.8-flash", "disabled"), "low")
        self.assertIsNone(effort.compat("gemma-3-27b-it", "ultra"))


if __name__ == "__main__":
    unittest.main()

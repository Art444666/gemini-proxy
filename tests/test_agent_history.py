import agent


def test_interrupted_tool_call_gets_result():
    history = [{"role": "user", "content": "a"},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
               {"role": "tool", "tool_call_id": "c1", "content": "ok"},
               {"role": "user", "content": "b"},
               {"role": "tool", "tool_call_id": "lost", "content": "x"}]
    out = agent.build_messages("s", history, "")[1:]
    assert [m.get("tool_call_id") for m in out if m["role"] == "tool"] == ["c1", "c2"]
    assert out[-1] == {"role": "user", "content": "b"}

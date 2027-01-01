import asyncio

import accounts
import usage


def test_limits_and_stats():
    async def run():
        accounts.USERS["u1"] = {"name": "friend", "plan": "free", "tokens": 100}
        usage.DATA.clear()
        body = {"messages": [{"role": "user", "content": "hi"}]}
        refusal, ticket = await usage.admit("u1", body)
        assert refusal is None and ticket["turn"]
        usage.finish("u1", "m", body, ticket, [b'data: {"usage":{"prompt_tokens":5,"completion_tokens":7}}\n\n'])
        tool = {"messages": [{"role": "tool", "content": "ok"}]}
        assert (await usage.admit("u1", tool))[1]["turn"] is False  # шаги инструментов не тратят лимит
        usage._record("u1").update(today=usage.MIN_TURNS, used=100)  # гарантированные ходы и лимит потрачены
        assert (await usage.admit("u1", body))[0]
        s = usage.stats("u1")
        assert (s["today"], s["tin"], s["tout"], s["models"]["m"]["n"]) == (usage.MIN_TURNS, 5, 7, 1)
        assert usage.limit_of(accounts.OWNER) is None
        accounts.USERS.pop("u1")

    asyncio.run(run())


def test_encrypted_replaces_plain():
    import sync_store
    old = {"chats": {"a": {"updated": 5, "title": "secret"}}, "memory": {"v": "plain", "t": 3}}
    new = {"chats": {"a": {"updated": 5, "e2e": "e2:x"}}, "memory": {"v": "e2:y", "t": 3}}
    result = sync_store.merge(old, new)
    assert "title" not in result["chats"]["a"] and result["memory"]["v"] == "e2:y"

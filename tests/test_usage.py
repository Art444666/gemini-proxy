import asyncio

import accounts
import usage


def test_limits_and_stats():
    async def run():
        accounts.USERS["u1"] = {"name": "friend", "plan": "free", "limit": 1}
        usage.DATA.clear()
        body = {"messages": [{"role": "user", "content": "hi"}]}
        assert await usage.admit("u1", body) == (None, True)
        usage.finish("u1", "m", body, True, [b'data: {"usage":{"prompt_tokens":5,"completion_tokens":7}}\n\n'])
        tool = {"messages": [{"role": "tool", "content": "ok"}]}
        assert await usage.admit("u1", tool) == (None, False)  # шаги инструментов не тратят лимит
        assert (await usage.admit("u1", body))[0]
        s = usage.stats("u1")
        assert (s["today"], s["tin"], s["tout"], s["models"]["m"]["n"]) == (1, 5, 7, 1)
        assert usage.limit_of(accounts.OWNER) is None
        accounts.USERS.pop("u1")

    asyncio.run(run())


def test_encrypted_replaces_plain():
    import sync_store
    old = {"chats": {"a": {"updated": 5, "title": "secret"}}, "memory": {"v": "plain", "t": 3}}
    new = {"chats": {"a": {"updated": 5, "e2e": "e2e:x"}}, "memory": {"v": "e2e:y", "t": 3}}
    result = sync_store.merge(old, new)
    assert "title" not in result["chats"]["a"] and result["memory"]["v"] == "e2e:y"

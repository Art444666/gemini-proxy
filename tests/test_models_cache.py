import asyncio
import unittest

import httpx

import providers


class ModelsCacheTest(unittest.TestCase):
    def test_success_cached_failure_not_cached(self):
        calls, status = [], [500]

        def handler(request):
            calls.append(1)
            return httpx.Response(status[0], json={"data": [{"id": "m1"}]})

        provider = {"url": "https://cache.test/v1", "keys": ["k"], "models": []}

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                async def get(fresh=False):
                    return [m["id"] for m in await providers._fetch_models(client, "cachetest", provider, fresh)]
                self.assertEqual(await get(), [])
                status[0] = 200
                self.assertEqual(await get(), ["cachetest/m1"])  # сбой не запомнен
                self.assertEqual(await get(), ["cachetest/m1"])
                self.assertEqual(len(calls), 2)  # третий раз из кеша
                await get(fresh=True)
                self.assertEqual(len(calls), 3)

        asyncio.run(run())

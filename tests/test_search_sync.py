import asyncio
import os
import unittest

import httpx

os.environ.setdefault("APP_PASSWORD", "pass1234")

import sync_store
import websearch

RSS = """<rss><channel><item><title>B</title><link>https://example.com/b</link>
<description>About B</description></item></channel></rss>"""


class SearchTest(unittest.TestCase):
    def test_rss_and_merge(self):
        rss = websearch.parse_rss(RSS)
        other = [{"url": "https://example.com/a"}, {"url": "https://example.com/b/"}]
        self.assertEqual([i["url"] for i in websearch.merge([other, rss])],
                         ["https://example.com/a", "https://example.com/b"])

    def test_search_reads_pages_and_survives_failed_engines(self):
        def handler(request):
            host = request.url.host
            if host == "www.bing.com":
                return httpx.Response(200, text=RSS)
            if host == "example.com":
                return httpx.Response(200, html="<p>Page body text</p><script>x()</script>")
            return httpx.Response(403)

        real, check = httpx.AsyncClient, websearch.check_public
        async def public(url):
            pass
        websearch.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        websearch.check_public = public
        try:
            result = asyncio.run(websearch.search("q"))
        finally:
            websearch.httpx.AsyncClient, websearch.check_public = real, check
        self.assertIn("Page body text", result["answer"])
        self.assertNotIn("x()", result["answer"])
        self.assertEqual(result["engines"]["bing"], 1)
        self.assertEqual(result["errors"]["wikipedia"], "403")

    def test_internal_addresses_are_refused(self):
        for url in ("https://127.0.0.1/", "https://169.254.169.254/", "http://example.com/"):
            with self.assertRaises(ValueError):
                asyncio.run(websearch.read_url(url))


class SyncTest(unittest.TestCase):
    def test_tokens_are_encrypted_and_newer_wins(self):
        def device(token, t):
            return {"secrets": {"v": '[{"name":"u","token":"%s","t":%d}]' % (token, t), "t": 0}}
        stored = sync_store.merge(sync_store.merge({}, device("new", 2)), device("old", 1))
        sealed = sync_store.seal(stored)
        self.assertNotIn("new", str(sealed["secrets"]))
        self.assertIn('"new"', sync_store.unseal(sealed)["secrets"]["v"])
        self.assertNotIn('"old"', stored["secrets"]["v"])


if __name__ == "__main__":
    unittest.main()

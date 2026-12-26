import unittest

from fastapi.testclient import TestClient

import auth
import share
from main import app


class ShareTest(unittest.TestCase):
    def test_public_read_only_and_off(self):
        client = TestClient(app, base_url="https://testserver")
        sid = share.share_id("c1")
        share.MEMORY[sid] = {"title": "<script>x</script>", "messages": [{"role": "user", "content": "<b>hi</b>"}]}
        page = client.get(f"/s/{sid}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<script>", page.text)
        self.assertNotIn("<b>", page.text)
        self.assertEqual(client.delete("/share/c1").status_code, 401)
        self.assertEqual(client.put("/share/c1", json={"messages": []}).status_code, 401)
        self.assertEqual(client.get("/s/" + "0" * 40).status_code, 404)
        share.MEMORY.clear()
        self.assertEqual(client.get(f"/s/{sid}").status_code, 404)

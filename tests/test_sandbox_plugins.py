import io
import json
import os
import tempfile
import unittest
import zipfile

import plugins
import sandbox_store


def put(root, name, text):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)


class SandboxStoreTest(unittest.TestCase):
    def test_round_trip_without_links_and_junk(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst, \
                tempfile.TemporaryDirectory() as outside:
            put(src, "a/b.txt", "hi")
            put(src, "node_modules/x.js", "junk")
            put(outside, "secret", "s")
            os.symlink(os.path.join(outside, "secret"), os.path.join(src, "link"))
            os.symlink(outside, os.path.join(src, "dirlink"))
            data, digest = sandbox_store.pack(src)
            self.assertEqual(zipfile.ZipFile(io.BytesIO(data)).namelist(), ["a/b.txt"])
            sandbox_store.unpack(data, dst)
            self.assertEqual(sandbox_store.pack(dst)[1], digest)

    def test_unpack_stays_inside_and_keeps_existing(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("../evil", "x")
            archive.writestr("keep", "new")
        with tempfile.TemporaryDirectory() as top:
            root = os.path.join(top, "box")
            put(root, "keep", "old")
            sandbox_store.unpack(buffer.getvalue(), root)
            self.assertFalse(os.path.exists(os.path.join(top, "evil")))
            with open(os.path.join(root, "keep")) as handle:
                self.assertEqual(handle.read(), "old")


class HooksTest(unittest.TestCase):
    def test_hooks_and_scripts_are_read(self):
        buffer = io.BytesIO()
        hooks = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "bash ${CLAUDE_PLUGIN_ROOT}/scripts/check.sh"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}}
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("hooks/hooks.json", json.dumps(hooks))
            archive.writestr("scripts/check.sh", "exit 0")
        result = plugins.parse(buffer.getvalue(), "demo")
        self.assertEqual([h["event"] for h in result["hooks"]], ["PreToolUse"])
        self.assertEqual(result["hookFiles"], {"scripts/check.sh": "exit 0"})
        self.assertEqual(len(result["skipped"]), 1)


if __name__ == "__main__":
    unittest.main()

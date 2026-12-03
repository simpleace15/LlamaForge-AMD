"""Tests for the app version stamp + /api/version (GHCR publish companion)."""
import conftest_paths  # noqa: F401
import json
import os
import tempfile
import unittest

import routes


class VersionStampTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = os.environ.get("LLAMAFORGE_VERSION_FILE")

    def tearDown(self):
        if self._orig is None:
            os.environ.pop("LLAMAFORGE_VERSION_FILE", None)
        else:
            os.environ["LLAMAFORGE_VERSION_FILE"] = self._orig
        self._tmp.cleanup()

    def _stamp(self, data):
        p = os.path.join(self._tmp.name, ".version.json")
        with open(p, "w") as f:
            json.dump(data, f)
        os.environ["LLAMAFORGE_VERSION_FILE"] = p
        return p

    def test_image_stamp(self):
        import version
        self._stamp({"git_sha": "5ad3979abc", "built_at": "2026-12-03T05:00:00Z",
                     "llamacpp_ref": "b12938"})
        d = version.read()
        self.assertEqual(d["version"], "5ad3979")
        self.assertEqual(d["mode"], "image")
        self.assertEqual(d["llamacpp_ref"], "b12938")

    def test_source_fallback(self):
        import version
        os.environ["LLAMAFORGE_VERSION_FILE"] = os.path.join(
            self._tmp.name, "missing.json")
        d = version.read()
        self.assertEqual(d["version"], "dev")
        self.assertEqual(d["mode"], "source")

    def test_endpoint_serves_stamp(self):
        import version  # noqa: F401
        self._stamp({"git_sha": "1234abcabc"})
        st, data = routes.get_version(None)
        self.assertEqual(st, 200)
        self.assertEqual(data["version"], "1234abc")
        self.assertEqual(data["mode"], "image")


if __name__ == "__main__":
    unittest.main()

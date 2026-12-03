"""Fork wiring tests for the recipes port (module tests are upstream's)."""
import conftest_paths  # noqa: F401
import json
import unittest
from unittest import mock

import config
import routes
from routes import ApiError


_RECIPE = {
    "llamaforge_recipe": 1,
    "name": "voice quick",
    "model": {"id": "any", "file": "voice-model.gguf",
              "hf_repo": "someone/voice-gguf"},
    "settings": {"ctx-size": "16384", "temp": "0.3",
                 "evil-thing": "/etc/passwd", "threads": "4"},
}


class _Req:
    def __init__(self, body):
        self.body = body


class RecipesRoutesTest(unittest.TestCase):
    def setUp(self):
        self._saved = (config.load().get("presets") or {}).copy()

    def tearDown(self):
        config.update({"presets": self._saved})

    def test_import_saves_allowed_knobs_as_preset(self):
        with mock.patch.object(routes, "schema", return_value=None):
            st, data = routes.post_recipes_import(_Req({"recipe": _RECIPE}))
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])
        self.assertIn("voice quick", (config.load().get("presets") or {}))
        saved = config.load()["presets"]["voice quick"]
        self.assertEqual(saved.get("ctx-size"), "16384")
        self.assertEqual(saved.get("temp"), "0.3")
        self.assertNotIn("evil-thing", saved)          # not allowlisted
        self.assertNotIn("threads", saved)             # machine-specific
        self.assertEqual(data["dropped"], ["evil-thing", "threads"])

    def test_import_rejects_garbage(self):
        with mock.patch.object(routes, "schema", return_value=None):
            with self.assertRaises(ApiError) as ctx:
                routes.post_recipes_import(_Req({"recipe": {"nope": 1}}))
        self.assertEqual(ctx.exception.status, 400)

    def test_export_round_trips(self):
        config.update({"presets": {"voice quick": {"ctx-size": "16384"}}})
        with mock.patch.object(routes, "schema", return_value=None):
            st, data = routes.post_recipes_export(
                _Req({"name": "voice quick", "model_id": "m-voice",
                      "model_path": "/models/x/someone--voice-gguf/q4.gguf"}))
        self.assertEqual(st, 200)
        r = data["recipe"]
        self.assertEqual(r["llamaforge_recipe"], 1)
        self.assertEqual(r["settings"]["ctx-size"], "16384")
        self.assertEqual(r["model"]["hf_repo"], "someone/voice-gguf")

    def test_export_unknown_preset_404(self):
        with self.assertRaises(ApiError) as ctx:
            routes.post_recipes_export(_Req({"name": "ghost"}))
        self.assertEqual(ctx.exception.status, 404)


if __name__ == "__main__":
    unittest.main()

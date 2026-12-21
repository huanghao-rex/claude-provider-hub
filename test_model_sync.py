import json
import os
import stat
import tempfile
import unittest

import model_sync


class TestModelSync(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_file = os.path.join(self.tmpdir.name, "models_cache.json")
        self.registry_file = os.path.join(self.tmpdir.name, "providers.json")
        with open(self.registry_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "providers": [
                        {
                            "id": "agy",
                            "default_model": "gemini-3.8-flash-high",
                            "models": ["gemini-3.8-flash-high"],
                        },
                        {
                            "id": "codex",
                            "default_model": "gpt-5.4",
                            "models": ["gpt-5.4"],
                        },
                    ]
                },
                f,
            )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_sync_agy_parses_cli_and_respects_ttl(self):
        fake_agy = os.path.join(self.tmpdir.name, "fake-agy")
        with open(fake_agy, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/sh\n"
                "echo 'Fetching models...'\n"
                "printf 'gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n'\n"
                "printf 'gemini-5-new-xhigh\tGemini 5 New (XHigh)\n'\n"
            )
        os.chmod(fake_agy, os.stat(fake_agy).st_mode | stat.S_IXUSR)

        entry = model_sync.sync_provider(
            "agy",
            force=True,
            registry_path=self.registry_file,
            cache_path=self.cache_file,
            agy_bin=fake_agy,
        )
        self.assertIsNotNone(entry)
        self.assertEqual(entry["verification"], "unverified")
        self.assertEqual(entry["selection_basis"], "model-list-sync-only")
        ids = [m["id"] for m in entry["models"]]
        self.assertEqual(ids, ["gemini-3.8-flash-high", "gemini-5-new-xhigh"])

        entry2 = model_sync.sync_provider(
            "agy",
            force=False,
            registry_path=self.registry_file,
            cache_path=self.cache_file,
            agy_bin="/nonexistent/agy",
        )
        self.assertEqual(entry2["models"], entry["models"])

        picker = model_sync.build_model_picker(
            "agy", registry_path=self.registry_file, cache_path=self.cache_file
        )
        self.assertNotIn("verification", picker)
        self.assertNotIn("selection_basis", picker)
        picker_ids = [opt["model"] for opt in picker["options"]]
        self.assertEqual(picker_ids, ["gemini-3.8-flash-high", "gemini-5-new-xhigh"])

    def test_sync_codex_reads_models_cache_json(self):
        codex_cache = os.path.join(self.tmpdir.name, "codex_models_cache.json")
        with open(codex_cache, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "models": [
                        {"slug": "gpt-5.6-codex", "display_name": "GPT-5.6 Codex", "visibility": "list"},
                        {"slug": "gpt-hidden", "display_name": "Hidden", "visibility": "hide"},
                    ]
                },
                f,
            )

        entry = model_sync.sync_provider(
            "codex",
            force=True,
            registry_path=self.registry_file,
            cache_path=self.cache_file,
            codex_cache_path=codex_cache,
        )
        self.assertEqual([m["id"] for m in entry["models"]], ["gpt-5.6-codex"])
        self.assertEqual(
            model_sync.get_default_model("codex", registry_path=self.registry_file, cache_path=self.cache_file),
            "gpt-5.6-codex",
        )

    def test_fallback_to_registry_when_cache_missing(self):
        models = model_sync.get_provider_models(
            "agy", registry_path=self.registry_file, cache_path=self.cache_file
        )
        self.assertEqual(models, ["gemini-3.8-flash-high"])


if __name__ == "__main__":
    unittest.main()

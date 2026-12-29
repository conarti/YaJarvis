import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("telegram_offline_build", ROOT / "build.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


class OfflineBuildTests(unittest.TestCase):
    def test_exact_reproducible_archive_and_policy_metadata(self):
        first, expected = build.build()
        second, _ = build.build()
        self.assertEqual(first, second)
        self.assertEqual(build.sha(first), expected["zip_sha256"])
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            self.assertEqual(archive.namelist(), list(build.FILES))
            self.assertTrue(all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist()))
            self.assertTrue(all(info.date_time == (2026, 1, 1, 0, 0, 0) for info in archive.infolist()))
            manifest = json.loads(archive.read("plugin.json"))
            self.assertEqual(manifest["version"], "1.1.0-neon.1")
            settings = {item["key"]: item for item in manifest["settings"]}
            self.assertIn("receive_updates", settings)
            self.assertFalse(settings["bot_token"].get("default"))
            self.assertFalse(settings["allowed_users"].get("default"))

    def test_modified_base_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            base = build.REPO / "jarvis/core/src/plugins/testdata/telegram"
            for name in build.FILES:
                (directory / name).write_bytes((base / name).read_bytes())
            (directory / "main.lua").write_bytes((directory / "main.lua").read_bytes() + b"\n-- changed\n")
            with self.assertRaisesRegex(ValueError, "Base fixture digest"):
                build.build(directory)

    def test_changed_official_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unverified.zip"
            path.write_bytes(b"not an official release")
            with self.assertRaisesRegex(ValueError, "Official ZIP digest"):
                build.build(official_zip=path)

    def test_patch_paths_and_context_are_strict(self):
        with self.assertRaises(ValueError):
            build.apply_patch({"main.lua": b"base\n"}, b"--- a/../settings.json\n+++ b/../settings.json\n")
        with self.assertRaises(ValueError):
            build.apply_patch({"main.lua": b"base\n"}, b"--- a/main.lua\n+++ b/main.lua\n@@ -1 +1 @@\n-different\n+new\n")


if __name__ == "__main__":
    unittest.main()

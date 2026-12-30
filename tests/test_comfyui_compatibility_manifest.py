import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "compatibility" / "comfyui-version.json"
VERSION_PATTERN = re.compile(r"^(0|[1-9]\\d*)\\.(0|[1-9]\\d*)\\.(0|[1-9]\\d*)$")


class ComfyUICompatibilityManifestTests(unittest.TestCase):
    def test_manifest_is_valid_json_object_with_exact_schema(self):
        with CONFIG_PATH.open("r", encoding="utf-8") as manifest_file:
            manifest = json.load(manifest_file)

        self.assertIsInstance(manifest, dict)
        self.assertEqual(
            set(manifest),
            {"comfyui_version", "bundle_version"},
        )

    def test_versions_are_non_empty_three_part_versions(self):
        with CONFIG_PATH.open("r", encoding="utf-8") as manifest_file:
            manifest = json.load(manifest_file)

        for field in ("comfyui_version", "bundle_version"):
            with self.subTest(field=field):
                value = manifest[field]
                self.assertIsInstance(value, str)
                self.assertRegex(value, VERSION_PATTERN)


if __name__ == "__main__":
    unittest.main()

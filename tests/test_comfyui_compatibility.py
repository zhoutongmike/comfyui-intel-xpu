import json
import tempfile
import unittest
from pathlib import Path

from scripts.comfyui_compatibility import (
    check_comfyui_compatibility,
    classify_comfyui_version,
    load_compatibility_manifest,
    parse_stable_version,
)


class StableVersionParsingTests(unittest.TestCase):
    def test_parses_numeric_components(self):
        self.assertEqual(parse_stable_version("0.50.12"), (0, 50, 12))

    def test_rejects_non_stable_or_non_canonical_versions(self):
        for value in ("", "0.50", "v0.50.0", "0.50.0rc1", "00.50.0", "0.050.0"):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    parse_stable_version(value)


class CompatibilityClassificationTests(unittest.TestCase):
    def test_equal_version_is_verified(self):
        self.assertEqual(
            classify_comfyui_version("0.49.0", "0.49.0"),
            "verified",
        )

    def test_newer_version_uses_numeric_comparison(self):
        self.assertEqual(
            classify_comfyui_version("0.10.0", "0.9.0"),
            "newer_unverified",
        )

    def test_older_version_is_not_assumed_verified(self):
        self.assertEqual(
            classify_comfyui_version("0.48.9", "0.49.0"),
            "older_unverified",
        )

    def test_invalid_installed_or_verified_version_is_rejected(self):
        for installed, verified in (
            ("main", "0.49.0"),
            ("0.49.0", "latest"),
        ):
            with self.subTest(installed=installed, verified=verified):
                with self.assertRaises(RuntimeError):
                    classify_comfyui_version(installed, verified)


class CompatibilityManifestTests(unittest.TestCase):
    def write_manifest(self, directory, payload):
        path = Path(directory) / "comfyui-version.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_loads_valid_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(
                directory,
                {"comfyui_version": "0.49.0", "bundle_version": "0.1.0"},
            )
            self.assertEqual(
                load_compatibility_manifest(path),
                {"comfyui_version": "0.49.0", "bundle_version": "0.1.0"},
            )

    def test_rejects_missing_or_extra_fields(self):
        invalid_payloads = (
            {"comfyui_version": "0.49.0"},
            {
                "comfyui_version": "0.49.0",
                "bundle_version": "0.1.0",
                "extra": True,
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            for index, payload in enumerate(invalid_payloads):
                with self.subTest(payload=payload):
                    path = Path(directory) / f"manifest-{index}.json"
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(RuntimeError):
                        load_compatibility_manifest(path)

    def test_rejects_invalid_bundle_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(
                directory,
                {"comfyui_version": "0.49.0", "bundle_version": "not-a-version"},
            )
            with self.assertRaisesRegex(RuntimeError, "bundle_version"):
                load_compatibility_manifest(path)

    def test_check_returns_status_and_manifest_context(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(
                directory,
                {"comfyui_version": "0.49.0", "bundle_version": "0.1.0"},
            )
            self.assertEqual(
                check_comfyui_compatibility("0.50.0", path),
                {
                    "status": "newer_unverified",
                    "installed_version": "0.50.0",
                    "verified_version": "0.49.0",
                    "bundle_version": "0.1.0",
                },
            )


if __name__ == "__main__":
    unittest.main()

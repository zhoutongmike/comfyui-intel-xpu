from __future__ import annotations

import json
import unittest
from dataclasses import dataclass

from scripts.installed_artifacts import (
    PROVENANCE_SCHEMA_VERSION,
    collect_installed_artifacts,
)


@dataclass
class FakeDistribution:
    name: str
    version: str
    direct_url: str | None = None
    read_error: Exception | None = None

    @property
    def metadata(self):
        return {"Name": self.name}

    def read_text(self, filename):
        if filename != "direct_url.json":
            return None
        if self.read_error:
            raise self.read_error
        return self.direct_url


def direct_url_with_hash(digest: str) -> str:
    return json.dumps({
        "url": "file:///somewhere/package.whl",
        "archive_info": {
            "hash": f"sha256={digest}",
            "hashes": {"sha256": digest},
        },
    })


class InstalledArtifactCollectorTests(unittest.TestCase):
    def test_collects_versions_and_recorded_hashes(self):
        digest = "a" * 64
        result = collect_installed_artifacts([
            FakeDistribution("Comfy_Aimdo", "0.6.2", direct_url_with_hash(digest)),
            FakeDistribution("comfy-kitchen", "0.2.41"),
        ])

        self.assertEqual(result["schema_version"], PROVENANCE_SCHEMA_VERSION)
        self.assertEqual(result["installed_versions"]["comfy-aimdo"], "0.6.2")
        self.assertEqual(result["installed_versions"]["comfy-kitchen"], "0.2.41")
        self.assertEqual(result["installed_artifact_hashes"], {"comfy-aimdo": digest})
        self.assertEqual(
            result["provenance"]["comfy-aimdo"]["status"],
            "archive_sha256_recorded",
        )
        self.assertEqual(
            result["provenance"]["comfy-kitchen"]["status"],
            "missing_direct_url",
        )

    def test_supports_hashes_map_without_legacy_hash(self):
        digest = "b" * 64
        payload = json.dumps({
            "url": "https://example.invalid/package.whl",
            "archive_info": {"hashes": {"sha256": digest}},
        })
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", payload)
        ])
        self.assertEqual(result["installed_artifact_hashes"]["demo"], digest)

    def test_supports_legacy_hash_field(self):
        digest = "c" * 64
        payload = json.dumps({
            "url": "https://example.invalid/package.whl",
            "archive_info": {"hash": f"sha256={digest}"},
        })
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", payload)
        ])
        self.assertEqual(result["installed_artifact_hashes"]["demo"], digest)

    def test_missing_archive_hash_is_explicit(self):
        payload = json.dumps({"url": "https://example.invalid/source"})
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", payload)
        ])
        self.assertNotIn("demo", result["installed_artifact_hashes"])
        self.assertEqual(
            result["provenance"]["demo"]["status"],
            "missing_archive_info",
        )

    def test_invalid_json_is_explicit(self):
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", "{not-json")
        ])
        self.assertEqual(result["provenance"]["demo"]["status"], "invalid_direct_url")

    def test_invalid_hash_is_not_accepted(self):
        payload = json.dumps({
            "archive_info": {"hashes": {"sha256": "xyz"}}
        })
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", payload)
        ])
        self.assertNotIn("demo", result["installed_artifact_hashes"])
        self.assertEqual(
            result["provenance"]["demo"]["status"],
            "invalid_archive_hash",
        )

    def test_conflicting_hash_fields_are_rejected(self):
        payload = json.dumps({
            "archive_info": {
                "hash": "sha256=" + "d" * 64,
                "hashes": {"sha256": "e" * 64},
            }
        })
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", payload)
        ])
        self.assertNotIn("demo", result["installed_artifact_hashes"])
        self.assertEqual(
            result["provenance"]["demo"]["status"],
            "conflicting_archive_hashes",
        )

    def test_unreadable_direct_url_is_explicit(self):
        result = collect_installed_artifacts([
            FakeDistribution("demo", "1.0", read_error=OSError("denied"))
        ])
        self.assertEqual(
            result["provenance"]["demo"]["status"],
            "unreadable_direct_url",
        )

    def test_duplicate_canonical_names_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            collect_installed_artifacts([
                FakeDistribution("demo-pkg", "1.0"),
                FakeDistribution("demo_pkg", "1.1"),
            ])


if __name__ == "__main__":
    unittest.main()

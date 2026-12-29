from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.managed_baseline import (
    build_managed_artifact_baseline,
    managed_baseline_digest,
    read_managed_artifact_baseline_payload,
    validate_managed_artifact_baseline,
    write_managed_artifact_baseline,
)


def sample_baseline(version="1.0.0", digest="a" * 64, url=None):
    filename = f"demo-{version}-py3-none-any.whl"
    return build_managed_artifact_baseline(
        [{
            "name": "demo",
            "version": version,
            "filename": filename,
            "url": url or f"https://example.invalid/{filename}",
            "sha256": digest,
        }],
        bundle_version="0.1.0",
    )


class ManagedBaselineTests(unittest.TestCase):
    def test_build_normalizes_records_and_sorts_names(self):
        baseline = build_managed_artifact_baseline(
            [
                {"name": "z-demo", "version": "1.0", "filename": "z_demo-1.0.whl",
                 "url": "https://example.invalid/z_demo-1.0.whl", "sha256": "B" * 64},
                {"name": "a-demo", "version": "2.0", "filename": "a_demo-2.0.whl",
                 "url": "https://example.invalid/a_demo-2.0.whl", "sha256": "A" * 64},
            ],
            bundle_version="0.1.0",
        )
        self.assertEqual([item["name"] for item in baseline["artifacts"]], ["a-demo", "z-demo"])
        self.assertEqual(baseline["artifacts"][0]["sha256"], "a" * 64)

    def test_strips_query_and_fragment_from_remote_urls(self):
        baseline = sample_baseline(url="https://example.invalid/demo-1.0.0-py3-none-any.whl?token=secret#part")
        self.assertEqual(
            baseline["artifacts"][0]["url"],
            "https://example.invalid/demo-1.0.0-py3-none-any.whl",
        )
        self.assertNotIn("secret", json.dumps(baseline))

    def test_rejects_url_userinfo_and_bad_digest_type(self):
        with self.assertRaisesRegex(RuntimeError, "credentials"):
            sample_baseline(url="https://user:secret@example.invalid/demo-1.0.0-py3-none-any.whl")
        payload = sample_baseline()
        payload["artifacts"][0]["sha256"] = 123
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            validate_managed_artifact_baseline(payload)

    def test_atomic_write_and_read_round_trip(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "managed-artifacts.json"
            baseline = sample_baseline()
            digest = write_managed_artifact_baseline(path, baseline)
            self.assertEqual(digest, managed_baseline_digest(baseline))
            self.assertEqual(read_managed_artifact_baseline_payload(path), baseline)

    def test_write_failure_preserves_previous_baseline(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "managed-artifacts.json"
            old = sample_baseline()
            write_managed_artifact_baseline(path, old)
            original = path.read_bytes()
            with patch("scripts.managed_baseline.os.replace", side_effect=OSError("simulated replace failure")):
                with self.assertRaisesRegex(OSError, "simulated replace failure"):
                    write_managed_artifact_baseline(path, sample_baseline(version="2.0.0", digest="b" * 64))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(read_managed_artifact_baseline_payload(path), old)

    def test_corrupt_baseline_is_not_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "managed-artifacts.json"
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Cannot read"):
                read_managed_artifact_baseline_payload(path)


if __name__ == "__main__":
    unittest.main()

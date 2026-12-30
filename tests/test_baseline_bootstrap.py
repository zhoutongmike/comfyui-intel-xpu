from __future__ import annotations

import base64
import csv
import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.baseline_bootstrap import certify_wheel_directory, verify_wheel_matches_distribution


def make_wheel(root: Path, *, name="demo-pkg", version="1.0.0", payload=b"hello", bad_record=False):
    filename = f"demo_pkg-{version}-py3-none-any.whl"
    wheel = root / filename
    dist_info = f"demo_pkg-{version}.dist-info"
    members = {
        "demo_pkg/__init__.py": payload,
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n".encode(),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    rows = []
    for path, content in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        if bad_record and path == "demo_pkg/__init__.py":
            digest = base64.urlsafe_b64encode(b"x" * 32).decode().rstrip("=")
        rows.append((path, "sha256=" + digest, str(len(content))))
    rows.append((f"{dist_info}/RECORD", "", ""))
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(rows)
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, content in members.items():
            archive.writestr(path, content)
        archive.writestr(f"{dist_info}/RECORD", buffer.getvalue())
    return wheel, members


class FakeDistribution:
    def __init__(self, root: Path, *, name="demo-pkg", version="1.0.0"):
        self.root = root
        self.metadata = {"Name": name}
        self.version = version

    def locate_file(self, path):
        return self.root / path


class BaselineBootstrapTests(unittest.TestCase):
    def test_verifies_matching_wheel_and_installed_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir = root / "wheels"
            site = root / "site"
            wheel_dir.mkdir()
            site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            for name, content in members.items():
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            result = verify_wheel_matches_distribution(wheel, FakeDistribution(site))
            self.assertEqual(result["verified_files"], 3)
            self.assertEqual(result["name"], "demo-pkg")

    def test_rejects_installed_file_modification(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            for name, content in members.items():
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"tampered" if name == "demo_pkg/__init__.py" else content)
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site))

    def test_rejects_missing_record_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            # Rebuild RECORD with a missing hash for one payload member.
            dist_info = "demo_pkg-1.0.0.dist-info"
            rows = [
                ("demo_pkg/__init__.py", "", "5"),
                (f"{dist_info}/METADATA", "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(members[f"{dist_info}/METADATA"]).digest()).decode().rstrip("="), str(len(members[f"{dist_info}/METADATA"]))),
                (f"{dist_info}/WHEEL", "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(members[f"{dist_info}/WHEEL"]).digest()).decode().rstrip("="), str(len(members[f"{dist_info}/WHEEL"]))),
                (f"{dist_info}/RECORD", "", ""),
            ]
            buffer = io.StringIO(newline=""); csv.writer(buffer, lineterminator="\n").writerows(rows)
            with zipfile.ZipFile(wheel, "w") as archive:
                for name, content in members.items(): archive.writestr(name, content)
                archive.writestr(f"{dist_info}/RECORD", buffer.getvalue())
            with self.assertRaisesRegex(RuntimeError, "omits hash"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site))

    def test_rejects_wheel_record_integrity_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, _ = make_wheel(wheel_dir, bad_record=True)
            with self.assertRaisesRegex(RuntimeError, "integrity check"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site))

    def test_refuses_conflicting_existing_baseline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            for name, content in members.items():
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            baseline = root / "baseline.json"
            baseline.write_text(
                '{"schema_version":1,"bundle_id":"comfyui-intel-xpu","bundle_version":"0.1.0","artifacts":['
                '{"name":"demo-pkg","version":"9.0","filename":"demo_pkg-9.0.whl","url":"https://example.invalid/demo_pkg-9.0.whl","sha256":"' + "a" * 64 + '"}]}',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "Refusing to replace"):
                certify_wheel_directory(wheel_dir, baseline, bundle_version="0.1.0", distributions=[FakeDistribution(site)], required_names={"demo-pkg"})
            self.assertIn('"version":"9.0"', baseline.read_text(encoding="utf-8").replace(" ", ""))

    def test_rejects_wheel_filename_version_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, _ = make_wheel(wheel_dir, version="2.0.0")
            with self.assertRaisesRegex(RuntimeError, "version mismatch"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site, version="1.0.0"))

    def test_rejects_windows_path_separators_and_traversal(self):
        from scripts.baseline_bootstrap import _safe_member_path
        for raw in (r"pkg\\module.py", "../outside.py", "C:/outside.py", "/rooted.py", "pkg//module.py"):
            with self.subTest(raw=raw):
                with self.assertRaises(RuntimeError):
                    _safe_member_path(raw)

    def test_rejects_unrecorded_archive_members(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            with zipfile.ZipFile(wheel, "a") as archive:
                archive.writestr("extra/untracked.txt", b"untracked")
            for name, content in members.items():
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            with self.assertRaisesRegex(RuntimeError, "unrecorded members"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site))

    def test_certification_requires_exact_six_package_set_by_default(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir = root / "wheels"
            wheel_dir.mkdir()
            make_wheel(wheel_dir)
            with self.assertRaisesRegex(RuntimeError, "exactly match required"):
                certify_wheel_directory(
                    wheel_dir, root / "baseline.json", bundle_version="0.1.0",
                    distributions=[FakeDistribution(root / "site")],
                )
            self.assertFalse((root / "baseline.json").exists())

    def test_rejects_missing_installed_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            for name, content in members.items():
                if name == "demo_pkg/__init__.py":
                    continue
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            with self.assertRaisesRegex(RuntimeError, "file is missing"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site))

    def test_rejects_record_without_self_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            for name, content in members.items():
                installed = site / name
                installed.parent.mkdir(parents=True, exist_ok=True)
                installed.write_bytes(content)
            dist_info = "demo_pkg-1.0.0.dist-info"
            rows = []
            for name, content in members.items():
                digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
                rows.append((name, "sha256=" + digest, str(len(content))))
            buffer = io.StringIO(newline="")
            csv.writer(buffer, lineterminator="\\n").writerows(rows)
            with zipfile.ZipFile(wheel, "w") as archive:
                for name, content in members.items():
                    archive.writestr(name, content)
                archive.writestr(f"{dist_info}/RECORD", buffer.getvalue())
            with self.assertRaisesRegex(RuntimeError, "does not contain its own"):
                verify_wheel_matches_distribution(wheel, FakeDistribution(site))

    def test_baseline_write_failure_does_not_leave_partial_file(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_dir, site = root / "wheels", root / "site"
            wheel_dir.mkdir(); site.mkdir()
            wheel, members = make_wheel(wheel_dir)
            for name, content in members.items():
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            baseline = root / "baseline.json"
            with patch("scripts.baseline_bootstrap.write_managed_artifact_baseline", side_effect=OSError("simulated write failure")):
                with self.assertRaisesRegex(OSError, "simulated write failure"):
                    certify_wheel_directory(
                        wheel_dir, baseline, bundle_version="0.1.0",
                        distributions=[FakeDistribution(site)], required_names={"demo-pkg"},
                    )
            self.assertFalse(baseline.exists())


if __name__ == "__main__":
    unittest.main()

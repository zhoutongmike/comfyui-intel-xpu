from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.dependency_transaction_adapter import DependencyTransactionAdapter


def write_wheel(path: Path, *, name: str = "demo-pkg", version: str = "1.2") -> None:
    dist_info = f"{name.replace('-', '_')}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        wheel.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: updater-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )


def install_plan(wheel_path: Path, expected_digest: str) -> dict:
    return {
        "install": [{
            "name": "demo-pkg",
            "version": "1.2",
            "artifact_filename": wheel_path.name,
            "artifact_sha256": expected_digest,
        }]
    }


class DependencyTransactionAdapterArtifactTests(unittest.TestCase):
    def test_install_revalidates_wheel_hash_and_metadata_before_running_pip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            calls = []

            # A wheel whose bytes changed after preparation must never reach pip.
            write_wheel(wheel_path)
            expected_digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            wheel_path.write_bytes(wheel_path.read_bytes() + b"tampered")
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )
            with self.assertRaisesRegex(RuntimeError, "SHA256"):
                adapter.install(install_plan(wheel_path, expected_digest))
            self.assertEqual(calls, [])

            # Even a hash-matching wheel must be rejected when its embedded
            # distribution identity differs from the transaction plan.
            write_wheel(wheel_path, name="other-pkg", version="1.2")
            actual_digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, actual_digest))
            self.assertEqual(calls, [])


    def test_all_wheels_are_validated_before_any_pip_command_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "demo_pkg-1.2-py3-none-any.whl"
            second = root / "second_pkg-1.0-py3-none-any.whl"
            write_wheel(first)
            write_wheel(second, name="second-pkg", version="1.0")
            first_digest = hashlib.sha256(first.read_bytes()).hexdigest()
            second_digest = hashlib.sha256(second.read_bytes()).hexdigest()
            second.write_bytes(second.read_bytes() + b"tampered")
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )
            plan = {
                "install": [
                    {
                        "name": "demo-pkg",
                        "version": "1.2",
                        "artifact_filename": first.name,
                        "artifact_sha256": first_digest,
                    },
                    {
                        "name": "second-pkg",
                        "version": "1.0",
                        "artifact_filename": second.name,
                        "artifact_sha256": second_digest,
                    },
                ]
            }
            with self.assertRaisesRegex(RuntimeError, "SHA256"):
                adapter.install(plan)
            self.assertEqual(calls, [])


    def test_valid_wheel_runs_one_offline_pip_install(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            write_wheel(wheel_path)
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            adapter.install(install_plan(wheel_path, digest))

            self.assertEqual(len(calls), 1)
            command = calls[0]
            self.assertIn("--no-index", command)
            self.assertIn("--no-deps", command)
            self.assertNotIn("-r", command)
            self.assertEqual(command[-1], str(wheel_path))


    def test_wheel_filename_identity_must_match_transaction_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "different_pkg-9.9-py3-none-any.whl"
            write_wheel(wheel_path, name="demo-pkg", version="1.2")
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "filename"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_invalid_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: demo-pkg\n"
                    "Version: not-a-version\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nGenerator: updater-test\n"
                    "Root-Is-Purelib: true\nTag: py3-none-any\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_duplicate_name_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: 2.1\\nName: demo-pkg\\n"
                    "Name: unexpected-pkg\\nVersion: 1.2\\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\\nGenerator: updater-test\\n"
                    "Root-Is-Purelib: true\\nTag: py3-none-any\\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_duplicate_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: 2.1\\nName: demo-pkg\\n"
                    "Version: 1.2\\nVersion: 9.9\\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\\nGenerator: updater-test\\n"
                    "Root-Is-Purelib: true\\nTag: py3-none-any\\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_malformed_header_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: 2.1\\nName: demo-pkg\\n"
                    "Version: 1.2\\nInvalid-Header\\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\\nGenerator: updater-test\\n"
                    "Root-Is-Purelib: true\\nTag: py3-none-any\\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_invalid_metadata_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: banana\\nName: demo-pkg\\n"
                    "Version: 1.2\\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\\nGenerator: updater-test\\n"
                    "Root-Is-Purelib: true\\nTag: py3-none-any\\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_missing_metadata_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Name: demo-pkg\\nVersion: 1.2\\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\\nGenerator: updater-test\\n"
                    "Root-Is-Purelib: true\\nTag: py3-none-any\\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_missing_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: demo-pkg\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nGenerator: updater-test\n"
                    "Root-Is-Purelib: true\nTag: py3-none-any\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_metadata_missing_name_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/METADATA",
                    "Metadata-Version: 2.1\nVersion: 1.2\n",
                )
                wheel.writestr(
                    "demo_pkg-1.2.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nGenerator: updater-test\n"
                    "Root-Is-Purelib: true\nTag: py3-none-any\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_corrupt_wheel_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            wheel_path.write_bytes(b"not a valid zip archive")
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "METADATA"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_wheel_with_multiple_metadata_files_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel_path = root / "demo_pkg-1.2-py3-none-any.whl"
            write_wheel(wheel_path)
            with zipfile.ZipFile(wheel_path, "a") as wheel:
                wheel.writestr(
                    "another-1.0.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: another\nVersion: 1.0\n",
                )
            digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            with self.assertRaisesRegex(RuntimeError, "exactly one"):
                adapter.install(install_plan(wheel_path, digest))
            self.assertEqual(calls, [])


    def test_empty_install_plan_does_not_invoke_pip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = []
            adapter = DependencyTransactionAdapter(
                python_exe=Path(sys.executable),
                artifact_dir=root,
                command_runner=lambda command: calls.append(command),
            )

            adapter.install({"install": []})

            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()

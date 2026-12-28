from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.transaction_preparation import (
    build_pip_download_command,
    build_pip_dry_run_command,
    build_pip_install_command,
    build_rollback_commands,
    validate_preparation_plan,
    write_artifact_requirement_files,
)


def manifest():
    return {
        "torch": {"distribution": "torch", "version": "2.14.1+xpu"},
        "protected_distributions": [
            {"distribution": "comfy-kitchen", "version": "0.2.41"},
            {"distribution": "comfy-kitchen-xpu-runtime", "version": "0.2.41"},
            {"distribution": "omni-xpu-kernel", "version": "0.2.0b4+torch214.bmg"},
        ],
    }


def plan():
    return {
        "installed_versions": {
            "torch": "2.14.1+xpu",
            "comfy-kitchen": "0.2.41",
            "comfy-kitchen-xpu-runtime": "0.2.41",
            "omni-xpu-kernel": "0.2.0b4+torch214.bmg",
            "comfy-aimdo": "0.6.2",
        },
        "install": [{
            "name": "comfy-aimdo",
            "version": "0.6.3",
            "artifact_sha256": "a" * 64,
            "artifact_url": "https://example.invalid/comfy_aimdo-0.6.3-py3-none-any.whl",
            "artifact_filename": "comfy_aimdo-0.6.3-py3-none-any.whl",
            "previous_version": "0.6.2",
            "previous_artifact_sha256": "c" * 64,
        }, {
            "name": "new-helper",
            "version": "1.0",
            "artifact_sha256": "b" * 64,
            "artifact_url": "https://example.invalid/new_helper-1.0-py3-none-any.whl",
            "artifact_filename": "new_helper-1.0-py3-none-any.whl",
            "previous_version": None,
            "previous_artifact_sha256": None,
        }],
        "rollback_requirements": ["comfy-aimdo==0.6.2"],
        "rollback_blockers": [],
        "newly_introduced": ["new-helper"],
    }


class TransactionPreparationTests(unittest.TestCase):
    def test_accepts_valid_plan_and_xpu_pins(self):
        validate_preparation_plan(plan(), manifest())

    def test_rejects_installed_xpu_version_mismatch(self):
        value = plan()
        value["installed_versions"]["torch"] = "2.15.0"
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            validate_preparation_plan(value, manifest())

    def test_rejects_attempt_to_replace_protected_package(self):
        value = plan()
        value["install"][0]["name"] = "comfy-kitchen"
        with self.assertRaisesRegex(RuntimeError, "protected"):
            validate_preparation_plan(value, manifest())

    def test_rejects_missing_rollback_provenance(self):
        value = plan()
        value["rollback_blockers"] = ["comfy-aimdo"]
        with self.assertRaisesRegex(RuntimeError, "exact rollback"):
            validate_preparation_plan(value, manifest())

    def test_rejects_invalid_target_hash(self):
        value = plan()
        value["install"][0]["artifact_sha256"] = "not-a-hash"
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            validate_preparation_plan(value, manifest())

    def test_writes_exact_target_and_rollback_requirements(self):
        with tempfile.TemporaryDirectory() as temp:
            target, rollback = write_artifact_requirement_files(
                plan(), manifest(), Path(temp)
            )
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "comfy-aimdo @ https://example.invalid/comfy_aimdo-0.6.3-py3-none-any.whl --hash=sha256:" + "a" * 64 + "\n"
                "new-helper @ https://example.invalid/new_helper-1.0-py3-none-any.whl --hash=sha256:" + "b" * 64 + "\n",
            )
            self.assertEqual(
                rollback.read_text(encoding="utf-8"),
                "comfy-aimdo==0.6.2 --hash=sha256:" + "c" * 64 + "\n",
            )

    def test_dry_run_command_does_not_install(self):
        command = build_pip_dry_run_command(
            Path("python.exe"), Path("requirements.txt"),
            Path("constraints.txt"), Path("report.json"),
        )
        self.assertIn("--dry-run", command)
        self.assertIn("--report", command)
        self.assertNotIn("download", command)

    def test_download_and_install_commands_are_wheel_only_and_no_deps(self):
        download = build_pip_download_command(
            Path("python.exe"), Path("target.txt"), Path("wheels")
        )
        value = plan()
        with tempfile.TemporaryDirectory() as temp:
            wheel_dir = Path(temp)
            for filename in (
                "comfy_aimdo-0.6.3-py3-none-any.whl",
                "new_helper-1.0-py3-none-any.whl",
            ):
                (wheel_dir / filename).touch()
            install = build_pip_install_command(
                Path("python.exe"), value, wheel_dir
            )
            self.assertIn("--no-index", install)
            self.assertIn("--no-deps", install)
            self.assertNotIn("-r", install)
            self.assertTrue(all(str(wheel_dir) in arg for arg in install if arg.endswith(".whl")))
        self.assertIn("--only-binary=:all:", download)
        self.assertIn("--no-deps", download)
        self.assertIn("--require-hashes", download)

    def test_rollback_removes_new_packages_then_restores_old_wheels(self):
        commands = build_rollback_commands(
            Path("python.exe"), plan(), Path("rollback.txt"), Path("rollback-wheels")
        )
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0][3], "uninstall")
        self.assertIn("new-helper", commands[0])
        self.assertEqual(commands[1][3], "install")
        self.assertIn("--force-reinstall", commands[1])
        self.assertIn("--require-hashes", commands[1])

    def test_noop_plan_has_no_install_or_rollback_commands(self):
        value = plan()
        value["install"] = []
        value["rollback_requirements"] = []
        value["rollback_blockers"] = []
        value["newly_introduced"] = []
        with tempfile.TemporaryDirectory() as temp:
            target, rollback = write_artifact_requirement_files(
                value, manifest(), Path(temp)
            )
            self.assertEqual(target.read_text(encoding="utf-8"), "")
            self.assertEqual(rollback.read_text(encoding="utf-8"), "")
        self.assertEqual(
            build_rollback_commands(
                Path("python.exe"), value, Path("rollback.txt"), Path("rollback-wheels")
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()

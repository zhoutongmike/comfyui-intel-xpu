from __future__ import annotations

import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from scripts.update_portable import (
    _build_baseline_candidate,
    _expected_rollback_hashes,
    _rollback_callback,
    parse_args,
    run,
)


class PortableUpdaterOrchestrationTests(unittest.TestCase):
    def test_cli_accepts_preflight_only_flag(self):
        with patch.object(sys, "argv", [
            "update_portable.py", "--portable-root", "C:/ComfyUI",
            "--version", "0.51.0", "--preflight-only",
        ]):
            args = parse_args()
        self.assertTrue(args.preflight_only)
        self.assertEqual(args.version, "0.51.0")

    def test_preflight_run_skips_pending_transaction_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = Namespace(portable_root=root, version="0.51.0",
                manifest=root / "manifest.json", state_dir=root / "state",
                preflight_only=True)
            with patch("scripts.update_portable.parse_args", return_value=args), \
                 patch("scripts.update_portable._portable_paths",
                       return_value=(root, root / "python.exe", root / "ComfyUI")), \
                 patch("scripts.update_portable.load_runtime_manifest",
                       return_value={"target": {"architecture": "x86_64", "python_abi": "cp313"}}), \
                 patch("scripts.update_portable._recover_pending_transactions") as recover, \
                 patch("scripts.update_portable._prepare_and_run_update") as prepare:
                self.assertEqual(run(), 0)
            recover.assert_not_called()
            self.assertTrue(prepare.call_args.kwargs["preflight_only"])

    def test_baseline_candidate_preserves_existing_records_and_replaces_updated_package(self):
        old = {
            "schema_version": 1,
            "bundle_id": "comfyui-intel-xpu",
            "bundle_version": "0.1.0",
            "artifacts": [
                {
                    "name": "old-package",
                    "version": "1.0",
                    "filename": "old_package-1.0-py3-none-any.whl",
                    "url": "https://example.invalid/old_package-1.0-py3-none-any.whl",
                    "sha256": "a" * 64,
                },
                {
                    "name": "updated-package",
                    "version": "1.0",
                    "filename": "updated_package-1.0-py3-none-any.whl",
                    "url": "https://example.invalid/updated_package-1.0-py3-none-any.whl",
                    "sha256": "b" * 64,
                },
            ],
        }
        plan = {
            "install": [
                {
                    "name": "updated-package",
                    "version": "2.0",
                    "artifact_filename": "updated_package-2.0-py3-none-any.whl",
                    "artifact_url": "https://example.invalid/updated_package-2.0-py3-none-any.whl",
                    "artifact_sha256": "c" * 64,
                },
                {
                    "name": "new-package",
                    "version": "3.0",
                    "artifact_filename": "new_package-3.0-py3-none-any.whl",
                    "artifact_url": "https://example.invalid/new_package-3.0-py3-none-any.whl",
                    "artifact_sha256": "d" * 64,
                },
            ]
        }

        result = _build_baseline_candidate(old, plan, "0.1.0")
        records = {item["name"]: item for item in result["artifacts"]}

        self.assertEqual(records["old-package"]["sha256"], "a" * 64)
        self.assertEqual(records["updated-package"]["version"], "2.0")
        self.assertEqual(records["updated-package"]["sha256"], "c" * 64)
        self.assertEqual(records["new-package"]["version"], "3.0")

    def test_expected_rollback_hashes_only_includes_installed_packages(self):
        plan = {
            "install": [
                {
                    "name": "existing",
                    "previous_version": "1.0",
                    "previous_artifact_sha256": "a" * 64,
                },
                {
                    "name": "new",
                    "previous_version": None,
                    "previous_artifact_sha256": None,
                },
            ]
        }
        self.assertEqual(_expected_rollback_hashes(plan), {"existing": "a" * 64})

    def test_rollback_uninstalls_new_package_and_restores_previous_wheel(self):
        plan = {
            "install": [
                {
                    "name": "new-package",
                    "version": "2.0",
                    "previous_version": None,
                    "previous_artifact_sha256": None,
                },
                {
                    "name": "old-package",
                    "version": "2.0",
                    "previous_version": "1.0",
                    "previous_artifact_sha256": "a" * 64,
                },
            ],
            "newly_introduced": ["new-package"],
            "rollback_requirements": ["old-package==1.0"],
        }
        manifest = {"protected_distributions": [], "torch": {"distribution": "torch", "version": "2.0"}}
        callback = _rollback_callback(
            Path("python.exe"),
            plan,
            Path("rollback-artifacts.txt"),
            Path("rollback-wheels"),
            manifest,
        )
        commands = []
        with patch("scripts.update_portable._run_command", side_effect=lambda command, label: commands.append((command, label))), patch(
            "scripts.update_portable._installed_versions",
            return_value={"new-package": "2.0", "old-package": "2.0"},
        ), patch("scripts.update_portable._verify_dependency_state"):
            callback()

        self.assertEqual(len(commands), 3)
        self.assertIn("uninstall", commands[0][0])
        self.assertIn("new-package", commands[0][0])
        self.assertIn("install", commands[1][0])
        self.assertIn("--force-reinstall", commands[1][0])
        self.assertIn("check", commands[2][0])

    def test_rollback_does_not_uninstall_new_package_that_is_already_absent(self):
        plan = {
            "install": [
                {
                    "name": "new-package",
                    "version": "2.0",
                    "previous_version": None,
                    "previous_artifact_sha256": None,
                }
            ],
            "newly_introduced": ["new-package"],
            "rollback_requirements": [],
        }
        manifest = {"protected_distributions": [], "torch": {"distribution": "torch", "version": "2.0"}}
        callback = _rollback_callback(
            Path("python.exe"),
            plan,
            Path("rollback-artifacts.txt"),
            Path("rollback-wheels"),
            manifest,
        )
        commands = []
        with patch("scripts.update_portable._run_command", side_effect=lambda command, label: commands.append(command)), patch(
            "scripts.update_portable._installed_versions", return_value={}
        ), patch("scripts.update_portable._verify_dependency_state"):
            callback()

        self.assertEqual(len(commands), 1)
        self.assertIn("check", commands[0])


if __name__ == "__main__":
    unittest.main()

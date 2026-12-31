from __future__ import annotations

import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from scripts.pip_network import PipNetworkConfig
from scripts.update_portable import (
    _build_baseline_candidate,
    _owned_transaction_preparation,
    _expected_rollback_hashes,
    _rollback_callback,
    _prepare_source_stage,
    _prepare_source_stage_with_retry,
    _prepare_dependency_stage,
    _prepare_dependency_stage_with_retry,
    PipNetworkOperationError,
    PipNetworkConfigurationCancelled,
    parse_args,
    run,
)


class PortableUpdaterOrchestrationTests(unittest.TestCase):
    def test_cli_accepts_proxy_option(self):
        with patch.object(sys, "argv", [
            "update_portable.py", "--portable-root", "C:/ComfyUI",
            "--version", "0.51.0", "--proxy", "http://127.0.0.1:8080",
        ]):
            args = parse_args()
        self.assertEqual(args.proxy, "http://127.0.0.1:8080")
        self.assertIsNone(args.mirror)

    def test_cli_accepts_mirror_option(self):
        with patch.object(sys, "argv", [
            "update_portable.py", "--portable-root", "C:/ComfyUI",
            "--version", "0.51.0", "--mirror", "https://mirror.example/ComfyUI.git",
        ]):
            args = parse_args()
        self.assertEqual(args.mirror, "https://mirror.example/ComfyUI.git")
        self.assertIsNone(args.proxy)

    def test_cli_rejects_proxy_and_mirror_together(self):
        with patch.object(sys, "argv", [
            "update_portable.py", "--portable-root", "C:/ComfyUI",
            "--version", "0.51.0", "--proxy", "http://127.0.0.1:8080",
            "--mirror", "https://mirror.example/ComfyUI.git",
        ]):
            with self.assertRaises(SystemExit) as caught:
                parse_args()
        self.assertEqual(caught.exception.code, 2)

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
                preflight_only=True, proxy=None,
                mirror="https://mirror.example/ComfyUI.git")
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
            self.assertEqual(prepare.call_args.kwargs["mirror"], args.mirror)
            self.assertEqual(
                prepare.call_args.kwargs["pip_network"], PipNetworkConfig()
            )

    def test_run_holds_portable_lock_across_recovery_and_preparation(self):
        from contextlib import contextmanager

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = Namespace(portable_root=root, version="0.51.0",
                manifest=root / "manifest.json", state_dir=root / "state",
                preflight_only=False, proxy=None, mirror=None)
            events = []

            @contextmanager
            def tracked_lock(portable_root):
                self.assertEqual(portable_root, root)
                events.append("lock-enter")
                try:
                    yield
                finally:
                    events.append("lock-exit")

            def recover(*_args):
                events.append("recover")

            def prepare(*_args, **_kwargs):
                events.append("prepare")

            with patch("scripts.update_portable.parse_args", return_value=args), \
                 patch("scripts.update_portable._portable_paths",
                       return_value=(root, root / "python.exe", root / "ComfyUI")), \
                 patch("scripts.update_portable.load_runtime_manifest",
                       return_value={"target": {"architecture": "x86_64", "python_abi": "cp313"}}), \
                 patch("scripts.update_portable.updater_lock", side_effect=tracked_lock), \
                 patch("scripts.update_portable._recover_pending_transactions", side_effect=recover), \
                 patch("scripts.update_portable._prepare_and_run_update", side_effect=prepare):
                self.assertEqual(run(), 0)

            self.assertEqual(events, ["lock-enter", "recover", "prepare", "lock-exit"])

    def test_run_does_not_recover_or_prepare_when_portable_lock_is_busy(self):
        from scripts.transaction_coordinator import TransactionLockError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = Namespace(portable_root=root, version="0.51.0",
                manifest=root / "manifest.json", state_dir=root / "state",
                preflight_only=False, proxy=None, mirror=None)
            with patch("scripts.update_portable.parse_args", return_value=args), \
                 patch("scripts.update_portable._portable_paths",
                       return_value=(root, root / "python.exe", root / "ComfyUI")), \
                 patch("scripts.update_portable.load_runtime_manifest",
                       return_value={"target": {"architecture": "x86_64", "python_abi": "cp313"}}), \
                 patch("scripts.update_portable.updater_lock",
                       side_effect=TransactionLockError("busy")), \
                 patch("scripts.update_portable._recover_pending_transactions") as recover, \
                 patch("scripts.update_portable._prepare_and_run_update") as prepare:
                with self.assertRaisesRegex(TransactionLockError, "busy"):
                    run()
            recover.assert_not_called()
            prepare.assert_not_called()

    def test_preflight_ready_verifies_artifacts_without_mutating_source_or_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            portable = root / "Portable"
            comfyui = portable / "ComfyUI"
            comfyui.mkdir(parents=True)
            state = root / "state"
            baseline = state / "managed-artifact-baseline.json"
            python = portable / "python_embeded" / "python.exe"
            manifest_path = root / "manifest.json"
            source = {
                "old_version": "0.50.0", "target_version": "0.51.0",
                "old_commit": "a" * 40, "target_commit": "b" * 40,
                "backup_branch": "backup_before_update",
            }
            plan = {
                "install": [{
                    "name": "sample-package", "version": "2.0",
                    "previous_version": "1.0",
                    "previous_artifact_sha256": "c" * 64,
                    "artifact_filename": "sample_package-2.0-py3-none-any.whl",
                    "artifact_url": "https://example.invalid/sample.whl",
                    "artifact_sha256": "d" * 64,
                }],
                "rollback_requirements": ["sample-package==1.0"],
                "rollback_blockers": [],
                "installed_versions": {"sample-package": "1.0"},
            }
            manifest = {"protected_distributions": [], "torch": {"distribution": "torch", "version": "2.0"}}
            target_artifacts = [{"filename": "sample_package-2.0-py3-none-any.whl"}]
            rollback_artifacts = [{"filename": "sample_package-1.0-py3-none-any.whl"}]
            commands = []
            pip_network = PipNetworkConfig(
                proxy="http://127.0.0.1:8080",
                index_url="https://pypi.example/simple",
            )

            def run_command(command, *, label, network_operation=False):
                commands.append((command, label))
                if label == "Resolve target ComfyUI dependencies (dry-run)":
                    report = state / "transactions"
                    transaction = next(report.iterdir())
                    (transaction / "pip-install-report.json").write_text(
                        '{"install": []}', encoding="utf-8"
                    )

            def write_requirements(_text, _manifest, staging):
                staging.mkdir(parents=True, exist_ok=True)
                return staging / "requirements.txt", staging / "constraints.txt", []

            with patch("scripts.update_portable.read_managed_artifact_baseline_payload", return_value=None), \
                 patch("scripts.update_portable.prepare_source_update_read_only", return_value=(source, "sample-package==2.0\\n")), \
                 patch("scripts.update_portable.write_requirement_plan", side_effect=write_requirements), \
                 patch("scripts.update_portable.build_pip_dry_run_command", return_value=["python", "pip", "--dry-run"]) as dry_run_builder, \
                 patch("scripts.update_portable._run_command", side_effect=run_command), \
                 patch("scripts.update_portable.build_transaction_plan_from_environment", return_value=plan), \
                 patch("scripts.transaction_preparation.validate_preparation_plan"), \
                 patch("scripts.update_portable.write_artifact_requirement_files", return_value=(root / "target.txt", root / "rollback.txt")), \
                 patch("scripts.update_portable.build_pip_download_command", side_effect=[["python", "download-target"], ["python", "download-rollback"]]) as download_builder, \
                 patch("scripts.update_portable.verify_install_artifacts", return_value=target_artifacts) as verify_target, \
                 patch("scripts.update_portable.verify_rollback_artifacts", return_value=rollback_artifacts) as verify_rollback, \
                 patch("scripts.update_portable._installed_versions", return_value={"sample-package": "1.0"}), \
                 patch("scripts.update_portable.verify_installed_versions", return_value=[]), \
                 patch("scripts.update_portable.run_transaction") as run_transaction, \
                 patch("scripts.update_portable.build_source_update_operations") as source_operations, \
                 patch("scripts.update_portable.prepare_source_update") as mutating_prepare, \
                 patch("scripts.update_portable.DependencyTransactionAdapter.install") as dependency_install:
                from scripts.update_portable import _prepare_and_run_update
                _prepare_and_run_update(
                    portable, python, comfyui, "0.51.0", manifest_path,
                    manifest, state, baseline, preflight_only=True,
                    pip_network=pip_network,
                )

            verify_target.assert_called_once()
            dry_run_builder.assert_called_once()
            self.assertIs(dry_run_builder.call_args.args[4], pip_network)
            self.assertEqual(download_builder.call_count, 2)
            for call in download_builder.call_args_list:
                self.assertIs(call.args[3], pip_network)

            connectivity_command = commands[0][0]
            self.assertIn("--proxy", connectivity_command)
            self.assertIn("http://127.0.0.1:8080", connectivity_command)
            self.assertIn("--index-url", connectivity_command)
            self.assertIn("https://pypi.example/simple", connectivity_command)
            verify_rollback.assert_called_once()
            run_transaction.assert_not_called()
            source_operations.assert_not_called()
            mutating_prepare.assert_not_called()
            dependency_install.assert_not_called()
            self.assertEqual(
                [label for _, label in commands],
                [
                    "Test PyPI connectivity",
                    "Resolve target ComfyUI dependencies (dry-run)",
                    "Download target dependency wheels",
                    "Download exact rollback dependency wheels",
                ],
            )
            reports = list(state.glob("transactions/*/preflight-report.json"))
            self.assertEqual(len(reports), 1)
            report = __import__("json").loads(reports[0].read_text(encoding="utf-8"))
            self.assertEqual(report["result"], "ready")
            self.assertEqual(report["mode"], "preflight-only")
            self.assertEqual(report["target_wheels_verified"], 1)
            self.assertEqual(report["rollback_wheels_verified"], 1)
            self.assertEqual(report["rollback_blockers"], [])
            self.assertIn("No source checkout", report["note"])
            self.assertTrue(reports[0].read_bytes().endswith(b"\n"))

    def test_preflight_blocked_on_missing_original_rollback_provenance_without_side_effects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            portable = root / "Portable"
            comfyui = portable / "ComfyUI"
            comfyui.mkdir(parents=True)
            state = root / "state"
            baseline = state / "managed-artifact-baseline.json"
            python = portable / "python_embeded" / "python.exe"
            manifest_path = root / "manifest.json"
            source = {
                "old_version": "0.50.0", "target_version": "0.51.0",
                "old_commit": "a" * 40, "target_commit": "b" * 40,
                "backup_branch": "backup_before_update",
            }
            manifest = {
                "protected_distributions": [],
                "torch": {"distribution": "torch", "version": "2.0"},
            }
            pip_report = {
                "install": [{
                    "metadata": {"name": "sample-package", "version": "2.0"},
                    "download_info": {
                        "url": "https://example.invalid/sample_package-2.0-py3-none-any.whl",
                        "archive_info": {"hashes": {"sha256": "d" * 64}},
                    },
                }]
            }
            commands = []

            def run_command(command, *, label, network_operation=False):
                commands.append((command, label))
                if label == "Resolve target ComfyUI dependencies (dry-run)":
                    transaction = next((state / "transactions").iterdir())
                    (transaction / "pip-install-report.json").write_text(
                        __import__("json").dumps(pip_report), encoding="utf-8"
                    )

            def write_requirements(_text, _manifest, staging):
                staging.mkdir(parents=True, exist_ok=True)
                return staging / "requirements.txt", staging / "constraints.txt", []

            provenance_snapshot = {
                "schema_version": 1,
                "installed_versions": {"sample-package": "1.0"},
                "installed_artifact_hashes": {},
                "provenance": {
                    "sample-package": {
                        "version": "1.0",
                        "status": "missing_direct_url",
                        "source": None,
                        "archive_sha256": None,
                    }
                },
            }

            with (
                patch("scripts.update_portable.read_managed_artifact_baseline_payload", return_value=None),
                patch("scripts.update_portable.prepare_source_update_read_only", return_value=(source, "sample-package==2.0\\n")),
                patch("scripts.update_portable.write_requirement_plan", side_effect=write_requirements),
                patch("scripts.update_portable.build_pip_dry_run_command", return_value=["python", "pip", "--dry-run"]),
                patch("scripts.update_portable._run_command", side_effect=run_command),
                patch("scripts.update_transaction.collect_installed_artifacts", return_value=provenance_snapshot),
                patch("scripts.update_portable.build_pip_download_command") as download,
                patch("scripts.update_portable.verify_install_artifacts") as verify_target,
                patch("scripts.update_portable.verify_rollback_artifacts") as verify_rollback,
                patch("scripts.update_portable.run_transaction") as run_transaction,
                patch("scripts.update_portable.build_source_update_operations") as source_operations,
                patch("scripts.update_portable.prepare_source_update") as mutating_prepare,
                patch("scripts.update_portable.DependencyTransactionAdapter.install") as dependency_install,
            ):
                from scripts.update_portable import _prepare_and_run_update
                _prepare_and_run_update(
                    portable, python, comfyui, "0.51.0", manifest_path,
                    manifest, state, baseline, preflight_only=True,
                )

            self.assertEqual(
                [label for _, label in commands],
                ["Test PyPI connectivity", "Resolve target ComfyUI dependencies (dry-run)"],
            )
            download.assert_not_called()
            verify_target.assert_not_called()
            verify_rollback.assert_not_called()
            run_transaction.assert_not_called()
            source_operations.assert_not_called()
            mutating_prepare.assert_not_called()
            dependency_install.assert_not_called()

            reports = list(state.glob("transactions/*/preflight-report.json"))
            self.assertEqual(len(reports), 1)
            report = __import__("json").loads(reports[0].read_text(encoding="utf-8"))
            self.assertEqual(report["result"], "blocked")
            self.assertEqual(report["mode"], "preflight-only")
            self.assertEqual(report["rollback_blockers"], ["sample-package"])
            self.assertEqual(report["target_wheels_verified"], 0)
            self.assertEqual(report["rollback_wheels_verified"], 0)
            self.assertIn("No source checkout", report["note"])
            self.assertTrue(reports[0].read_bytes().endswith(b"\n"))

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


    def test_unjournaled_preparation_failure_removes_only_owned_transaction_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transactions = root / "transactions"
            transactions.mkdir()
            owned = transactions / "attempt-1"
            unrelated = transactions / "older"
            unrelated.mkdir()
            (unrelated / "journal.json").write_text("keep", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "injected failure"):
                with _owned_transaction_preparation(
                    owned, owned / "journal.json", preflight_only=False
                ):
                    (owned / "staging").mkdir()
                    (owned / "staging" / "partial.txt").write_text("partial", encoding="utf-8")
                    raise RuntimeError("injected failure")

            self.assertFalse(owned.exists())
            self.assertTrue((unrelated / "journal.json").is_file())

    def test_journaled_preparation_directory_is_preserved_even_when_body_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / "attempt"
            journal = owned / "journal.json"
            with self.assertRaisesRegex(RuntimeError, "injected failure"):
                with _owned_transaction_preparation(owned, journal, preflight_only=False):
                    journal.write_text('{"phase":"prepared"}', encoding="utf-8")
                    raise RuntimeError("injected failure")
            self.assertTrue(journal.is_file())

    def test_successful_preflight_report_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / "attempt"
            report = owned / "preflight-report.json"
            with _owned_transaction_preparation(
                owned, owned / "journal.json", preflight_only=True
            ):
                report.write_text('{"result":"ready"}', encoding="utf-8")
            self.assertTrue(report.is_file())

    def test_preflight_without_report_is_cleaned(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / "attempt"
            with _owned_transaction_preparation(
                owned, owned / "journal.json", preflight_only=True
            ):
                (owned / "partial.json").write_text("partial", encoding="utf-8")
            self.assertFalse(owned.exists())

    def test_cleanup_failure_warns_and_preserves_original_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / "attempt"
            with patch("scripts.update_portable.shutil.rmtree", side_effect=PermissionError("locked")), \
                 patch("builtins.print") as output:
                with self.assertRaisesRegex(RuntimeError, "original failure"):
                    with _owned_transaction_preparation(
                        owned, owned / "journal.json", preflight_only=False
                    ):
                        raise RuntimeError("original failure")
            output.assert_called_once()
            self.assertTrue(owned.is_dir())



    def test_source_stage_uses_read_only_preparation_for_preflight(self):
        source = {"old_version": "0.49.0", "target_version": "0.50.0"}
        with patch("scripts.update_portable.prepare_source_update_read_only",
                   return_value=(source, "requirements")) as prepare_read_only, \
             patch("scripts.update_portable.prepare_source_update") as prepare_mutating:
            result = _prepare_source_stage(
                Path("portable"), Path("ComfyUI"), "0.50.0", Path("state"),
                preflight_only=True, proxy=None, mirror=None,
                pip_network=PipNetworkConfig(),
            )
        self.assertEqual(result, (source, "requirements"))
        prepare_read_only.assert_called_once()
        prepare_mutating.assert_not_called()

    def test_source_stage_uses_mutating_preparation_for_update(self):
        source = {"old_version": "0.49.0", "target_version": "0.50.0"}
        with patch("scripts.update_portable.prepare_source_update",
                   return_value=source) as prepare_mutating, \
             patch("scripts.update_portable._target_requirements_text",
                   return_value="requirements") as requirements, \
             patch("scripts.update_portable.prepare_source_update_read_only") as prepare_read_only:
            result = _prepare_source_stage(
                Path("portable"), Path("ComfyUI"), "0.50.0", Path("state"),
                preflight_only=False, proxy="http://127.0.0.1:8080",
                mirror=None, pip_network=PipNetworkConfig(proxy="http://127.0.0.1:8080"),
            )
        self.assertEqual(result, (source, "requirements"))
        prepare_mutating.assert_called_once()
        requirements.assert_called_once_with(Path("ComfyUI"), source)
        prepare_read_only.assert_not_called()


    def test_dependency_stage_owns_and_cleans_directory_when_connectivity_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            source = {"target_version": "0.50.0"}
            with patch("scripts.update_portable._ensure_pip_connectivity",
                       side_effect=RuntimeError("network unavailable")), \
                 patch("scripts.update_portable.datetime") as clock:
                clock.now.return_value.strftime.return_value = "attempt"
                with self.assertRaisesRegex(RuntimeError, "network unavailable"):
                    with _prepare_dependency_stage(
                        root / "python.exe", "0.50.0", root / "manifest.json", {},
                        state, source, "requirements", {}, preflight_only=False,
                        pip_network=PipNetworkConfig(),
                    ):
                        self.fail("dependency stage must not yield after probe failure")
            self.assertFalse((state / "transactions" / "attempt-0-50-0").exists())

    def test_dependency_stage_cleans_directory_when_requirement_planning_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            source = {"target_version": "0.50.0"}
            with patch("scripts.update_portable._ensure_pip_connectivity"), \
                 patch("scripts.update_portable.write_requirement_plan",
                       side_effect=RuntimeError("stop after connectivity")), \
                 patch("scripts.update_portable.datetime") as clock:
                clock.now.return_value.strftime.return_value = "attempt"
                with self.assertRaisesRegex(RuntimeError, "stop after connectivity"):
                    with _prepare_dependency_stage(
                        root / "python.exe", "0.50.0", root / "manifest.json", {},
                        state, source, "requirements", {}, preflight_only=False,
                        pip_network=PipNetworkConfig(),
                    ):
                        pass
            self.assertFalse((state / "transactions" / "attempt-0-50-0").exists())


    def test_dependency_stage_retry_repeats_only_dependency_preparation(self):
        source = {"old_version": "0.50.0", "target_version": "0.51.0"}
        prepared = {"preflight_only": True}
        calls = []

        @__import__("contextlib").contextmanager
        def fake_stage(*args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                raise PipNetworkOperationError("pip download network failure")
            yield prepared

        with patch(
            "scripts.update_portable._prepare_dependency_stage",
            side_effect=fake_stage,
        ) as stage:
            with patch("builtins.input", return_value="Y") as prompt:
                with _prepare_dependency_stage_with_retry(
                    Path("python.exe"), "0.51.0", Path("manifest.json"), {},
                    Path("state"), source, "requirements", {},
                    preflight_only=False, pip_network=PipNetworkConfig(),
                ) as result:
                    self.assertIs(result, prepared)

        self.assertEqual(stage.call_count, 2)
        self.assertIs(calls[0][0][5], source)
        self.assertIs(calls[1][0][5], source)
        self.assertEqual(calls[0], calls[1])
        prompt.assert_called_once()

    def test_dependency_stage_retry_exit_does_not_retry(self):
        source = {"old_version": "0.50.0", "target_version": "0.51.0"}

        @__import__("contextlib").contextmanager
        def failed_stage(*args, **kwargs):
            raise PipNetworkOperationError("pip index connection refused")
            yield  # pragma: no cover

        with patch(
            "scripts.update_portable._prepare_dependency_stage",
            side_effect=failed_stage,
        ) as stage:
            with patch("builtins.input", return_value="N") as prompt:
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    with _prepare_dependency_stage_with_retry(
                        Path("python.exe"), "0.51.0", Path("manifest.json"), {},
                        Path("state"), source, "requirements", {},
                        preflight_only=False, pip_network=PipNetworkConfig(),
                    ):
                        self.fail("cancelled dependency stage must not yield")

        stage.assert_called_once()
        prompt.assert_called_once()

    def test_dependency_stage_retry_does_not_retry_non_network_failure(self):
        source = {"old_version": "0.50.0", "target_version": "0.51.0"}

        @__import__("contextlib").contextmanager
        def failed_stage(*args, **kwargs):
            raise RuntimeError("invalid dependency plan")
            yield  # pragma: no cover

        with patch(
            "scripts.update_portable._prepare_dependency_stage",
            side_effect=failed_stage,
        ) as stage:
            with patch("builtins.input") as prompt:
                with self.assertRaisesRegex(RuntimeError, "invalid dependency plan"):
                    with _prepare_dependency_stage_with_retry(
                        Path("python.exe"), "0.51.0", Path("manifest.json"), {},
                        Path("state"), source, "requirements", {},
                        preflight_only=False, pip_network=PipNetworkConfig(),
                    ):
                        self.fail("failed dependency stage must not yield")

        stage.assert_called_once()
        prompt.assert_not_called()

    def test_dependency_configuration_cancellation_does_not_offer_stage_retry(self):
        source = {"old_version": "0.50.0", "target_version": "0.51.0"}

        @__import__("contextlib").contextmanager
        def cancelled_stage(*args, **kwargs):
            raise PipNetworkConfigurationCancelled("configuration cancelled")
            yield  # pragma: no cover

        with patch(
            "scripts.update_portable._prepare_dependency_stage",
            side_effect=cancelled_stage,
        ) as stage:
            with patch("builtins.input") as prompt:
                with self.assertRaisesRegex(PipNetworkConfigurationCancelled, "cancelled"):
                    with _prepare_dependency_stage_with_retry(
                        Path("python.exe"), "0.51.0", Path("manifest.json"), {},
                        Path("state"), source, "requirements", {},
                        preflight_only=False, pip_network=PipNetworkConfig(),
                    ):
                        self.fail("cancelled configuration must not yield")

        stage.assert_called_once()
        prompt.assert_not_called()

    def test_pip_network_error_classification_is_limited_to_network_failures(self):
        from scripts.update_portable import _looks_like_pip_network_failure

        self.assertTrue(_looks_like_pip_network_failure(
            "ERROR: Could not fetch URL https://pypi.org/simple/pip/: "
            "ConnectionError: HTTPSConnectionPool connection timed out"
        ))
        self.assertTrue(_looks_like_pip_network_failure(
            "ProxyError: Cannot connect to proxy"
        ))
        self.assertFalse(_looks_like_pip_network_failure(
            "ERROR: No matching distribution found for sample-package"
        ))
        self.assertFalse(_looks_like_pip_network_failure(
            "ERROR: ResolutionImpossible"
        ))

    def test_source_stage_retry_repeats_only_source_preparation(self):
        source = {"old_version": "0.50.0", "target_version": "0.51.0"}
        with patch(
            "scripts.update_portable._prepare_source_stage",
            side_effect=[
                RuntimeError("Configured proxy fetch failed: connection refused"),
                (source, "requirements"),
            ],
        ) as prepare:
            with patch("builtins.input", return_value="Y") as prompt:
                result = _prepare_source_stage_with_retry(
                    Path("portable"), Path("ComfyUI"), "0.51.0", Path("state"),
                    preflight_only=False, proxy="http://127.0.0.1:8080",
                    mirror=None, pip_network=PipNetworkConfig(proxy="http://127.0.0.1:8080"),
                )
        self.assertEqual(result, (source, "requirements"))
        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(prompt.call_count, 1)

    def test_source_stage_retry_exit_does_not_retry(self):
        with patch(
            "scripts.update_portable._prepare_source_stage",
            side_effect=RuntimeError("Configured GitHub mirror fetch failed: timeout"),
        ) as prepare:
            with patch("builtins.input", return_value="N") as prompt:
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    _prepare_source_stage_with_retry(
                        Path("portable"), Path("ComfyUI"), "0.51.0", Path("state"),
                        preflight_only=False, proxy=None,
                        mirror="https://mirror.example/", pip_network=PipNetworkConfig(),
                    )
        prepare.assert_called_once()
        prompt.assert_called_once()

    def test_source_stage_retry_does_not_retry_non_network_failure(self):
        with patch(
            "scripts.update_portable._prepare_source_stage",
            side_effect=RuntimeError("working tree is dirty"),
        ) as prepare:
            with patch("builtins.input") as prompt:
                with self.assertRaisesRegex(RuntimeError, "working tree is dirty"):
                    _prepare_source_stage_with_retry(
                        Path("portable"), Path("ComfyUI"), "0.51.0", Path("state"),
                        preflight_only=False, proxy=None, mirror=None,
                        pip_network=PipNetworkConfig(),
                    )
        prepare.assert_called_once()
        prompt.assert_not_called()



class PortableUpdaterBilingualPromptTests(unittest.TestCase):
    def test_network_prompts_are_bilingual(self):
        source = (Path(__file__).parents[1] / "scripts" / "update_portable.py").read_text(encoding="utf-8")
        required = (
            "PyPI 连通性测试失败。",
            "PyPI connectivity test failed:",
            "直接按 Enter 取消。",
            "Enter a proxy URL",
            "PyPI 连接配置已取消。",
            "请输入有效的 HTTP(S) 代理或 PyPI 镜像 URL。",
            "Enter a valid HTTP(S) proxy or PyPI mirror URL.",
            "重新执行当前阶段",
            "Retry the current stage",
            "正在重新执行源码准备阶段",
            "正在重新执行依赖准备阶段",
            "源码准备阶段已取消",
            "Source preparation stage was cancelled.",
            "依赖准备阶段已取消",
            "Dependency preparation stage was cancelled.",
            "请输入 Y 或 N。Please enter Y or N.",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, source)

if __name__ == "__main__":
    unittest.main()

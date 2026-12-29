from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.update_transaction import (
    build_transaction_plan,
    build_transaction_plan_from_environment,
    load_transaction_journal,
    verify_install_artifacts,
    verify_rollback_artifacts,
    write_transaction_journal,
    transition_transaction_journal,
)


def make_wheel_bytes(name: str, version: str) -> bytes:
    from io import BytesIO
    buffer = BytesIO()
    dist = name.replace("-", "_")
    info = f"{dist}-{version}.dist-info"
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            f"{info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n",
        )
        archive.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    return buffer.getvalue()


def report_entry(name, version, filename, data):
    return {
        "metadata": {"name": name, "version": version},
        "download_info": {
            "url": f"https://packages.example/{filename}",
            "archive_info": {
                "hashes": {"sha256": hashlib.sha256(data).hexdigest()}
            },
        },
    }


def make_wheel(path: Path, name: str, version: str):
    path.write_bytes(make_wheel_bytes(name, version))


class TransactionPlanTests(unittest.TestCase):
    def test_records_replacements_new_packages_and_original_hash(self):
        original_hash = "a" * 64
        target = make_wheel_bytes("comfy-aimdo", "0.6.3")
        report = {
            "install": [
                report_entry("comfy-aimdo", "0.6.3", "comfy_aimdo-0.6.3.whl", target),
                report_entry("new-helper", "1.2.0", "new_helper-1.2.0.whl", b"helper"),
            ]
        }
        plan = build_transaction_plan(
            report,
            {"Comfy_Aimdo": "0.6.2", "torch": "2.14.1+xpu"},
            {"comfy-aimdo": original_hash},
        )
        self.assertEqual(plan["rollback_requirements"], ["comfy-aimdo==0.6.2"])
        self.assertEqual(plan["rollback_blockers"], [])
        self.assertEqual(plan["install"][0]["previous_artifact_sha256"], original_hash)
        self.assertEqual(plan["newly_introduced"], ["new-helper"])

    def test_marks_missing_original_hash_as_rollback_blocker(self):
        target = make_wheel_bytes("comfy-aimdo", "0.6.3")
        plan = build_transaction_plan(
            {"install": [report_entry("comfy-aimdo", "0.6.3", "aimdo.whl", target)]},
            {"comfy-aimdo": "0.6.2"},
        )
        self.assertEqual(plan["rollback_blockers"], ["comfy-aimdo"])
        with tempfile.TemporaryDirectory() as temp:
            make_wheel(Path(temp) / "comfy_aimdo-0.6.2.whl", "comfy-aimdo", "0.6.2")
            with self.assertRaisesRegex(RuntimeError, "original SHA256 is missing"):
                verify_rollback_artifacts(
                    plan["rollback_requirements"], Path(temp), {}
                )

    def test_rejects_invalid_original_hash(self):
        target = make_wheel_bytes("demo", "1.1")
        with self.assertRaisesRegex(RuntimeError, "Invalid original artifact SHA256"):
            build_transaction_plan(
                {"install": [report_entry("demo", "1.1", "demo.whl", target)]},
                {"demo": "1.0"},
                {"demo": "not-a-hash"},
            )

    def test_rejects_report_without_sha256(self):
        report = {
            "install": [{
                "metadata": {"name": "demo", "version": "1.0"},
                "download_info": {
                    "url": "https://packages.example/demo-1.0.whl",
                    "archive_info": {"hashes": {}},
                },
            }]
        }
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            build_transaction_plan(report, {})

    def test_rejects_duplicate_normalized_names(self):
        report = {
            "install": [
                report_entry("demo-pkg", "1.0", "a.whl", b"wheel"),
                report_entry("demo_pkg", "1.1", "b.whl", b"wheel"),
            ]
        }
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            build_transaction_plan(report, {})

    def test_verifies_target_hash_and_wheel_identity(self):
        data = make_wheel_bytes("demo", "1.0")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", data)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "demo-1.0.whl").write_bytes(data)
            self.assertEqual(len(verify_install_artifacts(plan, root)), 1)
            wrong_identity = make_wheel_bytes("other", "1.0")
            (root / "demo-1.0.whl").write_bytes(wrong_identity)
            plan["install"][0]["artifact_sha256"] = hashlib.sha256(wrong_identity).hexdigest()
            with self.assertRaisesRegex(RuntimeError, "Wheel metadata mismatch"):
                verify_install_artifacts(plan, root)

    def test_rejects_target_hash_mismatch(self):
        data = make_wheel_bytes("demo", "1.0")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", data)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "demo-1.0.whl").write_bytes(b"tampered")
            with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
                verify_install_artifacts(plan, root)

    def test_rejects_missing_target_artifact(self):
        data = make_wheel_bytes("demo", "1.0")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", data)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "missing"):
                verify_install_artifacts(plan, Path(temp))

    def test_accepts_only_original_hash_matching_rollback_wheel(self):
        original = make_wheel_bytes("comfy-aimdo", "0.6.2")
        expected = hashlib.sha256(original).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel = root / "comfy_aimdo-0.6.2-py3-none-any.whl"
            wheel.write_bytes(original)
            records = verify_rollback_artifacts(
                ["comfy-aimdo==0.6.2"], root, {"comfy-aimdo": expected}
            )
            self.assertEqual(records[0][0], "comfy-aimdo")
            self.assertEqual(records[0][1], wheel.name)
            self.assertEqual(records[0][2], expected)

    def test_rejects_same_version_different_build(self):
        original = make_wheel_bytes("comfy-aimdo", "0.6.2") + b"original-build-marker"
        original_hash = hashlib.sha256(original).hexdigest()
        different_build = make_wheel_bytes("comfy-aimdo", "0.6.2")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "comfy_aimdo-0.6.2-py3-none-any.whl").write_bytes(different_build)
            with self.assertRaisesRegex(RuntimeError, "Missing exact rollback wheel"):
                verify_rollback_artifacts(
                    ["comfy-aimdo==0.6.2"], root, {"comfy-aimdo": original_hash}
                )

    def test_rejects_missing_or_wrong_rollback_wheel(self):
        original = make_wheel_bytes("comfy-aimdo", "0.6.2")
        expected = hashlib.sha256(original).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_wheel(root / "comfy_aimdo-0.6.3-py3-none-any.whl", "comfy-aimdo", "0.6.3")
            with self.assertRaisesRegex(RuntimeError, "Missing exact rollback wheel"):
                verify_rollback_artifacts(
                    ["comfy-aimdo==0.6.2"], root, {"comfy-aimdo": expected}
                )

    def test_journal_records_exact_recovery_evidence(self):
        data = make_wheel_bytes("demo", "1.0")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", data)]},
            {"demo": "0.9"},
            {"demo": "b" * 64},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            rollback = [("demo", "demo-0.9.whl", "b" * 64)]
            write_transaction_journal(path, plan, rollback_artifacts=rollback)
            loaded = load_transaction_journal(path)
            self.assertEqual(loaded["phase"], "prepared")
            self.assertEqual(loaded["rollback_requirements"], ["demo==0.9"])
            self.assertTrue(loaded["rollback_artifacts"][0]["matches_original"])
            self.assertEqual(loaded["rollback_artifacts"][0]["sha256"], "b" * 64)

            with self.assertRaisesRegex(RuntimeError, "already exists"):
                write_transaction_journal(
                    path, plan, phase="rolling_back_dependencies",
                    rollback_artifacts=rollback,
                )
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            with self.assertRaisesRegex(RuntimeError, "Invalid transaction phase"):
                write_transaction_journal(Path(temp) / "invalid.json", plan, phase="finished")

    def test_journal_transition_rejects_updates_to_immutable_fields(self):
        data = make_wheel_bytes("demo", "1.0")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", data)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, plan)
            for field, value in (
                ("schema_version", 999),
                ("phase", "verified"),
                ("install", []),
                ("rollback_requirements", ["unexpected==1.0"]),
                ("rollback_artifacts", []),
            ):
                with self.subTest(field=field):
                    with self.assertRaisesRegex(RuntimeError, "immutable or unsupported"):
                        transition_transaction_journal(path, "prepared", {field: value})
            journal = load_transaction_journal(path)
            self.assertEqual(journal["phase"], "prepared")
            self.assertEqual(journal["install"][0]["name"], "demo")

    def test_journal_transition_rejects_invalid_recovery_metadata_before_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            })
            original = path.read_bytes()
            invalid_updates = (
                {"failed_phase": "not-a-phase"},
                {"rollback_failed_phase": "source_updating"},
                {"last_error": {"unexpected": "object"}},
            )
            for updates in invalid_updates:
                with self.subTest(updates=updates):
                    with self.assertRaises(RuntimeError):
                        transition_transaction_journal(path, "prepared", updates)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(load_transaction_journal(path)["phase"], "prepared")

    def test_journal_transition_accepts_only_recovery_metadata_updates(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            })
            updated = transition_transaction_journal(
                path, "prepared", {"failed_phase": "prepared", "last_error": "test"}
            )
            self.assertEqual(updated["failed_phase"], "prepared")
            self.assertEqual(updated["last_error"], "test")


    def test_journal_writer_fsyncs_and_cleans_unique_temporary_files(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            real_fsync = transaction_module.os.fsync
            with patch.object(
                transaction_module.os,
                "fsync",
                wraps=real_fsync,
            ) as fsync:
                write_transaction_journal(path, plan)
                transition_transaction_journal(path, "source_updating")
            self.assertGreaterEqual(fsync.call_count, 2)
            self.assertEqual(load_transaction_journal(path)["phase"], "source_updating")
            self.assertEqual(list(Path(temp).glob("*.tmp")), [])
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_replace_failure_preserves_previous_record_and_cleans_temp(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            with patch.object(
                transaction_module.os,
                "replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaisesRegex(OSError, "simulated replace failure"):
                    transition_transaction_journal(path, "source_updating")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_write_failure_preserves_previous_record_and_cleans_temp(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_fdopen = transaction_module.os.fdopen

            class FailingWriter:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self.stream.close()

                def write(self, data):
                    raise OSError("simulated journal write failure")

                def flush(self):
                    return self.stream.flush()

                def fileno(self):
                    return self.stream.fileno()

            def failing_fdopen(descriptor, mode):
                return FailingWriter(real_fdopen(descriptor, mode))

            with patch.object(
                transaction_module.os, "fdopen", side_effect=failing_fdopen
            ):
                with self.assertRaisesRegex(OSError, "simulated journal write failure"):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_flush_failure_preserves_previous_record_and_cleans_temp(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_fdopen = transaction_module.os.fdopen

            class FailingFlushWriter:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self.stream.close()

                def write(self, data):
                    return self.stream.write(data)

                def flush(self):
                    raise OSError("simulated journal flush failure")

                def fileno(self):
                    return self.stream.fileno()

            def failing_fdopen(descriptor, mode):
                return FailingFlushWriter(real_fdopen(descriptor, mode))

            with patch.object(
                transaction_module.os, "fdopen", side_effect=failing_fdopen
            ):
                with self.assertRaisesRegex(OSError, "simulated journal flush failure"):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_fsync_failure_preserves_previous_record_and_cleans_temp(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()

            with patch.object(
                transaction_module.os,
                "fsync",
                side_effect=OSError("simulated journal fsync failure"),
            ):
                with self.assertRaisesRegex(OSError, "simulated journal fsync failure"):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_directory_close_failure_keeps_replaced_record(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        if transaction_module.os.name == "nt":
            self.skipTest("Directory descriptors are not used on Windows.")

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()

            with patch.object(
                transaction_module.os,
                "close",
                side_effect=OSError("simulated journal directory close failure"),
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated journal directory close failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertNotEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "source_updating")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_directory_fsync_failure_keeps_replaced_record(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()

            with patch.object(
                transaction_module,
                "_fsync_parent_directory",
                side_effect=OSError("simulated journal directory fsync failure"),
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated journal directory fsync failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertNotEqual(path.read_bytes(), original)
            self.assertEqual(
                load_transaction_journal(path)["phase"], "source_updating"
            )
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_replace_and_temporary_cleanup_failures_preserve_record(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_unlink = Path.unlink
            cleanup_attempts = []

            def fail_temporary_cleanup(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    cleanup_attempts.append(candidate)
                    raise OSError("simulated temporary cleanup failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(
                transaction_module.os,
                "replace",
                side_effect=OSError("simulated replace failure"),
            ), patch.object(
                Path, "unlink", new=fail_temporary_cleanup
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated temporary cleanup failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(len(cleanup_attempts), 1)
            self.assertTrue(cleanup_attempts[0].exists())
            cleanup_attempts[0].unlink()

    def test_journal_json_serialization_failure_closes_descriptor_and_cleans_temp(self):
        import os
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_mkstemp = tempfile.mkstemp
            created_descriptors = []

            def recording_mkstemp(*args, **kwargs):
                descriptor, temporary_name = real_mkstemp(*args, **kwargs)
                created_descriptors.append(descriptor)
                return descriptor, temporary_name

            with patch(
                "tempfile.mkstemp", side_effect=recording_mkstemp
            ), patch.object(
                transaction_module.json,
                "dumps",
                side_effect=TypeError("simulated journal JSON serialization failure"),
            ):
                with self.assertRaisesRegex(
                    TypeError, "simulated journal JSON serialization failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])
            self.assertEqual(len(created_descriptors), 1)
            descriptor = created_descriptors[0]
            try:
                os.fstat(descriptor)
            except OSError:
                pass
            else:
                os.close(descriptor)
                self.fail("journal descriptor remained open after JSON serialization failure")

    def test_journal_stream_close_failure_preserves_previous_record_and_cleans_temp(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_fdopen = transaction_module.os.fdopen

            class CloseFailingWriter:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self.stream.close()
                    raise OSError("simulated journal stream close failure")

                def write(self, data):
                    return self.stream.write(data)

                def flush(self):
                    return self.stream.flush()

                def fileno(self):
                    return self.stream.fileno()

            def close_failing_fdopen(descriptor, mode):
                return CloseFailingWriter(real_fdopen(descriptor, mode))

            with patch.object(
                transaction_module.os, "fdopen", side_effect=close_failing_fdopen
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated journal stream close failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_fdopen_failure_preserves_previous_record_and_cleans_temp(self):
        import os
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            descriptors = []

            def fail_fdopen(descriptor, mode):
                descriptors.append(descriptor)
                os.close(descriptor)
                raise OSError("simulated journal fdopen failure")

            with patch.object(
                transaction_module.os, "fdopen", side_effect=fail_fdopen
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated journal fdopen failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(len(descriptors), 1)
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_temporary_creation_failure_preserves_previous_record(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()

            with patch(
                "tempfile.mkstemp",
                side_effect=OSError("simulated journal temporary creation failure"),
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated journal temporary creation failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_journal_write_and_temporary_cleanup_failures_preserve_record(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_fdopen = transaction_module.os.fdopen
            real_unlink = Path.unlink
            cleanup_attempts = []

            class FailingWriter:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self.stream.close()

                def write(self, data):
                    raise OSError("simulated journal write failure")

                def flush(self):
                    return self.stream.flush()

                def fileno(self):
                    return self.stream.fileno()

            def failing_fdopen(descriptor, mode):
                return FailingWriter(real_fdopen(descriptor, mode))

            def fail_temporary_cleanup(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    cleanup_attempts.append(candidate)
                    raise OSError("simulated temporary cleanup failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(
                transaction_module.os, "fdopen", side_effect=failing_fdopen
            ), patch.object(
                Path, "unlink", new=fail_temporary_cleanup
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated temporary cleanup failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(len(cleanup_attempts), 1)
            self.assertTrue(cleanup_attempts[0].exists())
            cleanup_attempts[0].unlink()

    def test_journal_flush_and_temporary_cleanup_failures_preserve_record(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_fdopen = transaction_module.os.fdopen
            real_unlink = Path.unlink
            cleanup_attempts = []

            class FailingFlushWriter:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    self.stream.close()

                def write(self, data):
                    return self.stream.write(data)

                def flush(self):
                    raise OSError("simulated journal flush failure")

                def fileno(self):
                    return self.stream.fileno()

            def failing_fdopen(descriptor, mode):
                return FailingFlushWriter(real_fdopen(descriptor, mode))

            def fail_temporary_cleanup(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    cleanup_attempts.append(candidate)
                    raise OSError("simulated temporary cleanup failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(
                transaction_module.os, "fdopen", side_effect=failing_fdopen
            ), patch.object(
                Path, "unlink", new=fail_temporary_cleanup
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated temporary cleanup failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(len(cleanup_attempts), 1)
            self.assertTrue(cleanup_attempts[0].exists())
            cleanup_attempts[0].unlink()

    def test_journal_fsync_and_temporary_cleanup_failures_preserve_record(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            original = path.read_bytes()
            real_unlink = Path.unlink
            cleanup_attempts = []

            def fail_temporary_cleanup(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    cleanup_attempts.append(candidate)
                    raise OSError("simulated temporary cleanup failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(
                transaction_module.os,
                "fsync",
                side_effect=OSError("simulated journal fsync failure"),
            ), patch.object(
                Path, "unlink", new=fail_temporary_cleanup
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated temporary cleanup failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(len(cleanup_attempts), 1)
            self.assertTrue(cleanup_attempts[0].exists())
            cleanup_attempts[0].unlink()

    def test_initial_journal_link_and_temporary_cleanup_failures_publish_nothing(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            real_unlink = Path.unlink
            cleanup_attempts = []

            def fail_temporary_cleanup(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    cleanup_attempts.append(candidate)
                    raise OSError("simulated initial journal cleanup failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(
                transaction_module.os,
                "link",
                side_effect=OSError("simulated initial journal link failure"),
            ), patch.object(
                Path, "unlink", new=fail_temporary_cleanup
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated initial journal cleanup failure"
                ):
                    write_transaction_journal(path, plan)

            self.assertFalse(path.exists())
            self.assertEqual(len(cleanup_attempts), 1)
            self.assertTrue(cleanup_attempts[0].exists())
            cleanup_attempts[0].unlink()

    def test_initial_journal_unlink_failure_keeps_published_record_recoverable(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            real_unlink = Path.unlink
            unlink_attempts = []

            def fail_first_temporary_unlink(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    unlink_attempts.append(candidate)
                    if len(unlink_attempts) == 1:
                        raise OSError("simulated initial journal unlink failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(Path, "unlink", new=fail_first_temporary_unlink):
                with self.assertRaisesRegex(
                    OSError, "simulated initial journal unlink failure"
                ):
                    write_transaction_journal(path, plan)

            self.assertTrue(path.exists())
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(len(unlink_attempts), 2)
            self.assertFalse(unlink_attempts[0].exists())
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_initial_journal_link_race_and_temporary_cleanup_failure_preserve_competitor(self):
        from unittest.mock import patch
        import scripts.update_transaction as transaction_module

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            competitor = path.read_bytes()
            real_unlink = Path.unlink
            cleanup_attempts = []

            def lose_race_to_existing_journal(source, destination):
                raise FileExistsError("simulated competing journal publication")

            def fail_first_temporary_cleanup(candidate, *args, **kwargs):
                if candidate.name.startswith(f".{path.name}.") and candidate.suffix == ".tmp":
                    cleanup_attempts.append(candidate)
                    if len(cleanup_attempts) == 1:
                        raise OSError("simulated race cleanup failure")
                return real_unlink(candidate, *args, **kwargs)

            with patch.object(
                transaction_module.os, "link",
                side_effect=lose_race_to_existing_journal,
            ), patch.object(
                Path, "unlink", new=fail_first_temporary_cleanup
            ):
                with self.assertRaisesRegex(OSError, "simulated race cleanup failure"):
                    write_transaction_journal(path, plan)

            self.assertEqual(path.read_bytes(), competitor)
            # os.link() raised before publication; the finally block makes
            # one cleanup attempt. If that unlink also fails, the staged
            # temporary file remains, but the competing journal is untouched.
            self.assertEqual(len(cleanup_attempts), 1)
            self.assertTrue(cleanup_attempts[0].exists())
            self.assertEqual(
                load_transaction_journal(path)["phase"],
                "prepared",
            )
            cleanup_attempts[0].unlink()
            self.assertEqual(list(Path(temp).glob(".*.tmp")), [])

    def test_initial_journal_publication_is_complete_and_exclusive(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            plan = {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            }
            write_transaction_journal(path, plan)
            raw = path.read_bytes()
            self.assertTrue(raw.endswith(b"\n"))
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                write_transaction_journal(path, plan)
            self.assertEqual(path.read_bytes(), raw)



    def test_journal_loader_rejects_incomplete_install_entry(self):
        import json

        target = make_wheel_bytes("demo", "1.1")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.1", "demo-1.1.whl", target)]},
            {"demo": "1.0"},
            {"demo": "a" * 64},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(
                path, plan,
                rollback_artifacts=[("demo", "demo-1.0.whl", "a" * 64)],
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            del payload["install"][0]["artifact_sha256"]
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "install entry 0 is incomplete"):
                load_transaction_journal(path)

    def test_journal_loader_rejects_rollback_plan_mismatch(self):
        import json

        target = make_wheel_bytes("demo", "1.1")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.1", "demo-1.1.whl", target)]},
            {"demo": "1.0"},
            {"demo": "a" * 64},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(
                path, plan,
                rollback_artifacts=[("demo", "demo-1.0.whl", "a" * 64)],
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["rollback_requirements"] = ["demo==0.8"]
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "rollback requirements do not match"):
                load_transaction_journal(path)

    def test_journal_loader_rejects_inconsistent_package_classifications(self):
        import json

        target = make_wheel_bytes("demo", "1.1")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.1", "demo-1.1.whl", target)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, plan)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["newly_introduced"] = []
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "newly introduced packages do not match"):
                load_transaction_journal(path)

    def test_journal_loader_rejects_rollback_artifact_not_matching_original(self):
        import json

        target = make_wheel_bytes("demo", "1.1")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.1", "demo-1.1.whl", target)]},
            {"demo": "1.0"},
            {"demo": "a" * 64},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(
                path, plan,
                rollback_artifacts=[("demo", "demo-1.0.whl", "a" * 64)],
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["rollback_artifacts"][0]["sha256"] = "b" * 64
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "does not match the original install plan"):
                load_transaction_journal(path)

    def test_journal_loader_rejects_non_integer_schema_version(self):
        import json

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            })
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["schema_version"] = True
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "schema"):
                load_transaction_journal(path)

    def test_journal_loader_rejects_duplicate_install_packages(self):
        import json

        target = make_wheel_bytes("demo", "1.1")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.1", "demo-1.1.whl", target)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, plan)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["install"].append(dict(payload["install"][0]))
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "duplicate install package"):
                load_transaction_journal(path)



    def test_journal_loader_rejects_non_string_rollback_failed_phase(self):
        import json

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            })
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["phase"] = "rollback_failed"
            payload["failed_phase"] = "source_updating"
            payload["rollback_failed_phase"] = []
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "rollback_failed_phase"):
                load_transaction_journal(path)

    def test_journal_loader_rejects_non_string_last_error(self):
        import json

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, {
                "install": [],
                "rollback_requirements": [],
                "rollback_blockers": [],
                "newly_introduced": [],
            })
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["last_error"] = {"unexpected": "object"}
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "last_error"):
                load_transaction_journal(path)

    def test_journal_loader_requires_rollback_artifact_for_each_known_original(self):
        import json

        target = make_wheel_bytes("demo", "1.1")
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.1", "demo-1.1.whl", target)]},
            {"demo": "1.0"},
            {"demo": "a" * 64},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(
                path, plan,
                rollback_artifacts=[("demo", "demo-1.0.whl", "a" * 64)],
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["rollback_artifacts"] = []
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "do not cover every package"):
                load_transaction_journal(path)



class EnvironmentTransactionIntegrationTests(unittest.TestCase):
    def test_collects_environment_provenance_into_plan(self):
        import json
        from dataclasses import dataclass

        @dataclass
        class FakeDistribution:
            name: str
            version: str
            direct_url: str | None = None

            @property
            def metadata(self):
                return {"Name": self.name}

            def read_text(self, filename):
                return self.direct_url if filename == "direct_url.json" else None

        original_hash = "f" * 64
        direct_url = json.dumps({
            "url": "file:///original/comfy_aimdo.whl",
            "archive_info": {"hashes": {"sha256": original_hash}},
        })
        target = make_wheel_bytes("comfy-aimdo", "0.6.3")
        plan = build_transaction_plan_from_environment(
            {"install": [report_entry("comfy-aimdo", "0.6.3", "aimdo.whl", target)]},
            distributions=[
                FakeDistribution("Comfy_Aimdo", "0.6.2", direct_url),
                FakeDistribution("torch", "2.14.1+xpu"),
            ],
        )

        self.assertEqual(plan["rollback_requirements"], ["comfy-aimdo==0.6.2"])
        self.assertEqual(plan["rollback_blockers"], [])
        self.assertEqual(
            plan["install"][0]["previous_artifact_sha256"],
            original_hash,
        )
        self.assertEqual(
            plan["installed_provenance"]["comfy-aimdo"]["archive_sha256"],
            original_hash,
        )
        self.assertEqual(
            plan["installed_provenance"]["torch"]["status"],
            "missing_direct_url",
        )

    def test_missing_provenance_flows_into_rollback_blocker(self):
        from dataclasses import dataclass

        @dataclass
        class FakeDistribution:
            name: str
            version: str

            @property
            def metadata(self):
                return {"Name": self.name}

            def read_text(self, filename):
                return None

        target = make_wheel_bytes("comfy-aimdo", "0.6.3")
        plan = build_transaction_plan_from_environment(
            {"install": [report_entry("comfy-aimdo", "0.6.3", "aimdo.whl", target)]},
            distributions=[FakeDistribution("comfy-aimdo", "0.6.2")],
        )

        self.assertEqual(plan["rollback_blockers"], ["comfy-aimdo"])
        self.assertEqual(
            plan["installed_provenance"]["comfy-aimdo"]["status"],
            "missing_direct_url",
        )


    def test_managed_baseline_flows_into_exact_rollback_plan(self):
        from dataclasses import dataclass

        @dataclass
        class FakeDistribution:
            name: str
            version: str

            @property
            def metadata(self):
                return {"Name": self.name}

            def read_text(self, filename):
                return None

        original_hash = "a" * 64
        target = make_wheel_bytes("comfy-aimdo", "0.6.3")
        plan = build_transaction_plan_from_environment(
            {"install": [report_entry("comfy-aimdo", "0.6.3", "aimdo.whl", target)]},
            distributions=[FakeDistribution("comfy-aimdo", "0.6.2")],
            managed_baseline={
                "comfy-aimdo": {
                    "version": "0.6.2",
                    "filename": "comfy_aimdo-0.6.2-py3-none-any.whl",
                    "url": "https://example.invalid/comfy_aimdo-0.6.2-py3-none-any.whl",
                    "sha256": original_hash,
                }
            },
        )

        self.assertEqual(plan["rollback_requirements"], ["comfy-aimdo==0.6.2"])
        self.assertEqual(plan["rollback_blockers"], [])
        self.assertEqual(plan["install"][0]["previous_artifact_sha256"], original_hash)
        self.assertEqual(
            plan["installed_provenance"]["comfy-aimdo"]["source"],
            "managed_baseline",
        )


if __name__ == "__main__":
    unittest.main()

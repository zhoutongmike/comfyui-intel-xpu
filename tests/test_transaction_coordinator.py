from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from scripts.transaction_coordinator import (
    TransactionLockError,
    _transaction_lock,
    updater_lock,
    recover_transaction,
    run_transaction,
)


def _project_child_code(code: str) -> str:
    """Make the project importable in isolated embedded-Python child processes."""
    project_root = Path(__file__).resolve().parents[1]
    return f"import sys; sys.path.insert(0, {str(project_root)!r})\n" + code

from scripts.update_transaction import (
    load_transaction_journal,
    transition_transaction_journal,
    write_transaction_journal,
)
from scripts.managed_baseline import (
    build_managed_artifact_baseline,
    managed_baseline_digest,
    read_managed_artifact_baseline_payload,
    write_managed_artifact_baseline,
)


def make_plan():
    return {
        "install": [],
        "rollback_requirements": [],
        "rollback_blockers": [],
        "newly_introduced": [],
    }


class CoordinatorTests(unittest.TestCase):
    def test_successful_transaction_persists_every_phase(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            calls = []
            result = run_transaction(
                path,
                make_plan(),
                source_update=lambda: calls.append("source"),
                dependency_install=lambda: calls.append("dependencies"),
                verify=lambda: calls.append("verify"),
                rollback_dependencies=lambda: calls.append("rollback-dependencies"),
                rollback_source=lambda: calls.append("rollback-source"),
                metadata={"target_version": "0.51.0", "target_commit": "abc123"},
            )
            self.assertEqual(result, "verified")
            self.assertEqual(calls, ["source", "dependencies", "verify"])
            journal = load_transaction_journal(path)
            self.assertEqual(journal["phase"], "verified")
            self.assertEqual(journal["metadata"]["target_version"], "0.51.0")

    def test_dependency_failure_rolls_back_dependencies_then_source(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            calls = []

            def fail_install():
                calls.append("install")
                raise RuntimeError("simulated pip failure")

            with self.assertRaisesRegex(RuntimeError, "was rolled back"):
                run_transaction(
                    path, make_plan(),
                    source_update=lambda: calls.append("source"),
                    dependency_install=fail_install,
                    verify=lambda: calls.append("verify"),
                    rollback_dependencies=lambda: calls.append("rollback-dependencies"),
                    rollback_source=lambda: calls.append("rollback-source"),
                )
            self.assertEqual(
                calls,
                ["source", "install", "rollback-dependencies", "rollback-source"],
            )
            journal = load_transaction_journal(path)
            self.assertEqual(journal["phase"], "rolled_back")
            self.assertIn("simulated pip failure", journal["last_error"])

    def test_source_failure_only_rolls_back_source(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            calls = []

            def fail_source():
                calls.append("source")
                raise RuntimeError("checkout failed")

            with self.assertRaisesRegex(RuntimeError, "was rolled back"):
                run_transaction(
                    path, make_plan(),
                    source_update=fail_source,
                    dependency_install=lambda: calls.append("install"),
                    verify=lambda: None,
                    rollback_dependencies=lambda: calls.append("rollback-dependencies"),
                    rollback_source=lambda: calls.append("rollback-source"),
                )
            self.assertEqual(calls, ["source", "rollback-source"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_source_update_side_effect_is_rolled_back_if_phase_write_is_interrupted(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            state = {"source_updated": False}
            calls = []
            original_transition = transition_transaction_journal
            interrupt_once = True

            def interrupt_before_source_updated(journal_path, phase, updates=None):
                nonlocal interrupt_once
                if phase == "source_updated" and interrupt_once:
                    interrupt_once = False
                    raise KeyboardInterrupt("simulated process interruption")
                return original_transition(journal_path, phase, updates)

            def source_update():
                calls.append("source-update")
                state["source_updated"] = True

            def rollback_source():
                calls.append("rollback-source")
                state["source_updated"] = False

            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=interrupt_before_source_updated,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "simulated process interruption"):
                    run_transaction(
                        path,
                        make_plan(),
                        source_update=source_update,
                        dependency_install=lambda: self.fail("dependencies must not run"),
                        verify=lambda: self.fail("verification must not run"),
                        rollback_dependencies=lambda: self.fail("dependencies must not roll back"),
                        rollback_source=rollback_source,
                    )

            self.assertTrue(state["source_updated"])
            self.assertEqual(load_transaction_journal(path)["phase"], "source_updating")

            result = recover_transaction(
                path,
                rollback_dependencies=lambda: self.fail("dependencies must not roll back"),
                rollback_source=rollback_source,
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, ["source-update", "rollback-source"])
            self.assertFalse(state["source_updated"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_dependency_install_side_effect_is_rolled_back_if_phase_write_is_interrupted(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            state = {"source_updated": False, "dependencies_installed": False}
            calls = []
            original_transition = transition_transaction_journal
            interrupt_once = True

            def interrupt_before_dependencies_installed(journal_path, phase, updates=None):
                nonlocal interrupt_once
                if phase == "dependencies_installed" and interrupt_once:
                    interrupt_once = False
                    raise KeyboardInterrupt("simulated process interruption")
                return original_transition(journal_path, phase, updates)

            def source_update():
                calls.append("source-update")
                state["source_updated"] = True

            def dependency_install():
                calls.append("dependency-install")
                state["dependencies_installed"] = True

            def rollback_dependencies():
                calls.append("rollback-dependencies")
                state["dependencies_installed"] = False

            def rollback_source():
                calls.append("rollback-source")
                state["source_updated"] = False

            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=interrupt_before_dependencies_installed,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "simulated process interruption"):
                    run_transaction(
                        path,
                        make_plan(),
                        source_update=source_update,
                        dependency_install=dependency_install,
                        verify=lambda: self.fail("verification must not run"),
                        rollback_dependencies=rollback_dependencies,
                        rollback_source=rollback_source,
                    )

            self.assertEqual(
                load_transaction_journal(path)["phase"], "dependencies_installing"
            )
            self.assertTrue(state["source_updated"])
            self.assertTrue(state["dependencies_installed"])

            result = recover_transaction(
                path,
                rollback_dependencies=rollback_dependencies,
                rollback_source=rollback_source,
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(
                calls,
                [
                    "source-update",
                    "dependency-install",
                    "rollback-dependencies",
                    "rollback-source",
                ],
            )
            self.assertFalse(state["dependencies_installed"])
            self.assertFalse(state["source_updated"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_system_exit_during_dependency_install_preserves_recoverable_state(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            state = {"source_updated": False, "dependencies_installed": False}
            calls = []
            original_transition = transition_transaction_journal

            def exit_before_dependencies_installed(journal_path, phase, updates=None):
                if phase == "dependencies_installed":
                    raise SystemExit(23)
                return original_transition(journal_path, phase, updates)

            def source_update():
                calls.append("source-update")
                state["source_updated"] = True

            def dependency_install():
                calls.append("dependency-install")
                state["dependencies_installed"] = True

            def rollback_dependencies():
                calls.append("rollback-dependencies")
                state["dependencies_installed"] = False

            def rollback_source():
                calls.append("rollback-source")
                state["source_updated"] = False

            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=exit_before_dependencies_installed,
            ):
                with self.assertRaises(SystemExit) as caught:
                    run_transaction(
                        path,
                        make_plan(),
                        source_update=source_update,
                        dependency_install=dependency_install,
                        verify=lambda: self.fail("verification must not run"),
                        rollback_dependencies=rollback_dependencies,
                        rollback_source=rollback_source,
                    )

            self.assertEqual(caught.exception.code, 23)
            self.assertEqual(
                load_transaction_journal(path)["phase"], "dependencies_installing"
            )
            self.assertTrue(state["source_updated"])
            self.assertTrue(state["dependencies_installed"])
            self.assertEqual(calls, ["source-update", "dependency-install"])

            result = recover_transaction(
                path,
                rollback_dependencies=rollback_dependencies,
                rollback_source=rollback_source,
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(
                calls,
                [
                    "source-update",
                    "dependency-install",
                    "rollback-dependencies",
                    "rollback-source",
                ],
            )
            self.assertFalse(state["dependencies_installed"])
            self.assertFalse(state["source_updated"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")


    def test_keyboard_interrupt_during_dependency_install_preserves_recoverable_state(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            state = {"source_updated": False, "dependencies_installed": False}
            calls = []

            def source_update():
                calls.append("source-update")
                state["source_updated"] = True

            def dependency_install():
                calls.append("dependency-install")
                state["dependencies_installed"] = True
                raise KeyboardInterrupt("simulated user interruption")

            def rollback_dependencies():
                calls.append("rollback-dependencies")
                state["dependencies_installed"] = False

            def rollback_source():
                calls.append("rollback-source")
                state["source_updated"] = False

            with self.assertRaisesRegex(KeyboardInterrupt, "simulated user interruption"):
                run_transaction(
                    path,
                    make_plan(),
                    source_update=source_update,
                    dependency_install=dependency_install,
                    verify=lambda: self.fail("verification must not run"),
                    rollback_dependencies=rollback_dependencies,
                    rollback_source=rollback_source,
                )

            self.assertEqual(
                load_transaction_journal(path)["phase"], "dependencies_installing"
            )
            self.assertTrue(state["source_updated"])
            self.assertTrue(state["dependencies_installed"])
            self.assertEqual(calls, ["source-update", "dependency-install"])

            result = recover_transaction(
                path,
                rollback_dependencies=rollback_dependencies,
                rollback_source=rollback_source,
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(
                calls,
                [
                    "source-update",
                    "dependency-install",
                    "rollback-dependencies",
                    "rollback-source",
                ],
            )
            self.assertFalse(state["dependencies_installed"])
            self.assertFalse(state["source_updated"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_interrupted_dependency_install_recovers_after_process_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            transition_transaction_journal(path, "source_updated")
            transition_transaction_journal(path, "dependencies_installing")
            calls = []
            result = recover_transaction(
                path,
                rollback_dependencies=lambda: calls.append("rollback-dependencies"),
                rollback_source=lambda: calls.append("rollback-source"),
            )
            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, ["rollback-dependencies", "rollback-source"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_interrupted_source_update_does_not_touch_dependencies(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            calls = []
            recover_transaction(
                path,
                rollback_dependencies=lambda: calls.append("rollback-dependencies"),
                rollback_source=lambda: calls.append("rollback-source"),
            )
            self.assertEqual(calls, ["rollback-source"])

    def test_recovers_after_initial_journal_link_before_temporary_unlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            child_code = """
import os
import sys
from pathlib import Path
import scripts.update_transaction as update_transaction

journal_path = Path(sys.argv[1])
original_link = os.link

def link_then_exit(source, destination):
    original_link(source, destination)
    # The journal name now exists, but the temporary hard-link name has not
    # yet been removed by _write_journal_payload().
    os._exit(76)

update_transaction.os.link = link_then_exit
update_transaction.write_transaction_journal(
    journal_path,
    {
        "install": [],
        "rollback_requirements": [],
        "rollback_blockers": [],
        "newly_introduced": [],
    },
)
raise AssertionError("expected abrupt process exit")
"""
            child = subprocess.run(
                [sys.executable, "-c", _project_child_code(child_code), str(journal_path)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                timeout=15,
            )

            self.assertEqual(
                child.returncode,
                76,
                msg=f"child stdout: {child.stdout}\\nchild stderr: {child.stderr}",
            )
            self.assertTrue(journal_path.exists())
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"], "prepared"
            )

            # The process exited after hard-link publication and before
            # removing the temporary name. Both names refer to the same inode.
            temporary_files = list(root.glob(f".{journal_path.name}.*.tmp"))
            self.assertEqual(len(temporary_files), 1)
            self.assertEqual(
                temporary_files[0].stat().st_ino, journal_path.stat().st_ino
            )

            calls = []
            result = recover_transaction(
                journal_path,
                rollback_dependencies=lambda: calls.append("dependencies"),
                rollback_source=lambda: calls.append("source"),
            )

            # A prepared journal is recoverable without running either rollback
            # callback; the orphaned temporary name does not block recovery.
            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, [])
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"], "rolled_back"
            )
            self.assertTrue(temporary_files[0].exists())

    def test_recovers_when_directory_fsync_fails_after_initial_journal_link(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"

            # The initial hard link is already published and the temporary
            # name removed before the parent-directory fsync is attempted.
            with patch(
                "scripts.update_transaction._fsync_parent_directory",
                side_effect=OSError("simulated initial directory fsync failure"),
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated initial directory fsync failure"
                ):
                    write_transaction_journal(path, make_plan())

            self.assertTrue(path.exists())
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(
                list(path.parent.glob(f".{path.name}.*.tmp")), []
            )

            calls = []
            result = recover_transaction(
                path,
                rollback_dependencies=lambda: calls.append("dependencies"),
                rollback_source=lambda: calls.append("source"),
            )

            # The visible initial record is complete and recoverable even
            # though the directory durability operation reported an error.
            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, [])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_initial_journal_link_race_does_not_overwrite_competing_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "transaction.json"
            competing_path = root / "competing.json"
            write_transaction_journal(
                competing_path,
                make_plan(),
                metadata={"writer": "competing-process"},
            )
            competing_bytes = competing_path.read_bytes()
            competing_path.unlink()
            original_link = os.link

            def publish_competing_record_then_link(source, destination):
                # Simulate another process winning the create-only race after
                # this writer has staged its candidate but before publication.
                competing_temporary = root / "competing-record.tmp"
                competing_temporary.write_bytes(competing_bytes)
                original_link(competing_temporary, destination)
                try:
                    # Let FileExistsError propagate through the patched
                    # os.link() call into write_transaction_journal().
                    original_link(source, destination)
                finally:
                    competing_temporary.unlink()

            with patch(
                "scripts.update_transaction.os.link",
                side_effect=publish_competing_record_then_link,
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "Transaction journal already exists"
                ):
                    write_transaction_journal(path, make_plan())

            # The winning writer's complete journal must remain byte-for-byte
            # intact; the losing writer must remove its staged candidate.
            self.assertEqual(path.read_bytes(), competing_bytes)
            self.assertEqual(
                load_transaction_journal(path)["metadata"]["writer"],
                "competing-process",
            )
            self.assertEqual(
                list(root.glob(f".{path.name}.*.tmp")), []
            )

    def test_initial_journal_temporary_unlink_failure_keeps_published_journal_recoverable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            original_unlink = Path.unlink
            failed = False

            def fail_first_temporary_unlink(candidate, *args, **kwargs):
                nonlocal failed
                if (
                    candidate.name.startswith(f".{path.name}.")
                    and candidate.name.endswith(".tmp")
                    and not failed
                ):
                    failed = True
                    raise OSError("simulated initial temporary unlink failure")
                return original_unlink(candidate, *args, **kwargs)

            with patch(
                "scripts.update_transaction.Path.unlink",
                new=fail_first_temporary_unlink,
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated initial temporary unlink failure"
                ):
                    write_transaction_journal(path, make_plan())

            # The hard link was already published. The finally cleanup retries
            # the temporary unlink, so the complete journal survives alone.
            self.assertTrue(failed)
            self.assertTrue(path.exists())
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(list(path.parent.glob(f".{path.name}.*.tmp")), [])

            calls = []
            result = recover_transaction(
                path,
                rollback_dependencies=lambda: calls.append("dependencies"),
                rollback_source=lambda: calls.append("source"),
            )
            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, [])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_recovers_when_initial_journal_temporary_cleanup_keeps_failing(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            original_unlink = Path.unlink
            unlink_attempts = []
            temporary_paths = []

            def fail_temporary_unlink(candidate, *args, **kwargs):
                if (
                    candidate.name.startswith(f".{path.name}.")
                    and candidate.name.endswith(".tmp")
                ):
                    unlink_attempts.append(candidate)
                    temporary_paths.append(candidate)
                    raise OSError("simulated persistent temporary unlink failure")
                return original_unlink(candidate, *args, **kwargs)

            with patch(
                "scripts.update_transaction.Path.unlink",
                new=fail_temporary_unlink,
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated persistent temporary unlink failure"
                ):
                    write_transaction_journal(path, make_plan())

            # Publication succeeded before both cleanup attempts failed. The
            # journal and its temporary hard link therefore both remain.
            self.assertEqual(len(unlink_attempts), 2)
            self.assertTrue(path.exists())
            temporary_path = temporary_paths[0]
            self.assertTrue(temporary_path.exists())
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")
            self.assertEqual(
                load_transaction_journal(temporary_path)["phase"],
                "prepared",
            )

            calls = []
            result = recover_transaction(
                path,
                rollback_dependencies=lambda: calls.append("dependencies"),
                rollback_source=lambda: calls.append("source"),
            )
            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, [])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

            # Recovery must not mistake the stale staging hard link for the
            # authoritative journal or require it to be removed.
            self.assertTrue(temporary_path.exists())
            self.assertEqual(
                load_transaction_journal(temporary_path)["phase"],
                "prepared",
            )

    def test_initial_journal_link_failure_does_not_publish_partial_record(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"

            with patch(
                "scripts.update_transaction.os.link",
                side_effect=OSError("simulated initial journal link failure"),
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated initial journal link failure"
                ):
                    write_transaction_journal(path, make_plan())

            # Initial publication failed: no transaction journal may appear.
            self.assertFalse(path.exists())

            # The staged candidate must be removed even when hard-link
            # publication fails.
            self.assertEqual(
                list(path.parent.glob(f".{path.name}.*.tmp")), []
            )

    def test_journal_file_fsync_failure_preserves_previous_record(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            original_bytes = path.read_bytes()
            original_fsync = os.fsync

            def fail_regular_file_fsync(descriptor):
                # Fail only the staged journal file; do not interfere with a
                # possible directory fsync on platforms that support it.
                if stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise OSError("simulated journal file fsync failure")
                return original_fsync(descriptor)

            with patch(
                "scripts.update_transaction.os.fsync",
                side_effect=fail_regular_file_fsync,
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated journal file fsync failure"
                ):
                    transition_transaction_journal(path, "source_updating")

            # The candidate was never published: the previous durable record
            # must remain byte-for-byte intact.
            self.assertEqual(path.read_bytes(), original_bytes)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")

            # The failed staging attempt must not leave a temporary file.
            self.assertEqual(
                list(path.parent.glob(f".{path.name}.*.tmp")), []
            )

    def test_journal_replace_failure_preserves_previous_record_and_cleans_temporary_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            original_bytes = path.read_bytes()

            def fail_replace(source, destination):
                raise OSError("simulated atomic replace failure")

            with patch("scripts.update_transaction.os.replace", side_effect=fail_replace):
                with self.assertRaisesRegex(OSError, "simulated atomic replace failure"):
                    transition_transaction_journal(path, "source_updating")

            # A failed publication must leave the last durable journal intact.
            self.assertEqual(path.read_bytes(), original_bytes)
            self.assertEqual(load_transaction_journal(path)["phase"], "prepared")

            # The staged candidate must not accumulate after a failed replace.
            temporary_files = list(path.parent.glob(f".{path.name}.*.tmp"))
            self.assertEqual(temporary_files, [])

    def test_recovers_when_directory_fsync_fails_after_journal_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")

            # Simulate a directory-fsync error after os.replace has published
            # the new journal entry. The caller sees an exception, but the new
            # complete journal is already visible and must guide recovery.
            with patch(
                "scripts.update_transaction._fsync_parent_directory",
                side_effect=OSError("simulated directory fsync failure"),
            ):
                with self.assertRaisesRegex(
                    OSError, "simulated directory fsync failure"
                ):
                    transition_transaction_journal(path, "source_updated")

            self.assertEqual(
                load_transaction_journal(path)["phase"], "source_updated"
            )
            self.assertEqual(
                list(path.parent.glob(f".{path.name}.*.tmp")), []
            )

            calls = []
            result = recover_transaction(
                path,
                rollback_dependencies=lambda: self.fail(
                    "dependencies were not touched"
                ),
                rollback_source=lambda: calls.append("rollback-source"),
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, ["rollback-source"])
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_recovery_preserves_rollback_error_if_journal_recording_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")

            def fail_source_rollback():
                raise RuntimeError("original source rollback failure")

            with patch(
                "scripts.transaction_coordinator._record_failure",
                side_effect=OSError("journal disk full"),
            ):
                with self.assertRaises(RuntimeError) as caught:
                    recover_transaction(
                        path,
                        lambda: None,
                        fail_source_rollback,
                    )

            message = str(caught.exception)
            self.assertIn("original source rollback failure", message)
            self.assertIn("journal disk full", message)
            self.assertIn("Do not retry automatically", message)
            self.assertIsInstance(caught.exception.__cause__, RuntimeError)
            self.assertIn(
                "original source rollback failure",
                str(caught.exception.__cause__),
            )
            # The journal was not successfully updated; do not claim rollback_failed.
            self.assertEqual(load_transaction_journal(path)["phase"], "rolling_back_source")

    def test_rollback_failure_remains_recoverable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            transition_transaction_journal(path, "source_updated")
            transition_transaction_journal(path, "dependencies_installing")

            def fail_rollback():
                raise RuntimeError("temporary rollback outage")

            with self.assertRaisesRegex(RuntimeError, "temporary rollback outage"):
                recover_transaction(
                    path, fail_rollback, lambda: self.fail("source rollback must wait")
                )
            self.assertEqual(load_transaction_journal(path)["phase"], "rollback_failed")
            calls = []
            result = recover_transaction(
                path,
                lambda: calls.append("dependencies"),
                lambda: calls.append("source"),
            )
            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, ["dependencies", "source"])

    def test_source_rollback_failure_does_not_repeat_completed_dependency_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            transition_transaction_journal(path, "source_updated")
            transition_transaction_journal(path, "dependencies_installing")
            calls = []

            def fail_source_rollback():
                calls.append("source")
                raise RuntimeError("temporary source rollback outage")

            with self.assertRaisesRegex(RuntimeError, "temporary source rollback outage"):
                recover_transaction(
                    path,
                    lambda: calls.append("dependencies"),
                    fail_source_rollback,
                )

            failed = load_transaction_journal(path)
            self.assertEqual(failed["phase"], "rollback_failed")
            self.assertEqual(failed["failed_phase"], "dependencies_installing")
            self.assertEqual(failed["rollback_failed_phase"], "rolling_back_source")

            retry_calls = []
            self.assertEqual(
                recover_transaction(
                    path,
                    lambda: retry_calls.append("dependencies"),
                    lambda: retry_calls.append("source"),
                ),
                "rolled_back",
            )
            self.assertEqual(calls, ["dependencies", "source"])
            self.assertEqual(retry_calls, ["source"])

    def test_recovery_from_durable_dependencies_rolled_back_phase_skips_dependencies(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            transition_transaction_journal(path, "source_updated")
            transition_transaction_journal(path, "dependencies_installing")
            transition_transaction_journal(path, "rollback_failed", {
                "failed_phase": "dependencies_installing",
                "rollback_failed_phase": "dependencies_rolled_back",
            })
            calls = []
            self.assertEqual(
                recover_transaction(
                    path,
                    lambda: calls.append("dependencies"),
                    lambda: calls.append("source"),
                ),
                "rolled_back",
            )
            self.assertEqual(calls, ["source"])

    def test_rollback_failure_metadata_is_validated(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            original = path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "rollback_failed_phase"):
                transition_transaction_journal(path, "rollback_failed", {
                    "failed_phase": "source_updating",
                    "rollback_failed_phase": "not-a-rollback-phase",
                })
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(load_transaction_journal(path)["phase"], "source_updating")

    def test_rejects_invalid_phase_transition(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            with self.assertRaisesRegex(RuntimeError, "Invalid transaction phase transition"):
                transition_transaction_journal(path, "dependencies_installed")

    def test_verifying_cannot_skip_baseline_commit_when_candidate_exists(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying",
            ):
                transition_transaction_journal(journal_path, phase)
            with self.assertRaisesRegex(RuntimeError, "must pass through committing_baseline"):
                transition_transaction_journal(journal_path, "verified")
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "verifying")

    def test_dependency_rollback_is_idempotent_if_process_stops_before_phase_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
            ):
                transition_transaction_journal(path, phase)

            original_transition = transition_transaction_journal
            interrupt_once = True

            def interrupt_before_dependencies_phase(journal_path, phase, updates=None):
                nonlocal interrupt_once
                if phase == "dependencies_rolled_back" and interrupt_once:
                    interrupt_once = False
                    raise RuntimeError("simulated process interruption")
                return original_transition(journal_path, phase, updates)

            state = {"restored": False, "restore_effects": 0}
            callback_calls = []

            def rollback_dependencies():
                callback_calls.append("dependencies")
                if not state["restored"]:
                    state["restored"] = True
                    state["restore_effects"] += 1

            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=interrupt_before_dependencies_phase,
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
                    recover_transaction(path, rollback_dependencies, lambda: None)

            interrupted = load_transaction_journal(path)
            self.assertEqual(interrupted["phase"], "rollback_failed")
            self.assertEqual(
                interrupted["rollback_failed_phase"], "rolling_back_dependencies"
            )
            self.assertTrue(state["restored"])

            self.assertEqual(
                recover_transaction(path, rollback_dependencies, lambda: None),
                "rolled_back",
            )
            self.assertEqual(callback_calls, ["dependencies", "dependencies"])
            self.assertEqual(state["restore_effects"], 1)
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_source_rollback_is_idempotent_if_process_stops_before_terminal_phase_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")

            original_transition = transition_transaction_journal
            interrupt_once = True

            def interrupt_before_terminal_phase(journal_path, phase, updates=None):
                nonlocal interrupt_once
                if phase == "rolled_back" and interrupt_once:
                    interrupt_once = False
                    raise RuntimeError("simulated process interruption")
                return original_transition(journal_path, phase, updates)

            state = {"restored": False, "restore_effects": 0}
            callback_calls = []

            def rollback_source():
                callback_calls.append("source")
                if not state["restored"]:
                    state["restored"] = True
                    state["restore_effects"] += 1

            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=interrupt_before_terminal_phase,
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
                    recover_transaction(path, lambda: None, rollback_source)

            interrupted = load_transaction_journal(path)
            self.assertEqual(interrupted["phase"], "rollback_failed")
            self.assertEqual(interrupted["rollback_failed_phase"], "rolling_back_source")
            self.assertTrue(state["restored"])

            self.assertEqual(
                recover_transaction(path, lambda: None, rollback_source),
                "rolled_back",
            )
            self.assertEqual(callback_calls, ["source", "source"])
            self.assertEqual(state["restore_effects"], 1)
            self.assertEqual(load_transaction_journal(path)["phase"], "rolled_back")

    def test_terminal_transaction_is_not_rolled_back_again(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "rolled_back")
            calls = []
            self.assertEqual(
                recover_transaction(
                    path,
                    lambda: calls.append("dependencies"),
                    lambda: calls.append("source"),
                ),
                "rolled_back",
            )
            self.assertEqual(calls, [])


    def test_recovers_after_child_process_exits_while_holding_transaction_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            journal_path = Path(temp) / "transaction.json"
            child_code = """
import os
import sys
from pathlib import Path
from scripts.transaction_coordinator import _transaction_lock
from scripts.update_transaction import write_transaction_journal, transition_transaction_journal

journal_path = Path(sys.argv[1])
with _transaction_lock(journal_path):
    write_transaction_journal(
        journal_path,
        {
            "install": [],
            "rollback_requirements": [],
            "rollback_blockers": [],
            "newly_introduced": [],
        },
    )
    for phase in (
        "source_updating",
        "source_updated",
        "dependencies_installing",
    ):
        transition_transaction_journal(journal_path, phase)
    # Simulate abrupt process termination without running lock cleanup.
    os._exit(73)
"""
            child = subprocess.run(
                [sys.executable, "-c", _project_child_code(child_code), str(journal_path)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                timeout=15,
            )

            self.assertEqual(
                child.returncode,
                73,
                msg=f"child stdout: {child.stdout}\\nchild stderr: {child.stderr}",
            )
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"],
                "dependencies_installing",
            )

            calls = []
            result = recover_transaction(
                journal_path,
                rollback_dependencies=lambda: calls.append("dependencies"),
                rollback_source=lambda: calls.append("source"),
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(calls, ["dependencies", "source"])
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "rolled_back")


    def test_recovers_idempotently_after_process_exits_during_dependency_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            effect_marker = root / "dependency-rollback-applied"
            effect_count = root / "dependency-rollback-effect-count"
            child_code = """
import os
import sys
from pathlib import Path
import scripts.transaction_coordinator as coordinator
from scripts.update_transaction import write_transaction_journal, transition_transaction_journal

root = Path(sys.argv[1])
journal_path = root / "transaction.json"
effect_marker = root / "dependency-rollback-applied"
effect_count = root / "dependency-rollback-effect-count"
write_transaction_journal(
    journal_path,
    {
        "install": [],
        "rollback_requirements": [],
        "rollback_blockers": [],
        "newly_introduced": [],
    },
)
for phase in (
    "source_updating",
    "source_updated",
    "dependencies_installing",
):
    transition_transaction_journal(journal_path, phase)

def rollback_dependencies():
    if not effect_marker.exists():
        effect_marker.write_text("restored", encoding="utf-8")
        effect_count.write_text("1", encoding="ascii")

original_transition = coordinator.transition_transaction_journal
def exit_before_durable_rollback_phase(path, phase, updates=None):
    if phase == "dependencies_rolled_back":
        # The external rollback effect has happened, but its journal phase
        # has not been durably recorded yet.
        os._exit(74)
    return original_transition(path, phase, updates)

coordinator.transition_transaction_journal = exit_before_durable_rollback_phase
coordinator.recover_transaction(
    journal_path,
    rollback_dependencies,
    lambda: None,
)
raise AssertionError("expected abrupt process exit")
"""
            child = subprocess.run(
                [sys.executable, "-c", _project_child_code(child_code), str(root)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                timeout=15,
            )

            self.assertEqual(
                child.returncode,
                74,
                msg=f"child stdout: {child.stdout}\\nchild stderr: {child.stderr}",
            )
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"],
                "rolling_back_dependencies",
            )
            self.assertTrue(effect_marker.exists())
            self.assertEqual(effect_count.read_text(encoding="ascii"), "1")

            source_calls = []

            def rollback_dependencies_idempotently():
                if not effect_marker.exists():
                    effect_marker.write_text("restored", encoding="utf-8")
                    effect_count.write_text("2", encoding="ascii")

            result = recover_transaction(
                journal_path,
                rollback_dependencies_idempotently,
                lambda: source_calls.append("source"),
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(source_calls, ["source"])
            self.assertEqual(effect_count.read_text(encoding="ascii"), "1")
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "rolled_back")


    def test_recovers_idempotently_after_process_exits_during_source_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            effect_marker = root / "source-rollback-applied"
            effect_count = root / "source-rollback-effect-count"
            child_code = """
import os
import sys
from pathlib import Path
import scripts.transaction_coordinator as coordinator
from scripts.update_transaction import write_transaction_journal, transition_transaction_journal

root = Path(sys.argv[1])
journal_path = root / "transaction.json"
effect_marker = root / "source-rollback-applied"
effect_count = root / "source-rollback-effect-count"

write_transaction_journal(
    journal_path,
    {
        "install": [],
        "rollback_requirements": [],
        "rollback_blockers": [],
        "newly_introduced": [],
    },
)
for phase in (
    "source_updating",
    "source_updated",
    "dependencies_installing",
):
    transition_transaction_journal(journal_path, phase)
transition_transaction_journal(
    journal_path,
    "rollback_failed",
    {
        "failed_phase": "dependencies_installing",
        "rollback_failed_phase": "dependencies_rolled_back",
    },
)

def rollback_source():
    if not effect_marker.exists():
        effect_marker.write_text("restored", encoding="utf-8")
        effect_count.write_text("1", encoding="ascii")

original_transition = coordinator.transition_transaction_journal
def exit_before_terminal_phase(path, phase, updates=None):
    if phase == "rolled_back":
        # Source restoration has happened, but the terminal journal phase
        # has not been durably recorded yet.
        os._exit(75)
    return original_transition(path, phase, updates)

coordinator.transition_transaction_journal = exit_before_terminal_phase
coordinator.recover_transaction(
    journal_path,
    lambda: (_ for _ in ()).throw(AssertionError("dependencies already rolled back")),
    rollback_source,
)
raise AssertionError("expected abrupt process exit")
"""
            child = subprocess.run(
                [sys.executable, "-c", _project_child_code(child_code), str(root)],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                timeout=15,
            )

            self.assertEqual(
                child.returncode,
                75,
                msg=f"child stdout: {child.stdout}\\nchild stderr: {child.stderr}",
            )
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"],
                "rolling_back_source",
            )
            self.assertTrue(effect_marker.exists())
            self.assertEqual(effect_count.read_text(encoding="ascii"), "1")

            dependency_calls = []
            source_calls = []

            def rollback_source_idempotently():
                source_calls.append("source")
                if not effect_marker.exists():
                    effect_marker.write_text("restored", encoding="utf-8")
                    effect_count.write_text("2", encoding="ascii")

            result = recover_transaction(
                journal_path,
                lambda: dependency_calls.append("dependencies"),
                rollback_source_idempotently,
            )

            self.assertEqual(result, "rolled_back")
            self.assertEqual(dependency_calls, [])
            self.assertEqual(source_calls, ["source"])
            self.assertEqual(effect_count.read_text(encoding="ascii"), "1")
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "rolled_back")


    def test_updater_lock_rejects_a_second_process_for_same_portable_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Portable"
            root.mkdir()
            code = (
                "import sys; from pathlib import Path; "
                "from scripts.transaction_coordinator import updater_lock; "
                "lock = updater_lock(Path(sys.argv[1])); "
                "lock.__enter__(); print('LOCKED', flush=True); "
                "sys.stdin.readline(); lock.__exit__(None, None, None)"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", _project_child_code(code), str(root)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(child.stdout.readline().strip(), "LOCKED")
                with self.assertRaises(TransactionLockError):
                    with updater_lock(root):
                        self.fail("a second updater for the same Portable root must be rejected")
            finally:
                if child.poll() is None:
                    child.stdin.write("\n")
                    child.stdin.flush()
                    child.wait(timeout=10)
                child.stdin.close()
                child.stdout.close()
                child.stderr.close()

    def test_updater_lock_is_scoped_to_portable_root(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / "Portable"
            second = Path(temp) / "OtherPortable"
            first.mkdir()
            second.mkdir()
            with updater_lock(first):
                with updater_lock(second):
                    pass

    def test_updater_lock_is_released_after_exception(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Portable"
            root.mkdir()
            with self.assertRaisesRegex(RuntimeError, "simulated failure"):
                with updater_lock(root):
                    raise RuntimeError("simulated failure")
            with updater_lock(root):
                pass

    def test_transaction_lock_rejects_a_second_process(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            code = (
                "import sys; from pathlib import Path; "
                "from scripts.transaction_coordinator import _transaction_lock; "
                "lock = _transaction_lock(Path(sys.argv[1])); "
                "lock.__enter__(); print('LOCKED', flush=True); "
                "sys.stdin.readline(); lock.__exit__(None, None, None)"
            )
            child = subprocess.Popen(
                [sys.executable, "-c", _project_child_code(code), str(path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(child.stdout.readline().strip(), "LOCKED")
                with self.assertRaises(TransactionLockError):
                    with _transaction_lock(path.with_name("another-transaction.json")):
                        self.fail("another journal in the same directory must not acquire the lock")
            finally:
                if child.poll() is None:
                    child.stdin.write("\n")
                    child.stdin.flush()
                    child.wait(timeout=10)
                child.stdin.close()
                child.stdout.close()
                child.stderr.close()

    def test_transaction_lock_is_released_after_exception(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            with self.assertRaisesRegex(RuntimeError, "simulated failure"):
                with _transaction_lock(path):
                    raise RuntimeError("simulated failure")
            with _transaction_lock(path):
                pass

    def test_run_transaction_refuses_to_overwrite_existing_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            original = path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                run_transaction(
                    path,
                    make_plan(),
                    source_update=lambda: self.fail("source update must not run"),
                    dependency_install=lambda: None,
                    verify=lambda: None,
                    rollback_dependencies=lambda: None,
                    rollback_source=lambda: None,
                )
            self.assertEqual(path.read_bytes(), original)


    def _baseline_commit(self, path, baseline_path):
        candidate = build_managed_artifact_baseline(
            [{
                "name": "demo",
                "version": "1.0",
                "filename": "demo-1.0.whl",
                "url": "https://example.invalid/demo-1.0.whl",
                "sha256": "a" * 64,
            }],
            bundle_version="0.1.0",
        )
        return {
            "path": str(baseline_path),
            "old_payload": None,
            "old_sha256": None,
            "new_payload": candidate,
            "new_sha256": managed_baseline_digest(candidate),
        }

    def test_recovery_requires_expected_baseline_path_before_any_action(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)

            original_journal = journal_path.read_bytes()
            calls = []

            with self.assertRaisesRegex(RuntimeError, "expected_baseline_path is required"):
                recover_transaction(
                    journal_path,
                    lambda: calls.append("rollback-dependencies"),
                    lambda: calls.append("rollback-source"),
                )

            self.assertEqual(calls, [])
            self.assertEqual(journal_path.read_bytes(), original_journal)
            self.assertFalse(baseline_path.exists())

    def test_successful_transaction_commits_managed_baseline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            result = run_transaction(
                journal_path,
                make_plan(),
                source_update=lambda: None,
                dependency_install=lambda: None,
                verify=lambda: None,
                rollback_dependencies=lambda: None,
                rollback_source=lambda: None,
                baseline_commit=commit,
                expected_baseline_path=baseline_path,
            )
            self.assertEqual(result, "verified")
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "verified")
            self.assertEqual(
                read_managed_artifact_baseline_payload(baseline_path),
                commit["new_payload"],
            )

    def test_transaction_reports_success_if_baseline_commit_recovers_after_journal_write_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)

            original_transition = transition_transaction_journal
            fail_verified_once = True

            def fail_first_verified_write(path, phase, updates=None):
                nonlocal fail_verified_once
                if phase == "verified" and fail_verified_once:
                    fail_verified_once = False
                    raise OSError("simulated final journal write failure")
                return original_transition(path, phase, updates)

            rollback_calls = []
            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=fail_first_verified_write,
            ):
                result = run_transaction(
                    journal_path,
                    make_plan(),
                    source_update=lambda: None,
                    dependency_install=lambda: None,
                    verify=lambda: None,
                    rollback_dependencies=lambda: rollback_calls.append("dependencies"),
                    rollback_source=lambda: rollback_calls.append("source"),
                    baseline_commit=commit,
                expected_baseline_path=baseline_path,
                )

            self.assertEqual(result, "verified")
            self.assertEqual(rollback_calls, [])
            journal = load_transaction_journal(journal_path)
            self.assertEqual(journal["phase"], "verified")
            self.assertEqual(journal["failed_phase"], "committing_baseline")
            self.assertIn("simulated final journal write failure", journal["last_error"])
            self.assertEqual(
                read_managed_artifact_baseline_payload(baseline_path),
                commit["new_payload"],
            )

    def test_recovery_retries_verified_journal_write_when_candidate_baseline_exists(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)
            write_managed_artifact_baseline(baseline_path, commit["new_payload"])

            original_transition = transition_transaction_journal
            fail_verified_once = True

            def fail_first_verified_write(path, phase, updates=None):
                nonlocal fail_verified_once
                if phase == "verified" and fail_verified_once:
                    fail_verified_once = False
                    raise OSError("simulated final journal write failure")
                return original_transition(path, phase, updates)

            with patch(
                "scripts.transaction_coordinator.transition_transaction_journal",
                side_effect=fail_first_verified_write,
            ):
                with self.assertRaisesRegex(OSError, "simulated final journal write failure"):
                    recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path)

            self.assertEqual(load_transaction_journal(journal_path)["phase"], "committing_baseline")
            self.assertEqual(
                recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path),
                "verified",
            )
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "verified")
            self.assertEqual(
                read_managed_artifact_baseline_payload(baseline_path),
                commit["new_payload"],
            )

    def test_recovery_replays_baseline_replace_after_commit_intent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)
            self.assertEqual(
                recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path),
                "verified",
            )
            self.assertEqual(
                read_managed_artifact_baseline_payload(baseline_path),
                commit["new_payload"],
            )

    def test_recovery_accepts_baseline_already_replaced_before_crash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)
            write_managed_artifact_baseline(baseline_path, commit["new_payload"])
            self.assertEqual(
                recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path),
                "verified",
            )

    def test_recovery_refuses_unrecognized_baseline_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)
            conflicting = build_managed_artifact_baseline(
                [{
                    "name": "other",
                    "version": "1.0",
                    "filename": "other-1.0.whl",
                    "url": "https://example.invalid/other-1.0.whl",
                    "sha256": "b" * 64,
                }],
                bundle_version="0.1.0",
            )
            write_managed_artifact_baseline(baseline_path, conflicting)
            with self.assertRaisesRegex(RuntimeError, "conflicts with both"):
                recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path)
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "committing_baseline")



    def test_recovery_refuses_to_replace_baseline_missing_since_commit_was_prepared(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            old_payload = build_managed_artifact_baseline(
                [{
                    "name": "demo",
                    "version": "0.9",
                    "filename": "demo-0.9.whl",
                    "url": "https://example.invalid/demo-0.9.whl",
                    "sha256": "c" * 64,
                }],
                bundle_version="0.0.9",
            )
            commit["old_payload"] = old_payload
            commit["old_sha256"] = managed_baseline_digest(old_payload)
            write_managed_artifact_baseline(baseline_path, old_payload)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)

            baseline_path.unlink()
            with self.assertRaisesRegex(RuntimeError, "conflicts with both"):
                recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path)

            self.assertFalse(baseline_path.exists())
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"],
                "committing_baseline",
            )

    def test_recovery_refuses_to_overwrite_corrupted_baseline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            old_payload = build_managed_artifact_baseline(
                [{
                    "name": "demo",
                    "version": "0.9",
                    "filename": "demo-0.9.whl",
                    "url": "https://example.invalid/demo-0.9.whl",
                    "sha256": "c" * 64,
                }],
                bundle_version="0.0.9",
            )
            commit["old_payload"] = old_payload
            commit["old_sha256"] = managed_baseline_digest(old_payload)
            write_managed_artifact_baseline(baseline_path, old_payload)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)

            corrupted_bytes = b'{"schema_version": 1, invalid json'
            baseline_path.write_bytes(corrupted_bytes)
            with self.assertRaisesRegex(RuntimeError, "Cannot read managed artifact baseline"):
                recover_transaction(journal_path, lambda: None, lambda: None, expected_baseline_path=baseline_path)

            self.assertEqual(baseline_path.read_bytes(), corrupted_bytes)
            self.assertEqual(
                load_transaction_journal(journal_path)["phase"],
                "committing_baseline",
            )


    def test_run_requires_expected_baseline_path_before_starting_update(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            baseline_path = root / "managed-artifacts.json"
            commit = self._baseline_commit(journal_path, baseline_path)
            with self.assertRaisesRegex(RuntimeError, "expected_baseline_path is required"):
                run_transaction(
                    journal_path,
                    make_plan(),
                    source_update=lambda: self.fail("source update must not run"),
                    dependency_install=lambda: None,
                    verify=lambda: None,
                    rollback_dependencies=lambda: None,
                    rollback_source=lambda: None,
                    baseline_commit=commit,
                )
            self.assertFalse(journal_path.exists())
            self.assertFalse(baseline_path.exists())

    def test_recovery_rejects_journal_path_mismatch_without_touching_either_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            expected_path = root / "managed-artifacts.json"
            unexpected_path = root / "other-baseline.json"
            commit = self._baseline_commit(journal_path, unexpected_path)
            original = build_managed_artifact_baseline(
                [{
                    "name": "old-demo",
                    "version": "0.9",
                    "filename": "old-demo-0.9.whl",
                    "url": "https://example.invalid/old-demo-0.9.whl",
                    "sha256": "c" * 64,
                }],
                bundle_version="0.0.9",
            )
            write_managed_artifact_baseline(expected_path, original)
            expected_bytes = expected_path.read_bytes()
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)

            with self.assertRaisesRegex(RuntimeError, "does not match the expected baseline path"):
                recover_transaction(
                    journal_path, lambda: None, lambda: None,
                    expected_baseline_path=expected_path,
                )

            self.assertEqual(expected_path.read_bytes(), expected_bytes)
            self.assertFalse(unexpected_path.exists())
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "committing_baseline")

    def test_recovery_rejects_symlink_resolving_outside_expected_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            expected_path = root / "managed-artifacts.json"
            external_target = root / "external.json"
            symlink_path = root / "baseline-link.json"
            external_target.write_text("do not modify", encoding="utf-8")
            try:
                symlink_path.symlink_to(external_target)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks are unavailable in this test environment")
            commit = self._baseline_commit(journal_path, symlink_path)
            write_transaction_journal(journal_path, make_plan(), baseline_commit=commit)
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
                "dependencies_installed", "verifying", "committing_baseline",
            ):
                transition_transaction_journal(journal_path, phase)

            with self.assertRaisesRegex(RuntimeError, "does not match the expected baseline path"):
                recover_transaction(
                    journal_path, lambda: None, lambda: None,
                    expected_baseline_path=expected_path,
                )

            self.assertEqual(external_target.read_text(encoding="utf-8"), "do not modify")
            self.assertEqual(load_transaction_journal(journal_path)["phase"], "committing_baseline")

    def test_journal_rejects_relative_and_traversing_baseline_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            journal_path = root / "transaction.json"
            candidate_path = root / "managed-artifacts.json"
            for index, unsafe_path in enumerate(
                ("relative/baseline.json", str(root / ".." / "escape.json"))
            ):
                commit = self._baseline_commit(journal_path, candidate_path)
                commit["path"] = unsafe_path
                with self.subTest(path=unsafe_path):
                    with self.assertRaisesRegex(RuntimeError, "baseline path must be absolute"):
                        write_transaction_journal(
                            root / f"journal-{index}.json",
                            make_plan(),
                            baseline_commit=commit,
                        )


    def test_dependency_rollback_error_is_preserved_if_journal_recording_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            for phase in (
                "source_updating", "source_updated", "dependencies_installing",
            ):
                transition_transaction_journal(path, phase)

            def fail_dependency_rollback():
                raise RuntimeError("original dependency rollback failure")

            with patch(
                "scripts.transaction_coordinator._record_failure",
                side_effect=OSError("journal write failed"),
            ):
                with self.assertRaises(RuntimeError) as caught:
                    recover_transaction(
                        path,
                        fail_dependency_rollback,
                        lambda: self.fail("source rollback must not run"),
                    )

            message = str(caught.exception)
            self.assertIn("original dependency rollback failure", message)
            self.assertIn("journal write failed", message)
            self.assertIn("Do not retry automatically", message)
            self.assertIsInstance(caught.exception.__cause__, RuntimeError)
            self.assertEqual(
                load_transaction_journal(path)["phase"],
                "rolling_back_dependencies",
            )

    def test_recovery_failure_during_retry_keeps_rollback_phase_recoverable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            write_transaction_journal(path, make_plan())
            transition_transaction_journal(path, "source_updating")
            transition_transaction_journal(path, "source_updated")
            transition_transaction_journal(path, "dependencies_installing")

            with self.assertRaisesRegex(RuntimeError, "first source rollback failure"):
                recover_transaction(
                    path,
                    lambda: None,
                    lambda: (_ for _ in ()).throw(
                        RuntimeError("first source rollback failure")
                    ),
                )

            first_failure = load_transaction_journal(path)
            self.assertEqual(first_failure["phase"], "rollback_failed")
            self.assertEqual(
                first_failure["rollback_failed_phase"],
                "rolling_back_source",
            )

            with self.assertRaisesRegex(RuntimeError, "second source rollback failure"):
                recover_transaction(
                    path,
                    lambda: self.fail("completed dependency rollback must not repeat"),
                    lambda: (_ for _ in ()).throw(
                        RuntimeError("second source rollback failure")
                    ),
                )

            second_failure = load_transaction_journal(path)
            self.assertEqual(second_failure["phase"], "rollback_failed")
            self.assertEqual(
                second_failure["rollback_failed_phase"],
                "rolling_back_source",
            )
            self.assertEqual(
                second_failure["failed_phase"],
                "dependencies_installing",
            )

            calls = []
            self.assertEqual(
                recover_transaction(
                    path,
                    lambda: self.fail("completed dependency rollback must not repeat"),
                    lambda: calls.append("source"),
                ),
                "rolled_back",
            )
            self.assertEqual(calls, ["source"])


if __name__ == "__main__":
    unittest.main()

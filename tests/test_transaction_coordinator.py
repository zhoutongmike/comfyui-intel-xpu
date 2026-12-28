from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from scripts.transaction_coordinator import (
    TransactionLockError,
    _transaction_lock,
    recover_transaction,
    run_transaction,
)
from scripts.update_transaction import (
    load_transaction_journal,
    transition_transaction_journal,
    write_transaction_journal,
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
                [sys.executable, "-c", code, str(path)],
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



if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pygit2

from scripts.transaction_coordinator import recover_transaction, run_transaction
from scripts.update_transaction import load_transaction_journal

from scripts.source_update_adapter import (
    SOURCE_METADATA_SCHEMA_VERSION,
    build_source_update_operations,
    prepare_source_update_read_only,
)


OFFICIAL_ORIGIN = "https://github.com/Comfy-Org/ComfyUI.git"


class SourceUpdateAdapterIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.comfyui_dir = self.root / "ComfyUI"
        self.comfyui_dir.mkdir()
        self.repo = pygit2.init_repository(str(self.comfyui_dir), bare=False)
        self.repo.remotes.create("origin", OFFICIAL_ORIGIN)
        self.signature = pygit2.Signature("Integration Test", "integration@example.invalid")

        (self.comfyui_dir / ".gitignore").write_text(
            "/user_data/\n", encoding="utf-8"
        )
        (self.comfyui_dir / "comfyui_version.py").write_text(
            '__version__ = "0.49.0"\n', encoding="utf-8"
        )
        (self.comfyui_dir / "tracked.txt").write_text(
            "old source\n", encoding="utf-8"
        )
        (self.comfyui_dir / "requirements.txt").write_text(
            "requests==2.31.0\n", encoding="utf-8"
        )
        user_data = self.comfyui_dir / "user_data"
        user_data.mkdir()
        (user_data / "config.json").write_text(
            '{"source": "old"}\n', encoding="utf-8"
        )

        self.repo.index.add_all()
        # Explicitly force-track a placeholder beneath an ignored directory.
        # This models the real ComfyUI tree and lets rollback detect a newly
        # created ignored file that would overlap the old revision.
        self.repo.index.add("user_data/config.json")
        self.repo.index.write()
        old_tree = self.repo.index.write_tree()
        self.old = self.repo.create_commit(
            "refs/heads/main",
            self.signature,
            self.signature,
            "old release",
            old_tree,
            [],
        )

        (self.comfyui_dir / "comfyui_version.py").write_text(
            '__version__ = "0.50.0"\n', encoding="utf-8"
        )
        (self.comfyui_dir / "tracked.txt").write_text(
            "target source\n", encoding="utf-8"
        )
        (self.comfyui_dir / "requirements.txt").write_text(
            "requests==2.32.0\n", encoding="utf-8"
        )
        (user_data / "config.json").unlink()
        self.repo.index.remove("user_data/config.json")
        self.repo.index.add("comfyui_version.py")
        self.repo.index.add("tracked.txt")
        self.repo.index.add("requirements.txt")
        self.repo.index.write()
        target_tree = self.repo.index.write_tree()
        self.target = self.repo.create_commit(
            None,
            self.signature,
            self.signature,
            "target release",
            target_tree,
            [self.old],
        )

        # Restore the actual checkout to the old revision. The target commit
        # remains available as a real object in this local repository.
        self.repo.checkout_tree(self.repo[self.old], strategy=pygit2.GIT_CHECKOUT_FORCE)
        self.repo.index.read_tree(self.repo[self.old].tree)
        self.repo.index.write()
        self.repo.set_head(self.old)

        self.backup_branch = "backup_before_update_20261229_120000"
        self.metadata = {
            "schema_version": SOURCE_METADATA_SCHEMA_VERSION,
            "portable_root": str(self.root),
            "comfyui_dir": str(self.comfyui_dir),
            "old_commit": str(self.old),
            "target_commit": str(self.target),
            "old_version": "0.49.0",
            "target_version": "0.50.0",
            "backup_branch": self.backup_branch,
        }

    def operations(self):
        return build_source_update_operations(
            self.metadata, expected_portable_root=self.root
        )

    def assert_revision_is_clean(self, commit: pygit2.Commit) -> None:
        # The adapter deliberately opens a fresh Repository for each callback.
        # Do not assert through self.repo: that long-lived handle can retain a
        # stale Index cache after another Repository instance updates the disk.
        observed_repo = pygit2.Repository(str(self.comfyui_dir))
        self.assertEqual(observed_repo.head.target, commit.id)
        self.assertTrue(observed_repo.head_is_detached)
        actual_tree = observed_repo.index.write_tree()
        if actual_tree != commit.tree.id:
            index_entries = [
                (entry.path, str(entry.id), entry.mode)
                for entry in observed_repo.index
            ]
            expected_entries = [
                (entry.name, str(entry.id), entry.filemode)
                for entry in commit.tree
            ]
            self.fail(
                "Index tree differs from commit tree: "
                f"actual={actual_tree}, expected={commit.tree.id}, "
                f"index_entries={index_entries!r}, "
                f"expected_root_entries={expected_entries!r}, "
                f"status={observed_repo.status()!r}"
            )
        self.assertEqual(observed_repo.status(), {})

    def test_real_checkout_verify_rollback_and_repeated_calls(self):
        ops = self.operations()

        ops.source_update()
        self.assert_revision_is_clean(self.repo[self.target])
        self.assertEqual(
            (self.comfyui_dir / "comfyui_version.py").read_text(encoding="utf-8").strip(),
            '__version__ = "0.50.0"',
        )
        self.assertEqual(
            self.repo.branches.local[self.backup_branch].target, self.old
        )

        # Repeating update and verification must remain safe and idempotent.
        ops.source_update()
        ops.verify()
        self.assert_revision_is_clean(self.repo[self.target])

        ops.rollback_source()
        self.assert_revision_is_clean(self.repo[self.old])
        self.assertTrue((self.comfyui_dir / "user_data" / "config.json").is_file())
        self.assertEqual(
            self.repo.branches.local[self.backup_branch].target, self.old
        )

        # Repeating rollback must not move or delete the backup branch.
        ops.rollback_source()
        self.assert_revision_is_clean(self.repo[self.old])
        self.assertEqual(
            self.repo.branches.local[self.backup_branch].target, self.old
        )

    def test_rebuilt_callbacks_recover_after_update(self):
        self.operations().source_update()

        # Simulate a new process: discard the original callbacks and rebuild
        # them solely from the persisted metadata and independently trusted root.
        recovered_ops = self.operations()
        recovered_ops.rollback_source()
        self.assert_revision_is_clean(self.repo[self.old])

    def test_rollback_refuses_tracked_edits_created_after_update(self):
        self.operations().source_update()
        (self.comfyui_dir / "tracked.txt").write_text(
            "user modification\n", encoding="utf-8"
        )

        with self.assertRaisesRegex(RuntimeError, "tracked local changes"):
            self.operations().rollback_source()

        self.assertEqual(self.repo.head.target, self.target)
        self.assertEqual(
            (self.comfyui_dir / "tracked.txt").read_text(encoding="utf-8"),
            "user modification\n",
        )

    def test_rollback_refuses_ignored_file_conflicting_with_old_tree(self):
        self.operations().source_update()
        user_data = self.comfyui_dir / "user_data"
        user_data.mkdir(exist_ok=True)
        (user_data / "config.json").write_text(
            '{"user": "new data"}\n', encoding="utf-8"
        )

        with self.assertRaisesRegex(RuntimeError, "Ignored files or directories conflict"):
            self.operations().rollback_source()

        self.assertEqual(self.repo.head.target, self.target)
        self.assertEqual(
            (user_data / "config.json").read_text(encoding="utf-8"),
            '{"user": "new data"}\n',
        )

    def test_coordinator_recovers_real_git_after_interruption_before_source_updated(self):
        journal_path = self.root / "transaction.json"
        ops = self.operations()
        events = []

        def update_then_interrupt():
            events.append("source-update")
            ops.source_update()
            # Simulate process termination after checkout, before the coordinator
            # can durably advance the journal from source_updating.
            raise SystemExit("simulated process interruption")

        with self.assertRaisesRegex(SystemExit, "simulated process interruption"):
            run_transaction(
                journal_path,
                {
                    "install": [],
                    "rollback_requirements": [],
                    "rollback_blockers": [],
                    "newly_introduced": [],
                },
                source_update=update_then_interrupt,
                dependency_install=lambda: self.fail("dependencies must not install"),
                verify=lambda: self.fail("verification must not run"),
                rollback_dependencies=lambda: self.fail(
                    "dependencies cannot have changed before source_updated"
                ),
                rollback_source=ops.rollback_source,
                metadata={"source_update": self.metadata},
            )

        interrupted = load_transaction_journal(journal_path)
        self.assertEqual(interrupted["phase"], "source_updating")
        self.assertEqual(
            interrupted["metadata"]["source_update"]["target_commit"],
            str(self.target),
        )
        self.assert_revision_is_clean(self.repo[self.target])

        # Simulate a fresh process: reconstruct callbacks only from the journal.
        recovered_metadata = load_transaction_journal(journal_path)["metadata"]["source_update"]
        recovered_ops = build_source_update_operations(
            recovered_metadata, expected_portable_root=self.root
        )
        result = recover_transaction(
            journal_path,
            rollback_dependencies=lambda: self.fail(
                "dependencies must remain untouched"
            ),
            rollback_source=recovered_ops.rollback_source,
        )

        self.assertEqual(result, "rolled_back")
        self.assertEqual(load_transaction_journal(journal_path)["phase"], "rolled_back")
        self.assert_revision_is_clean(self.repo[self.old])
        self.assertEqual(events, ["source-update"])

    def test_coordinator_dependency_failure_rolls_back_real_git_after_dependencies(self):
        journal_path = self.root / "transaction.json"
        ops = self.operations()
        events = []

        def install_then_fail():
            events.append("dependency-install")
            raise RuntimeError("simulated dependency installation failure")

        def rollback_dependencies():
            events.append("dependency-rollback")

        def rollback_source():
            events.append("source-rollback")
            ops.rollback_source()

        with self.assertRaisesRegex(RuntimeError, "was rolled back"):
            run_transaction(
                journal_path,
                {
                    "install": [],
                    "rollback_requirements": [],
                    "rollback_blockers": [],
                    "newly_introduced": [],
                },
                source_update=ops.source_update,
                dependency_install=install_then_fail,
                verify=lambda: self.fail("verification must not run"),
                rollback_dependencies=rollback_dependencies,
                rollback_source=rollback_source,
                metadata={"source_update": self.metadata},
            )

        self.assertEqual(
            events,
            ["dependency-install", "dependency-rollback", "source-rollback"],
        )
        journal = load_transaction_journal(journal_path)
        self.assertEqual(journal["phase"], "rolled_back")
        self.assertEqual(journal["failed_phase"], "dependencies_installing")
        self.assert_revision_is_clean(self.repo[self.old])

    def test_coordinator_retry_is_safe_if_process_stops_after_real_git_rollback(self):
        journal_path = self.root / "transaction.json"
        ops = self.operations()

        def install_then_fail():
            raise RuntimeError("simulated dependency installation failure")

        from scripts import transaction_coordinator as coordinator

        original_transition = coordinator.transition_transaction_journal
        interrupt_after_rollback = True

        def interrupt_before_rolled_back(path, phase, updates=None):
            nonlocal interrupt_after_rollback
            if phase == "rolled_back" and interrupt_after_rollback:
                interrupt_after_rollback = False
                raise SystemExit("simulated stop after source rollback")
            return original_transition(path, phase, updates)

        with patch(
            "scripts.transaction_coordinator.transition_transaction_journal",
            side_effect=interrupt_before_rolled_back,
        ):
            with self.assertRaisesRegex(SystemExit, "simulated stop after source rollback"):
                run_transaction(
                    journal_path,
                    {
                        "install": [],
                        "rollback_requirements": [],
                        "rollback_blockers": [],
                        "newly_introduced": [],
                    },
                    source_update=ops.source_update,
                    dependency_install=install_then_fail,
                    verify=lambda: self.fail("verification must not run"),
                    rollback_dependencies=lambda: None,
                    rollback_source=ops.rollback_source,
                    metadata={"source_update": self.metadata},
                )

        interrupted = load_transaction_journal(journal_path)
        self.assertEqual(interrupted["phase"], "rolling_back_source")
        self.assert_revision_is_clean(self.repo[self.old])

        # The journal still requests source rollback. The adapter must tolerate
        # replay even though the real Git worktree is already at the old commit.
        recovered_ops = build_source_update_operations(
            interrupted["metadata"]["source_update"],
            expected_portable_root=self.root,
        )
        result = recover_transaction(
            journal_path,
            rollback_dependencies=lambda: self.fail(
                "completed dependency rollback must not repeat"
            ),
            rollback_source=recovered_ops.rollback_source,
        )
        self.assertEqual(result, "rolled_back")
        self.assertEqual(load_transaction_journal(journal_path)["phase"], "rolled_back")
        self.assert_revision_is_clean(self.repo[self.old])

    def test_read_only_preflight_fetches_release_without_mutating_user_repository(self):
        bare_path = self.root / "remote.git"
        bare = pygit2.init_repository(str(bare_path), bare=True)
        self.repo.create_reference("refs/tags/v0.50.0", self.target)
        remote = self.repo.remotes.create("preflight-test-origin", str(bare_path))
        remote.push(["refs/heads/main:refs/heads/main", "refs/tags/v0.50.0:refs/tags/v0.50.0"])
        before_head = self.repo.head.target
        before_refs = sorted((name, str(self.repo.lookup_reference(name).target)) for name in self.repo.references)
        scratch = self.root / "updater-state" / "isolated-git"
        with patch("scripts.source_update_adapter.updater.ensure_official_repository", return_value=remote):
            record, requirements = prepare_source_update_read_only(
                self.root, "0.50.0", scratch
            )
        self.assertEqual(record["old_commit"], str(self.old))
        self.assertEqual(record["target_commit"], str(self.target))
        self.assertEqual(requirements, "requests==2.32.0\n")
        self.assertEqual(self.repo.head.target, before_head)
        after_refs = sorted((name, str(self.repo.lookup_reference(name).target)) for name in self.repo.references)
        self.assertEqual(after_refs, before_refs)
        self.assertTrue(scratch.is_dir())
        self.assertTrue((scratch / "objects.git").is_dir())
        self.assertTrue(
            (scratch / ".comfyui-updater-preflight-owned").is_file()
        )
        self.assertEqual(self.repo.status(), {})

    def test_source_update_and_rollback_refuse_unexpected_head(self):
        unexpected = self.repo.create_commit(
            None,
            self.signature,
            self.signature,
            "unexpected revision",
            self.repo[self.old].tree.id,
            [self.old],
        )
        self.repo.set_head(unexpected)

        with self.assertRaisesRegex(RuntimeError, "neither the recorded old"):
            self.operations().source_update()
        with self.assertRaisesRegex(RuntimeError, "neither the recorded"):
            self.operations().rollback_source()

        self.assertEqual(self.repo.head.target, unexpected)


if __name__ == "__main__":
    unittest.main()

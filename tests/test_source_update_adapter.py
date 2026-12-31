from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import pygit2

from scripts.source_update_adapter import (
    _cleanup_owned_preflight_scratch,
    SOURCE_METADATA_SCHEMA_VERSION,
    build_source_update_operations,
    validate_source_update_metadata,
)


class SourceUpdateAdapterTests(unittest.TestCase):
    def make_metadata(self, root: Path) -> dict:
        return {
            "schema_version": SOURCE_METADATA_SCHEMA_VERSION,
            "portable_root": str(root),
            "comfyui_dir": str(root / "ComfyUI"),
            "old_commit": "1" * 40,
            "target_commit": "2" * 40,
            "old_version": "0.49.0",
            "target_version": "0.50.0",
            "backup_branch": "backup_before_update_20261229_120000",
        }

    def test_metadata_is_normalized_and_json_serializable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = validate_source_update_metadata(self.make_metadata(root))
            self.assertEqual(record["portable_root"], str(root.resolve()))
            self.assertEqual(record["comfyui_dir"], str((root / "ComfyUI").resolve()))

    def test_metadata_rejects_missing_fields_and_unknown_schema(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata = self.make_metadata(root)
            del metadata["target_commit"]
            with self.assertRaisesRegex(RuntimeError, "missing or unsupported"):
                validate_source_update_metadata(metadata)
            metadata = self.make_metadata(root)
            metadata["schema_version"] = True
            with self.assertRaisesRegex(RuntimeError, "schema version"):
                validate_source_update_metadata(metadata)

    def test_metadata_rejects_path_escape_and_mismatched_repository(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata = self.make_metadata(root)
            metadata["comfyui_dir"] = str(root.parent / "outside")
            with self.assertRaisesRegex(RuntimeError, "Portable root"):
                validate_source_update_metadata(metadata)
            metadata = self.make_metadata(root)
            metadata["portable_root"] = "relative"
            with self.assertRaisesRegex(RuntimeError, "absolute"):
                validate_source_update_metadata(metadata)

    def test_callback_builder_requires_independently_trusted_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata = self.make_metadata(root)
            with self.assertRaisesRegex(RuntimeError, "caller's expected Portable root"):
                build_source_update_operations(
                    metadata,
                    expected_portable_root=root / "another-portable",
                )

    def test_metadata_rejects_invalid_commit_version_and_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for field, value in (
                ("old_commit", "not-a-commit"),
                ("target_version", "v0.50.0"),
                ("backup_branch", "../unsafe"),
            ):
                metadata = self.make_metadata(root)
                metadata[field] = value
                with self.subTest(field=field):
                    with self.assertRaises(RuntimeError):
                        validate_source_update_metadata(metadata)

    def _operations(self, root: Path, head_id: str):
        metadata = self.make_metadata(root)
        repo = MagicMock()
        comfyui_dir = root / "ComfyUI"
        comfyui_dir.mkdir()
        old = MagicMock()
        old.id = pygit2.Oid(hex="1" * 40)
        target = MagicMock()
        target.id = pygit2.Oid(hex="2" * 40)
        repo.branches.local = {
            metadata["backup_branch"]: MagicMock(target=old.id)
        }
        current = MagicMock()
        current.id = pygit2.Oid(hex=head_id)
        patches = [
            patch("scripts.source_update_adapter._open_repository", return_value=(repo, comfyui_dir)),
            patch("scripts.source_update_adapter._resolve_commit", side_effect=lambda _repo, oid: old if oid == str(old.id) else target),
            patch("scripts.source_update_adapter._head_commit", return_value=current),
            patch("scripts.source_update_adapter._verify_revision"),
            patch("scripts.source_update_adapter._ensure_backup_branch"),
            patch("scripts.source_update_adapter.updater.ensure_no_tracked_changes"),
            patch("scripts.source_update_adapter.updater.ensure_no_ignored_path_conflicts"),
            patch("scripts.source_update_adapter.updater.checkout_detached"),
            patch("scripts.source_update_adapter.updater.rollback"),
        ]
        started = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        names = ["open", "resolve", "head", "verify", "backup", "tracked", "ignored", "checkout", "rollback"]
        return metadata, repo, old, target, current, dict(zip(names, started))

    def test_update_checks_out_target_and_repeated_update_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata, repo, old, target, current, mocks = self._operations(root, "1" * 40)
            ops = build_source_update_operations(metadata, expected_portable_root=root)
            ops.source_update()
            mocks["checkout"].assert_called_once_with(repo, target)
            mocks["backup"].assert_called_once_with(repo, metadata["backup_branch"], old)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata, repo, old, target, current, mocks = self._operations(root, "2" * 40)
            ops = build_source_update_operations(metadata, expected_portable_root=root)
            ops.source_update()
            mocks["checkout"].assert_not_called()
            mocks["verify"].assert_called_once_with(repo, root / "ComfyUI", target, "0.50.0")
            mocks["backup"].assert_called_once_with(repo, metadata["backup_branch"], old)

    def test_update_refuses_unexpected_head_without_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata, repo, old, target, current, mocks = self._operations(root, "3" * 40)
            ops = build_source_update_operations(metadata, expected_portable_root=root)
            with self.assertRaisesRegex(RuntimeError, "neither the recorded old"):
                ops.source_update()
            mocks["checkout"].assert_not_called()

    def test_rollback_restores_old_commit_and_repeated_rollback_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata, repo, old, target, current, mocks = self._operations(root, "2" * 40)
            ops = build_source_update_operations(metadata, expected_portable_root=root)
            ops.rollback_source()
            mocks["rollback"].assert_called_once_with(repo, old)
            mocks["verify"].assert_called_once_with(repo, root / "ComfyUI", old, "0.49.0")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata, repo, old, target, current, mocks = self._operations(root, "1" * 40)
            ops = build_source_update_operations(metadata, expected_portable_root=root)
            ops.rollback_source()
            mocks["rollback"].assert_not_called()
            mocks["verify"].assert_called_once_with(repo, root / "ComfyUI", old, "0.49.0")

    def test_rollback_refuses_unexpected_head(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata, repo, old, target, current, mocks = self._operations(root, "3" * 40)
            ops = build_source_update_operations(metadata, expected_portable_root=root)
            with self.assertRaisesRegex(RuntimeError, "neither the recorded"):
                ops.rollback_source()
            mocks["rollback"].assert_not_called()


    def test_preflight_scratch_cleanup_removes_only_the_owned_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owned = root / ".preflight-git-owned"
            owned.mkdir()
            (owned / "objects.git").mkdir()
            unrelated = root / ".preflight-git-unrelated"
            unrelated.mkdir()
            _cleanup_owned_preflight_scratch(owned)
            self.assertFalse(owned.exists())
            self.assertTrue(unrelated.is_dir())

    def test_preflight_scratch_cleanup_warns_and_leaves_locked_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            owned = Path(directory) / ".preflight-git-owned"
            owned.mkdir()
            with patch("shutil.rmtree", side_effect=PermissionError("locked")), \
                 patch("builtins.print") as output:
                _cleanup_owned_preflight_scratch(owned)
            output.assert_called_once()
            self.assertTrue(owned.is_dir())



if __name__ == "__main__":
    unittest.main()

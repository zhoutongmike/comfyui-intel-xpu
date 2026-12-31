"""Restart-safe adapter between the ComfyUI Git updater and transaction coordinator.

This module prepares a serializable source-update record and rebuilds callbacks
from that record. It does not execute pip or invoke the transaction coordinator.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
from typing import Callable

import pygit2

from scripts import update_comfyui as updater
from scripts.pip_network import PipNetworkConfig


SOURCE_METADATA_SCHEMA_VERSION = 1
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_BACKUP_BRANCH_RE = re.compile(
    r"^backup_before_update_[0-9]{8}_[0-9]{6}(?:_[2-9]|_[1-9][0-9]+)?$"
)
_REQUIRED_FIELDS = {
    "schema_version",
    "portable_root",
    "comfyui_dir",
    "old_commit",
    "target_commit",
    "old_version",
    "target_version",
    "backup_branch",
}


@dataclass(frozen=True)
class SourceUpdateOperations:
    """Callbacks that can be reconstructed from persisted source metadata."""

    source_update: Callable[[], None]
    verify: Callable[[], None]
    rollback_source: Callable[[], None]


def _choose_backup_branch_name(repo: pygit2.Repository) -> str:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"backup_before_update_{timestamp}"
    name = base_name
    suffix = 1
    while name in repo.branches.local:
        suffix += 1
        name = f"{base_name}_{suffix}"
    return name


def validate_source_update_metadata(metadata: object) -> dict:
    """Validate the complete, JSON-serializable source recovery record."""
    if not isinstance(metadata, dict) or set(metadata) != _REQUIRED_FIELDS:
        raise RuntimeError("Source update metadata has missing or unsupported fields.")
    if (
        type(metadata.get("schema_version")) is not int
        or metadata["schema_version"] != SOURCE_METADATA_SCHEMA_VERSION
    ):
        raise RuntimeError("Unsupported source update metadata schema version.")

    root_text = metadata.get("portable_root")
    repo_text = metadata.get("comfyui_dir")
    if not isinstance(root_text, str) or not root_text:
        raise RuntimeError("Source update metadata has an invalid Portable root.")
    if not isinstance(repo_text, str) or not repo_text:
        raise RuntimeError("Source update metadata has an invalid ComfyUI repository path.")

    root = Path(root_text)
    repo_path = Path(repo_text)
    if not root.is_absolute() or not repo_path.is_absolute():
        raise RuntimeError("Source update paths must be absolute.")
    try:
        resolved_root = root.resolve(strict=False)
        resolved_repo = repo_path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError("Source update paths cannot be safely resolved.") from exc
    if resolved_repo != resolved_root / "ComfyUI":
        raise RuntimeError(
            "Source update repository path must be the Portable root's ComfyUI directory."
        )

    old_commit = metadata.get("old_commit")
    target_commit = metadata.get("target_commit")
    if not isinstance(old_commit, str) or not _COMMIT_RE.fullmatch(old_commit):
        raise RuntimeError("Source update metadata has an invalid old Commit ID.")
    if not isinstance(target_commit, str) or not _COMMIT_RE.fullmatch(target_commit):
        raise RuntimeError("Source update metadata has an invalid target Commit ID.")
    if old_commit == target_commit:
        raise RuntimeError("Source update old and target Commit IDs must differ.")

    old_version = metadata.get("old_version")
    target_version = metadata.get("target_version")
    if not isinstance(old_version, str) or not _VERSION_RE.fullmatch(old_version):
        raise RuntimeError("Source update metadata has an invalid old version.")
    if not isinstance(target_version, str) or not _VERSION_RE.fullmatch(target_version):
        raise RuntimeError("Source update metadata has an invalid target version.")
    if old_version == target_version:
        raise RuntimeError("Source update old and target versions must differ.")

    backup_branch = metadata.get("backup_branch")
    if not isinstance(backup_branch, str) or not _BACKUP_BRANCH_RE.fullmatch(backup_branch):
        raise RuntimeError("Source update metadata has an invalid backup branch name.")

    normalized = dict(metadata)
    normalized["portable_root"] = str(resolved_root)
    normalized["comfyui_dir"] = str(resolved_repo)
    return normalized


def prepare_source_update(
    portable_root: Path | str, target_version: str,
    *, proxy: str | None = None, mirror: str | None = None,
    pip_network: PipNetworkConfig | None = None,
) -> dict:
    """Fetch and preflight an official release without changing the worktree.

    The returned record is intended to be stored under transaction metadata
    before source_update is invoked. No backup branch is created here; that
    mutation happens only after the coordinator has persisted its Journal.
    """
    if not isinstance(target_version, str) or not _VERSION_RE.fullmatch(target_version):
        raise RuntimeError(
            "Version must be a stable numeric release such as 0.50.0 "
            "(without the leading v)."
        )

    root = Path(portable_root).expanduser().resolve()
    comfyui_dir = (root / "ComfyUI").resolve()
    if comfyui_dir.parent != root or comfyui_dir.name != "ComfyUI":
        raise RuntimeError("ComfyUI repository must be a real child directory of Portable root.")
    if not comfyui_dir.is_dir():
        raise RuntimeError(f"ComfyUI repository directory was not found: {comfyui_dir}")

    repo = pygit2.Repository(str(comfyui_dir))
    remote = updater.ensure_official_repository(repo)
    updater.ensure_no_tracked_changes(repo)
    if repo.head_is_unborn:
        raise RuntimeError("The ComfyUI repository has no current commit.")

    old_commit = repo[repo.head.target].peel(pygit2.Commit)
    old_version = updater.read_version(comfyui_dir)
    if old_version == target_version:
        raise RuntimeError(f"ComfyUI is already at v{target_version}; nothing to update.")

    # Fetch and ignored-path preflight happen before the Journal or worktree changes.
    target_commit = updater.obtain_release_tag(
        repo, remote, target_version, proxy=proxy, mirror=mirror,
        pip_network=pip_network,
    )
    updater.ensure_no_ignored_path_conflicts(
        repo, comfyui_dir, old_commit, target_commit
    )

    metadata = {
        "schema_version": SOURCE_METADATA_SCHEMA_VERSION,
        "portable_root": str(root),
        "comfyui_dir": str(comfyui_dir),
        "old_commit": str(old_commit.id),
        "target_commit": str(target_commit.id),
        "old_version": old_version,
        "target_version": target_version,
        "backup_branch": _choose_backup_branch_name(repo),
    }
    return validate_source_update_metadata(metadata)




def _cleanup_owned_preflight_scratch(scratch: Path) -> None:
    """Best-effort cleanup of the exact scratch directory created by this call."""
    import shutil

    try:
        shutil.rmtree(scratch)
    except FileNotFoundError:
        pass
    except OSError as exc:
        # libgit2 may briefly retain Windows pack/index handles after free().
        # Keep the directory rather than turning a successful preflight into a failure.
        print(
            "Warning: could not clean this updater-owned Git preflight directory; "
            f"it will be left for later cleanup: {scratch} ({exc})"
        )


def prepare_source_update_read_only(
    portable_root: Path | str,
    target_version: str,
    scratch_dir: Path | str,
    *,
    proxy: str | None = None,
    mirror: str | None = None,
    pip_network: PipNetworkConfig | None = None,
) -> tuple[dict, str]:
    """Resolve and validate a release using an isolated bare repository.

    All fetched Git objects and temporary refs are confined to scratch_dir.
    The user's ComfyUI repository, refs, index, and worktree are only read.
    """
    import gc
    import shutil

    if not isinstance(target_version, str) or not _VERSION_RE.fullmatch(target_version):
        raise RuntimeError("Version must be a stable numeric release such as 0.50.0 (without the leading v).")

    root = Path(portable_root).expanduser().resolve()
    comfyui_dir = (root / "ComfyUI").resolve()
    if comfyui_dir.parent != root or comfyui_dir.name != "ComfyUI" or not comfyui_dir.is_dir():
        raise RuntimeError(f"ComfyUI repository directory was not found: {comfyui_dir}")

    repo = pygit2.Repository(str(comfyui_dir))
    remote = updater.ensure_official_repository(repo)
    updater.ensure_no_tracked_changes(repo)
    if repo.head_is_unborn:
        raise RuntimeError("The ComfyUI repository has no current commit.")

    old_commit = repo[repo.head.target].peel(pygit2.Commit)
    old_version = updater.read_version(comfyui_dir)
    if old_version == target_version:
        raise RuntimeError(f"ComfyUI is already at v{target_version}; nothing to update.")

    scratch = Path(scratch_dir).expanduser().resolve()
    if scratch == comfyui_dir or comfyui_dir in scratch.parents:
        raise RuntimeError("Preflight Git scratch directory must be outside the ComfyUI worktree.")
    scratch.mkdir(parents=True, exist_ok=False)
    bare_path = scratch / "objects.git"
    isolated = None
    isolated_remote = None
    target_commit = None
    requirements_blob = None
    try:
        isolated = pygit2.init_repository(str(bare_path), bare=True)
        isolated_remote = isolated.remotes.create("origin", remote.url)
        target_commit = updater.obtain_release_tag(
            isolated, isolated_remote, target_version, proxy=proxy, mirror=mirror,
            pip_network=pip_network,
        )

        current_paths = updater.collect_tracked_paths(repo, old_commit.tree)
        target_paths = updater.collect_tracked_paths(isolated, target_commit.tree)
        ignored_paths = updater.scan_ignored_paths(repo, comfyui_dir, current_paths)
        current_index = updater.build_tracked_path_index(current_paths)
        target_index = updater.build_tracked_path_index(target_paths)
        conflicts = []
        for ignored_path in ignored_paths:
            for label, path_index in (("current", current_index), ("target", target_index)):
                tracked = updater.find_conflicting_tracked_path(
                    ignored_path, path_index[0], path_index[1]
                )
                if tracked is not None:
                    conflicts.append((ignored_path, label, tracked))
        if conflicts:
            preview = "\\n".join(
                f"  - ignored: {ignored} | {label} commit tracks: {tracked}"
                for ignored, label, tracked in conflicts[:20]
            )
            raise RuntimeError(
                "Ignored files or directories conflict with paths in the current or "
                "target ComfyUI commit. The update was stopped to protect user data.\\n"
                + preview
            )

        try:
            requirements_blob = target_commit.tree["requirements.txt"]
            requirements_text = requirements_blob.data.decode("utf-8-sig")
        except (KeyError, UnicodeDecodeError) as exc:
            raise RuntimeError("Target ComfyUI commit has no valid root requirements.txt.") from exc

        metadata = {
            "schema_version": SOURCE_METADATA_SCHEMA_VERSION,
            "portable_root": str(root),
            "comfyui_dir": str(comfyui_dir),
            "old_commit": str(old_commit.id),
            "target_commit": str(target_commit.id),
            "old_version": old_version,
            "target_version": target_version,
            "backup_branch": _choose_backup_branch_name(repo),
        }
        return validate_source_update_metadata(metadata), requirements_text
    finally:
        # Keep the isolated object database inside the updater state directory.
        # Windows/libgit2 may retain pack-index handles beyond Python wrapper
        # destruction; deleting it here is unreliable. The caller uses a unique
        # scratch path, so this cache cannot affect the user's ComfyUI repository.
        requirements_blob = None
        target_commit = None
        isolated_remote = None
        if isolated is not None:
            isolated.free()
        isolated = None
        gc.collect()
        _cleanup_owned_preflight_scratch(scratch)


def _open_repository(
    metadata: dict,
    expected_portable_root: Path | str,
) -> tuple[pygit2.Repository, Path]:
    record = validate_source_update_metadata(metadata)
    expected_root = Path(expected_portable_root).expanduser().resolve()
    if Path(record["portable_root"]) != expected_root:
        raise RuntimeError(
            "Recorded Portable root does not match the caller's expected Portable root."
        )
    comfyui_dir = expected_root / "ComfyUI"
    if not comfyui_dir.is_dir():
        raise RuntimeError(f"ComfyUI repository directory is missing: {comfyui_dir}")
    repo = pygit2.Repository(str(comfyui_dir))
    updater.ensure_official_repository(repo)
    return repo, comfyui_dir


def _resolve_commit(repo: pygit2.Repository, commit_id: str) -> pygit2.Commit:
    try:
        return repo[pygit2.Oid(hex=commit_id)].peel(pygit2.Commit)
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError(f"Recorded ComfyUI Commit is unavailable: {commit_id}") from exc


def _head_commit(repo: pygit2.Repository) -> pygit2.Commit:
    if repo.head_is_unborn:
        raise RuntimeError("The ComfyUI repository has an unborn HEAD.")
    try:
        return repo[repo.head.target].peel(pygit2.Commit)
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("Cannot resolve the current ComfyUI HEAD.") from exc


def _verify_revision(
    repo: pygit2.Repository,
    comfyui_dir: Path,
    expected_commit: pygit2.Commit,
    expected_version: str,
) -> None:
    actual_head = _head_commit(repo)
    if actual_head.id != expected_commit.id:
        raise RuntimeError(
            "ComfyUI HEAD verification failed: "
            f"expected {expected_commit.id}, found {actual_head.id}."
        )
    actual_version = updater.read_version(comfyui_dir)
    if actual_version != expected_version:
        raise RuntimeError(
            "ComfyUI version verification failed: "
            f"expected {expected_version}, found {actual_version}."
        )
    updater.ensure_no_tracked_changes(repo)


def _ensure_backup_branch(
    repo: pygit2.Repository,
    branch_name: str,
    old_commit: pygit2.Commit,
) -> None:
    try:
        branch = repo.branches.local[branch_name]
    except KeyError:
        repo.branches.local.create(branch_name, old_commit)
        return
    if branch.target != old_commit.id:
        raise RuntimeError(
            f"Backup branch {branch_name} exists but does not point to the recorded old Commit."
        )


def build_source_update_operations(
    metadata: dict,
    *,
    expected_portable_root: Path | str,
) -> SourceUpdateOperations:
    """Rebuild callbacks from Journal data, anchored to a caller-trusted Portable root."""
    record = validate_source_update_metadata(metadata)
    expected_root = Path(expected_portable_root).expanduser().resolve()
    if Path(record["portable_root"]) != expected_root:
        raise RuntimeError(
            "Recorded Portable root does not match the caller's expected Portable root."
        )

    def source_update() -> None:
        repo, comfyui_dir = _open_repository(record, expected_root)
        old_commit = _resolve_commit(repo, record["old_commit"])
        target_commit = _resolve_commit(repo, record["target_commit"])
        current = _head_commit(repo)

        if current.id == target_commit.id:
            _verify_revision(
                repo, comfyui_dir, target_commit, record["target_version"]
            )
            _ensure_backup_branch(repo, record["backup_branch"], old_commit)
            return
        if current.id != old_commit.id:
            raise RuntimeError(
                "Refusing source update because HEAD is neither the recorded old "
                "Commit nor the recorded target Commit."
            )

        updater.ensure_no_tracked_changes(repo)
        updater.ensure_no_ignored_path_conflicts(
            repo, comfyui_dir, old_commit, target_commit
        )
        _ensure_backup_branch(repo, record["backup_branch"], old_commit)
        updater.checkout_detached(repo, target_commit)
        _verify_revision(
            repo, comfyui_dir, target_commit, record["target_version"]
        )

    def verify() -> None:
        repo, comfyui_dir = _open_repository(record, expected_root)
        target_commit = _resolve_commit(repo, record["target_commit"])
        _verify_revision(
            repo, comfyui_dir, target_commit, record["target_version"]
        )

    def rollback_source() -> None:
        repo, comfyui_dir = _open_repository(record, expected_root)
        old_commit = _resolve_commit(repo, record["old_commit"])
        target_commit = _resolve_commit(repo, record["target_commit"])
        current = _head_commit(repo)

        if current.id not in {old_commit.id, target_commit.id}:
            raise RuntimeError(
                "Refusing source rollback because HEAD is neither the recorded "
                "old Commit nor the recorded target Commit."
            )

        try:
            branch = repo.branches.local[record["backup_branch"]]
        except KeyError:
            branch = None
        if branch is not None and branch.target != old_commit.id:
            raise RuntimeError(
                f"Backup branch {record['backup_branch']} no longer points to the recorded old Commit."
            )

        # Recheck ignored paths during recovery: users may have created files
        # after an interrupted update. FORCE checkout must not overwrite them.
        updater.ensure_no_ignored_path_conflicts(
            repo, comfyui_dir, current, old_commit
        )
        # Never force-reset tracked edits made after an interruption. If a crash
        # left a partially checked-out worktree, stop for manual inspection
        # rather than risk overwriting user changes.
        updater.ensure_no_tracked_changes(repo)

        if current.id == old_commit.id:
            _verify_revision(
                repo, comfyui_dir, old_commit, record["old_version"]
            )
            return

        updater.rollback(repo, old_commit)
        _verify_revision(
            repo, comfyui_dir, old_commit, record["old_version"]
        )

    return SourceUpdateOperations(
        source_update=source_update,
        verify=verify,
        rollback_source=rollback_source,
    )

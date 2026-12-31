"""Transaction orchestration and interrupted-update recovery.

Operations are injected callbacks so this module can be tested without touching
ComfyUI, Git worktrees, or a real Python environment.

Rollback callback contract:
- rollback_dependencies and rollback_source may be invoked more than once. A
  process can stop after a callback changes the environment but before the
  corresponding journal phase is durably written.
- Both rollback callbacks must therefore be idempotent: repeating a completed
  rollback must converge on the same intended pre-update state without causing
  additional changes or damaging unrelated state.
- A callback must verify the resulting environment itself and raise an exception
  if it cannot establish the intended state. Returning normally is treated as
  success by the coordinator; the coordinator does not inspect the worktree or
  installed packages on the callback behalf.
- Rollback callbacks must use the transaction recorded baseline (for example,
  the original source revision or exact package artifacts), not a moving latest
  target.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from scripts.update_transaction import (
    load_transaction_journal,
    transition_transaction_journal,
    write_transaction_journal,
)
from scripts.managed_baseline import (
    managed_baseline_digest,
    read_managed_artifact_baseline_payload,
    write_managed_artifact_baseline,
)


# Callbacks are synchronous. Return values are ignored; failures must raise.
Operation = Callable[[], object]
_ROLLBACK_PHASES = {
    "rolling_back_dependencies",
    "dependencies_rolled_back",
    "rolling_back_source",
}



class TransactionLockError(RuntimeError):
    """Raised when another process already owns this transaction lock."""


@contextmanager
def _exclusive_file_lock(lock_path: Path, *, scope: str):
    """Hold an OS-level, non-blocking exclusive lock on one persistent lock file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+b")
    locked = False
    try:
        # msvcrt.locking locks a byte range and requires that byte to exist.
        if lock_path.stat().st_size == 0:
            stream.seek(0)
            stream.write(b"\\0")
            stream.flush()
        stream.seek(0)
        try:
            if __import__("os").name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except (OSError, BlockingIOError) as exc:
            raise TransactionLockError(
                f"Another updater process holds the {scope} lock: {lock_path}"
            ) from exc
        yield
    finally:
        if locked:
            if __import__("os").name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


@contextmanager
def updater_lock(portable_root: Path):
    """Serialize the complete updater lifecycle for one Portable installation."""
    lock_path = Path(portable_root).resolve() / ".comfyui-intel-xpu-updater.lock"
    with _exclusive_file_lock(lock_path, scope="Portable updater"):
        yield


@contextmanager
def _transaction_lock(journal_path: Path):
    """Hold an OS-level, non-blocking exclusive lock for one transaction journal."""
    lock_path = journal_path.parent / ".comfyui-update.lock"
    with _exclusive_file_lock(lock_path, scope="transaction"):
        yield


def _record_failure(path: Path, error: BaseException) -> None:
    """Persist failure evidence through the same durable journal writer."""
    payload = load_transaction_journal(path)
    current_phase = payload["phase"]
    updates = {
        "failed_phase": payload.get("failed_phase") or current_phase,
        "last_error": f"{type(error).__name__}: {error}",
    }
    if current_phase in _ROLLBACK_PHASES:
        updates["rollback_failed_phase"] = current_phase
    transition_transaction_journal(path, "rollback_failed", updates)


def _recovery_state(journal: dict) -> tuple[bool, bool]:
    """Return (dependencies_need_rollback, source_needs_rollback)."""
    phase = journal["phase"]
    failed_phase = journal.get("failed_phase")
    rollback_failed_phase = journal.get("rollback_failed_phase")

    if phase == "rollback_failed":
        if rollback_failed_phase == "rolling_back_dependencies":
            return True, True
        if rollback_failed_phase in {"dependencies_rolled_back", "rolling_back_source"}:
            return False, True
        # The transaction operation itself failed before rollback began.
        effective_phase = failed_phase
    else:
        effective_phase = phase

    if effective_phase == "prepared":
        return False, False

    dependencies_may_have_changed = effective_phase in {
        "dependencies_installing",
        "dependencies_installed",
        "verifying",
        "rolling_back_dependencies",
        "dependencies_rolled_back",
    }
    dependencies_already_rolled_back = effective_phase == "dependencies_rolled_back"
    return (
        dependencies_may_have_changed and not dependencies_already_rolled_back,
        True,
    )


def _resolve_expected_baseline_path(
    baseline_commit: dict,
    expected_baseline_path: Path | None,
) -> Path:
    """Bind a journal baseline target to the caller's independently trusted path."""
    if expected_baseline_path is None:
        raise RuntimeError(
            "An expected_baseline_path is required for transactions with a baseline commit."
        )
    if not isinstance(baseline_commit, dict) or not isinstance(
        baseline_commit.get("path"), str
    ):
        raise RuntimeError("Cannot recover baseline commit: journal has no valid path.")
    recorded_path = Path(baseline_commit["path"])
    expected_path = Path(expected_baseline_path)
    if (
        not recorded_path.is_absolute()
        or ".." in recorded_path.parts
        or not expected_path.is_absolute()
        or ".." in expected_path.parts
    ):
        raise RuntimeError(
            "Baseline paths must be absolute and cannot contain '..' path components."
        )
    try:
        recorded_target = recorded_path.resolve(strict=False)
        expected_target = expected_path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError("Cannot safely resolve the managed artifact baseline path.") from exc
    if recorded_target != expected_target:
        raise RuntimeError(
            "Transaction journal baseline path does not match the expected baseline path; "
            f"refusing to access either target: {recorded_path}"
        )
    return expected_target


def _finish_baseline_commit(
    journal_path: Path,
    journal: dict,
    expected_baseline_path: Path | None,
) -> str:
    """Idempotently finish the baseline commit recorded in the journal."""
    commit = journal.get("baseline_commit")
    if not isinstance(commit, dict):
        raise RuntimeError("Cannot recover baseline commit: journal has no commit payload.")
    baseline_path = _resolve_expected_baseline_path(commit, expected_baseline_path)
    current = read_managed_artifact_baseline_payload(baseline_path)
    current_digest = managed_baseline_digest(current) if current is not None else None
    old_digest = commit["old_sha256"]
    new_digest = commit["new_sha256"]
    if current_digest == new_digest:
        pass
    elif current_digest == old_digest:
        write_managed_artifact_baseline(baseline_path, commit["new_payload"])
    else:
        raise RuntimeError(
            "Managed artifact baseline conflicts with both the previous and candidate "
            f"transaction states; refusing to overwrite it: {baseline_path}"
        )
    transition_transaction_journal(journal_path, "verified")
    return "verified"


def _recover_transaction_locked(
    journal_path: Path,
    rollback_dependencies: Operation,
    rollback_source: Operation,
    expected_baseline_path: Path | None = None,
) -> str:
    """Resume rollback or finish a durable baseline commit while holding the lock."""
    journal = load_transaction_journal(journal_path)
    phase = journal["phase"]
    if journal.get("baseline_commit") is not None:
        _resolve_expected_baseline_path(
            journal["baseline_commit"], expected_baseline_path
        )
    if phase == "committing_baseline" or (
        phase == "rollback_failed" and journal.get("failed_phase") == "committing_baseline"
    ):
        return _finish_baseline_commit(
            journal_path, journal, expected_baseline_path
        )
    if phase == "verified":
        return "verified"
    if phase == "rolled_back":
        return "rolled_back"

    dependencies_need_rollback, source_needs_rollback = _recovery_state(journal)
    if not source_needs_rollback:
        transition_transaction_journal(journal_path, "rolled_back")
        return "rolled_back"

    # A process may have stopped before the original exception was recorded.
    # Preserve the phase from which recovery begins before advancing rollback.
    if phase != "rollback_failed" and not journal.get("failed_phase"):
        transition_transaction_journal(
            journal_path,
            phase,
            {"failed_phase": phase},
        )

    try:
        if dependencies_need_rollback:
            current = load_transaction_journal(journal_path)["phase"]
            if current != "rolling_back_dependencies":
                transition_transaction_journal(
                    journal_path, "rolling_back_dependencies"
                )
            rollback_dependencies()
            transition_transaction_journal(
                journal_path, "dependencies_rolled_back"
            )

        current = load_transaction_journal(journal_path)["phase"]
        if current != "rolling_back_source":
            transition_transaction_journal(journal_path, "rolling_back_source")
        rollback_source()
        transition_transaction_journal(journal_path, "rolled_back")
        return "rolled_back"
    except Exception as exc:
        try:
            _record_failure(journal_path, exc)
        except Exception as journal_error:
            raise RuntimeError(
                f"Rollback failed ({type(exc).__name__}: {exc}); "
                f"the failure could not be persisted to the transaction journal "
                f"({type(journal_error).__name__}: {journal_error}). "
                f"Do not retry automatically; inspect the environment and journal: {journal_path}"
            ) from exc
        raise



def recover_transaction(
    journal_path: Path,
    rollback_dependencies: Operation,
    rollback_source: Operation,
    *,
    expected_baseline_path: Path | None = None,
) -> str:
    """Resume rollback while holding the exclusive transaction lock.

    rollback_dependencies and rollback_source may be called again after
    interruption, including when a previous invocation completed but its
    journal phase write did not. They must be idempotent and verify the intended
    restored state before returning normally.
    """
    with _transaction_lock(journal_path):
        return _recover_transaction_locked(
            journal_path,
            rollback_dependencies=rollback_dependencies,
            rollback_source=rollback_source,
            expected_baseline_path=expected_baseline_path,
        )


def run_transaction(
    journal_path: Path,
    plan: dict,
    *,
    source_update: Operation,
    dependency_install: Operation,
    verify: Operation,
    rollback_dependencies: Operation,
    rollback_source: Operation,
    rollback_artifacts: list[tuple[str, str, str]] | None = None,
    metadata: dict | None = None,
    baseline_commit: dict | None = None,
    expected_baseline_path: Path | None = None,
) -> str:
    """Execute source + dependency update under an exclusive transaction lock.

    The rollback callbacks may be invoked during automatic recovery and may be
    invoked again by a later explicit recovery after interruption. They must be
    idempotent, restore the exact transaction-recorded state, and raise if
    restoration cannot be verified. Callback return values are ignored.
    """
    with _transaction_lock(journal_path):
        return _run_transaction_locked(
            journal_path,
            plan,
            source_update=source_update,
            dependency_install=dependency_install,
            verify=verify,
            rollback_dependencies=rollback_dependencies,
            rollback_source=rollback_source,
            rollback_artifacts=rollback_artifacts,
            metadata=metadata,
            baseline_commit=baseline_commit,
            expected_baseline_path=expected_baseline_path,
        )


def _run_transaction_locked(
    journal_path: Path,
    plan: dict,
    *,
    source_update: Operation,
    dependency_install: Operation,
    verify: Operation,
    rollback_dependencies: Operation,
    rollback_source: Operation,
    rollback_artifacts: list[tuple[str, str, str]] | None = None,
    metadata: dict | None = None,
    baseline_commit: dict | None = None,
    expected_baseline_path: Path | None = None,
) -> str:
    """Execute source + dependency update while the caller holds the lock."""
    if baseline_commit is not None:
        _resolve_expected_baseline_path(baseline_commit, expected_baseline_path)
    write_transaction_journal(
        journal_path,
        plan,
        phase="prepared",
        rollback_artifacts=rollback_artifacts,
        metadata=metadata,
        baseline_commit=baseline_commit,
    )
    try:
        transition_transaction_journal(journal_path, "source_updating")
        source_update()
        transition_transaction_journal(journal_path, "source_updated")

        transition_transaction_journal(journal_path, "dependencies_installing")
        dependency_install()
        transition_transaction_journal(journal_path, "dependencies_installed")

        transition_transaction_journal(journal_path, "verifying")
        verify()
        if baseline_commit is not None:
            transition_transaction_journal(journal_path, "committing_baseline")
            _finish_baseline_commit(
                journal_path,
                load_transaction_journal(journal_path),
                expected_baseline_path,
            )
        else:
            transition_transaction_journal(journal_path, "verified")
        return "verified"
    except Exception as exc:
        try:
            _record_failure(journal_path, exc)
        except Exception as journal_error:
            raise RuntimeError(
                f"Update failed ({type(exc).__name__}: {exc}); "
                f"the recovery journal could not be updated "
                f"({type(journal_error).__name__}: {journal_error}). "
                f"Do not retry automatically; inspect the environment and journal: {journal_path}"
            ) from exc
        try:
            recovery_result = _recover_transaction_locked(
                journal_path,
                rollback_dependencies=rollback_dependencies,
                rollback_source=rollback_source,
                expected_baseline_path=expected_baseline_path,
            )
        except Exception as rollback_error:
            raise RuntimeError(
                f"Update failed ({type(exc).__name__}: {exc}); "
                f"automatic rollback also failed ({type(rollback_error).__name__}: {rollback_error}). "
                f"Recovery journal: {journal_path}"
            ) from exc
        if recovery_result == "verified":
            # The baseline may already have been atomically replaced when the
            # final journal transition failed. Recovery completes that commit;
            # report the durable outcome rather than misreporting a rollback.
            return "verified"
        raise RuntimeError(
            f"Update failed and was rolled back: {type(exc).__name__}: {exc}"
        ) from exc

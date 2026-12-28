"""Transaction orchestration and interrupted-update recovery.

Operations are injected callbacks so this module can be tested without touching
ComfyUI, Git worktrees, or a real Python environment.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from scripts.update_transaction import (
    load_transaction_journal,
    transition_transaction_journal,
    write_transaction_journal,
)


Operation = Callable[[], object]
_ROLLBACK_PHASES = {
    "rolling_back_dependencies",
    "dependencies_rolled_back",
    "rolling_back_source",
}


def _record_failure(path: Path, error: BaseException) -> None:
    """Persist both the original failure and the precise failed rollback phase."""
    payload = load_transaction_journal(path)
    current_phase = payload["phase"]
    payload["failed_phase"] = payload.get("failed_phase") or current_phase
    if current_phase in _ROLLBACK_PHASES:
        payload["rollback_failed_phase"] = current_phase
    payload["last_error"] = f"{type(error).__name__}: {error}"
    payload["phase"] = "rollback_failed"

    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    temporary.replace(path)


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


def recover_transaction(
    journal_path: Path,
    rollback_dependencies: Operation,
    rollback_source: Operation,
) -> str:
    """Resume rollback from the last durable phase recorded in the journal.

    If a process dies after a callback succeeds but before its completion phase
    is persisted, that callback can be retried and therefore must be idempotent.
    A durable completed phase is never repeated.
    """
    journal = load_transaction_journal(journal_path)
    phase = journal["phase"]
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
        _record_failure(journal_path, exc)
        raise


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
) -> str:
    """Execute source + dependency update as one journaled transaction."""
    write_transaction_journal(
        journal_path,
        plan,
        phase="prepared",
        rollback_artifacts=rollback_artifacts,
        metadata=metadata,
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
            recover_transaction(
                journal_path,
                rollback_dependencies=rollback_dependencies,
                rollback_source=rollback_source,
            )
        except Exception as rollback_error:
            raise RuntimeError(
                f"Update failed ({type(exc).__name__}: {exc}); "
                f"automatic rollback also failed ({type(rollback_error).__name__}: {rollback_error}). "
                f"Recovery journal: {journal_path}"
            ) from exc
        raise RuntimeError(
            f"Update failed and was rolled back: {type(exc).__name__}: {exc}"
        ) from exc

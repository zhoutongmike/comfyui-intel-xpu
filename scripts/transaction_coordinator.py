"""Transaction orchestration and interrupted-update recovery.

Operations are injected callbacks so this module can be tested without touching
ComfyUI, Git worktrees, or a real Python environment.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from scripts.update_transaction import (
    load_transaction_journal,
    transition_transaction_journal,
    write_transaction_journal,
)


Operation = Callable[[], object]


def _record_failure(path: Path, error: BaseException) -> None:
    try:
        payload = load_transaction_journal(path)
        payload["failed_phase"] = payload.get("failed_phase") or payload.get("phase")
        payload["last_error"] = f"{type(error).__name__}: {error}"
        # A failed rollback remains recoverable on the next invocation.
        payload["phase"] = "rollback_failed"
        temporary = path.with_name(path.name + ".tmp")
        import json
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        temporary.replace(path)
    except Exception:
        # Preserve the original failure; the journal may itself be inaccessible.
        pass


def recover_transaction(
    journal_path: Path,
    rollback_dependencies: Operation,
    rollback_source: Operation,
) -> str:
    """Resume rollback for any non-terminal transaction.

    Rollback callbacks must be idempotent. Dependency rollback is always
    attempted before source rollback when dependency mutation may have begun.
    """
    journal = load_transaction_journal(journal_path)
    phase = journal["phase"]
    failed_phase = journal.get("failed_phase")
    if phase == "verified":
        return "verified"
    if phase == "rolled_back":
        return "rolled_back"

    effective_phase = failed_phase if phase == "rollback_failed" else phase
    if effective_phase == "prepared":
        transition_transaction_journal(journal_path, "rolled_back")
        return "rolled_back"

    dependency_may_have_changed = effective_phase in {
        "dependencies_installing",
        "dependencies_installed",
        "verifying",
        "rolling_back_dependencies",
        "dependencies_rolled_back",
    }

    try:
        if dependency_may_have_changed:
            current = load_transaction_journal(journal_path)["phase"]
            if current not in {"rolling_back_dependencies", "dependencies_rolled_back"}:
                transition_transaction_journal(
                    journal_path, "rolling_back_dependencies"
                )
            if load_transaction_journal(journal_path)["phase"] != "dependencies_rolled_back":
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
        _record_failure(journal_path, exc)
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

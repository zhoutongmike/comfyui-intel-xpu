"""Pure planning and journaling helpers for a transactional ComfyUI update.

This module deliberately does not execute pip, modify the Git worktree, or
install/uninstall distributions. The updater will orchestrate those operations
only after staging and rollback artifacts have been verified.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from email.parser import Parser
from pathlib import Path
from urllib.parse import unquote, urlparse
from zipfile import BadZipFile, ZipFile

from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.version import InvalidVersion, Version
from pip._vendor.packaging.utils import canonicalize_name

from scripts.installed_artifacts import collect_installed_artifacts


JOURNAL_SCHEMA_VERSION = 2
TRANSACTION_PHASES = {
    "prepared",
    "source_updating",
    "source_updated",
    "dependencies_installing",
    "dependencies_installed",
    "verifying",
    "committing_baseline",
    "verified",
    "rolling_back_dependencies",
    "dependencies_rolled_back",
    "rolling_back_source",
    "rolled_back",
    "rollback_failed",
}

TRANSACTION_TRANSITIONS = {
    "prepared": {"source_updating", "rolled_back", "rollback_failed"},
    "source_updating": {"source_updated", "rolling_back_source", "rollback_failed"},
    "source_updated": {"dependencies_installing", "rolling_back_source", "rollback_failed"},
    "dependencies_installing": {"dependencies_installed", "rolling_back_dependencies", "rollback_failed"},
    "dependencies_installed": {"verifying", "rolling_back_dependencies", "rollback_failed"},
    "verifying": {"committing_baseline", "verified", "rolling_back_dependencies", "rollback_failed"},
    "committing_baseline": {"verified", "rollback_failed"},
    "rolling_back_dependencies": {"dependencies_rolled_back", "rollback_failed"},
    "dependencies_rolled_back": {"rolling_back_source", "rollback_failed"},
    "rolling_back_source": {"rolled_back", "rollback_failed"},
    "rollback_failed": {"rolling_back_dependencies", "rolling_back_source", "committing_baseline", "verified", "rolled_back"},
    "verified": set(),
    "rolled_back": set(),
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) is not None


def _artifact_filename(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http", "file"}:
        raise RuntimeError(f"Unsupported package artifact URL scheme: {parsed.scheme!r}")
    filename = Path(unquote(parsed.path)).name
    if not filename or filename in {".", ".."} or "\\" in filename or "/" in filename:
        raise RuntimeError(f"Package artifact URL has an unsafe filename: {url}")
    return filename


def build_transaction_plan(
    pip_report: dict,
    installed_versions: dict[str, str],
    installed_artifact_hashes: dict[str, str] | None = None,
) -> dict:
    """Turn pip's --report output into an explicit install/rollback plan.

    installed_artifact_hashes maps installed distribution names to the SHA256
    recorded in their direct_url.json archive_info. A missing hash is retained
    as an explicit rollback blocker; version equality alone is not exact recovery.
    """
    report_items = pip_report.get("install")
    if not isinstance(report_items, list):
        raise RuntimeError("pip install report has no valid 'install' list.")

    installed = {
        canonicalize_name(name): version
        for name, version in installed_versions.items()
    }
    original_hashes: dict[str, str] = {}
    for name, digest in (installed_artifact_hashes or {}).items():
        normalized = canonicalize_name(name)
        if not _valid_sha256(digest):
            raise RuntimeError(f"Invalid original artifact SHA256 for {name}.")
        original_hashes[normalized] = digest.lower()

    planned: list[dict] = []
    seen: set[str] = set()

    for item in report_items:
        if not isinstance(item, dict):
            raise RuntimeError("Invalid package entry in pip install report.")
        metadata = item.get("metadata")
        download_info = item.get("download_info")
        if not isinstance(metadata, dict) or not isinstance(download_info, dict):
            raise RuntimeError("pip report entry is missing package metadata or download info.")

        name = metadata.get("name")
        version = metadata.get("version")
        url = download_info.get("url")
        archive_info = download_info.get("archive_info")
        hashes = archive_info.get("hashes") if isinstance(archive_info, dict) else None
        digest = hashes.get("sha256") if isinstance(hashes, dict) else None

        if not all(isinstance(value, str) and value for value in (name, version, url)):
            raise RuntimeError("pip report entry has incomplete package identity or URL.")
        if not _valid_sha256(digest):
            raise RuntimeError(
                f"pip report does not provide a valid SHA256 for {name}=={version}."
            )

        normalized = canonicalize_name(name)
        if normalized in seen:
            raise RuntimeError(f"Duplicate package in pip install report: {name}")
        seen.add(normalized)

        previous_version = installed.get(normalized)
        planned.append(
            {
                "name": normalized,
                "version": version,
                "previous_version": previous_version,
                "previous_artifact_sha256": (
                    original_hashes.get(normalized) if previous_version is not None else None
                ),
                "artifact_url": url,
                "artifact_filename": _artifact_filename(url),
                "artifact_sha256": digest.lower(),
            }
        )

    planned.sort(key=lambda item: item["name"])
    rollback_requirements = [
        f"{item['name']}=={item['previous_version']}"
        for item in planned
        if item["previous_version"] is not None
    ]
    rollback_blockers = [
        item["name"]
        for item in planned
        if item["previous_version"] is not None
        and item["previous_artifact_sha256"] is None
    ]
    newly_introduced = [
        item["name"]
        for item in planned
        if item["previous_version"] is None
    ]

    return {
        "schema_version": JOURNAL_SCHEMA_VERSION,
        "install": planned,
        "rollback_requirements": sorted(rollback_requirements),
        "rollback_blockers": sorted(rollback_blockers),
        "newly_introduced": sorted(newly_introduced),
    }


def build_transaction_plan_from_environment(
    pip_report: dict,
    distributions=None,
    managed_baseline: dict[str, dict] | None = None,
) -> dict:
    """Collect the current environment and build a provenance-aware plan.

    This is the runtime entry point for the updater. The collector is read-only;
    all installation and rollback decisions remain the caller's responsibility.
    """
    snapshot = collect_installed_artifacts(
        distributions=distributions,
        managed_baseline=managed_baseline,
    )
    plan = build_transaction_plan(
        pip_report,
        snapshot["installed_versions"],
        snapshot["installed_artifact_hashes"],
    )
    plan["installed_versions"] = snapshot["installed_versions"]
    plan["installed_provenance_schema_version"] = snapshot["schema_version"]
    plan["installed_provenance"] = snapshot["provenance"]
    return plan


def verify_install_artifacts(plan: dict, artifact_dir: Path) -> list[tuple[str, str]]:
    """Verify target artifact hash and wheel metadata against pip's report."""
    verified: list[tuple[str, str]] = []
    for item in plan.get("install", []):
        filename = item["artifact_filename"]
        if Path(filename).name != filename or "\\" in filename:
            raise RuntimeError(f"Unsafe target artifact filename: {filename}")
        path = artifact_dir / filename
        if not path.is_file():
            raise RuntimeError(f"Required target package artifact is missing: {path}")
        actual = _sha256_file(path)
        expected = item["artifact_sha256"]
        if actual != expected:
            raise RuntimeError(
                f"SHA256 mismatch for {item['name']}=={item['version']}: "
                f"expected {expected}, found {actual}"
            )
        wheel_name, wheel_version = _wheel_identity(path)
        if wheel_name != item["name"] or wheel_version != item["version"]:
            raise RuntimeError(
                f"Wheel metadata mismatch for {item['name']}=={item['version']}: "
                f"found {wheel_name}=={wheel_version}"
            )
        verified.append((item["name"], actual))
    return verified


def _wheel_identity(path: Path) -> tuple[str, str]:
    try:
        with ZipFile(path) as archive:
            metadata_files = [
                name for name in archive.namelist()
                if name.endswith(".dist-info/METADATA")
            ]
            if len(metadata_files) != 1:
                raise RuntimeError(f"Wheel has an invalid METADATA layout: {path.name}")
            metadata = Parser().parsestr(
                archive.read(metadata_files[0]).decode("utf-8")
            )
    except (OSError, BadZipFile, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Cannot inspect wheel: {path}") from exc

    name = metadata.get("Name")
    version = metadata.get("Version")
    if not name or not version:
        raise RuntimeError(f"Wheel has incomplete package metadata: {path.name}")
    return canonicalize_name(name), version


def verify_rollback_artifacts(
    rollback_requirements: list[str],
    artifact_dir: Path,
    expected_sha256: dict[str, str],
) -> list[tuple[str, str, str]]:
    """Require rollback wheels to match both installed identity and original hash.

    Returns (normalized package name, wheel filename, SHA256). A same-version
    wheel with a different or unknown hash is not accepted as exact recovery.
    """
    expected: dict[str, str] = {}
    for raw_requirement in rollback_requirements:
        try:
            requirement = Requirement(raw_requirement)
        except Exception as exc:
            raise RuntimeError(f"Invalid rollback requirement: {raw_requirement}") from exc
        if requirement.extras or requirement.marker or requirement.url:
            raise RuntimeError(f"Rollback requirement must be a plain exact pin: {raw_requirement}")
        specifiers = list(requirement.specifier)
        if len(specifiers) != 1 or specifiers[0].operator != "==" or "*" in specifiers[0].version:
            raise RuntimeError(f"Rollback requirement must use an exact version: {raw_requirement}")
        name = canonicalize_name(requirement.name)
        if name in expected:
            raise RuntimeError(f"Duplicate rollback requirement: {name}")
        expected[name] = specifiers[0].version

    if not expected:
        return []

    normalized_hashes = {
        canonicalize_name(name): digest
        for name, digest in expected_sha256.items()
    }
    missing_hashes = sorted(
        name for name in expected
        if not _valid_sha256(normalized_hashes.get(name))
    )
    if missing_hashes:
        raise RuntimeError(
            "Exact rollback is unavailable because original SHA256 is missing for: "
            + ", ".join(missing_hashes)
        )

    if not artifact_dir.is_dir():
        raise RuntimeError(f"Rollback artifact directory is missing: {artifact_dir}")

    found: dict[str, tuple[str, str]] = {}
    for wheel_path in artifact_dir.glob("*.whl"):
        name, version = _wheel_identity(wheel_path)
        if name not in expected or version != expected[name]:
            continue
        actual = _sha256_file(wheel_path)
        if actual != normalized_hashes[name].lower():
            continue
        if name in found:
            raise RuntimeError(f"Multiple exact rollback wheels match {name}=={version}.")
        found[name] = (wheel_path.name, actual)

    missing = sorted(set(expected) - set(found))
    if missing:
        raise RuntimeError(
            "Missing exact rollback wheel(s) matching the original SHA256: "
            + ", ".join(f"{name}=={expected[name]}" for name in missing)
        )

    return [
        (name, found[name][0], found[name][1])
        for name in sorted(found)
    ]


def _fsync_parent_directory(directory: Path) -> None:
    """Persist a directory entry where the platform exposes directory fsync.

    Windows does not expose a portable directory-fsync operation through the
    Python standard library. The journal file itself is still flushed before
    replacement; POSIX platforms additionally flush the containing directory.
    """
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_journal_payload(
    path: Path,
    payload: dict,
    *,
    create_only: bool = False,
) -> None:
    """Durably stage JSON, then atomically publish it in the same directory."""
    import tempfile

    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        try:
            stream = os.fdopen(descriptor, "wb")
        except BaseException:
            # fdopen() may fail before ownership of the descriptor is
            # transferred. Close it here; if fdopen() already closed it,
            # ignore the resulting EBADF and preserve the original error.
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise

        with stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())

        if create_only:
            # Hard-link publication is atomic and, unlike replace(), never
            # overwrites a journal created by another process.
            os.link(temporary, path)
            temporary.unlink()
        else:
            os.replace(temporary, path)

        _fsync_parent_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def write_transaction_journal(
    path: Path,
    plan: dict,
    phase: str = "prepared",
    rollback_artifacts: list[tuple[str, str, str]] | None = None,
    metadata: dict | None = None,
    baseline_commit: dict | None = None,
) -> None:
    """Atomically persist the plan, recovery metadata, and current phase."""
    if phase not in TRANSACTION_PHASES:
        raise RuntimeError(f"Invalid transaction phase: {phase}")
    if metadata is not None and not isinstance(metadata, dict):
        raise RuntimeError("Transaction metadata must be an object.")

    payload = dict(plan)
    payload["phase"] = phase
    payload["schema_version"] = JOURNAL_SCHEMA_VERSION
    payload["metadata"] = dict(metadata or {})
    if baseline_commit is not None:
        payload["baseline_commit"] = baseline_commit
    payload["rollback_artifacts"] = [
        {
            "name": name,
            "filename": filename,
            "sha256": digest,
            "matches_original": True,
        }
        for name, filename, digest in (rollback_artifacts or [])
    ]

    # Validate the complete candidate before publishing the initial record.
    _validate_transaction_journal_payload(payload)

    # Publish the complete initial journal atomically without replacing an
    # existing transaction record.
    try:
        _write_journal_payload(path, payload, create_only=True)
    except FileExistsError as exc:
        raise RuntimeError(
            f"Transaction journal already exists; refusing to overwrite it: {path}"
        ) from exc


_JOURNAL_MUTABLE_FIELDS = {
    # Recovery evidence may be attached without changing the transaction plan.
    "failed_phase",
    "rollback_failed_phase",
    "last_error",
}


def transition_transaction_journal(
    path: Path,
    phase: str,
    updates: dict | None = None,
) -> dict:
    """Persist a validated phase transition or same-phase recovery update."""
    if phase not in TRANSACTION_PHASES:
        raise RuntimeError(f"Invalid transaction phase: {phase}")
    payload = load_transaction_journal(path)
    current = payload["phase"]
    # Same-phase updates are needed to durably attach recovery evidence before
    # invoking rollback callbacks. They do not advance the state machine.
    if phase == "verified" and current == "verifying" and payload.get("baseline_commit") is not None:
        raise RuntimeError("A transaction with a baseline commit must pass through committing_baseline.")
    if phase == "verified" and current == "rollback_failed":
        if payload.get("failed_phase") != "committing_baseline":
            raise RuntimeError("Only a completed baseline commit may recover directly to verified.")
    if phase != current and phase not in TRANSACTION_TRANSITIONS[current]:
        raise RuntimeError(
            f"Invalid transaction phase transition: {current} -> {phase}"
        )
    if updates is not None:
        if not isinstance(updates, dict):
            raise RuntimeError("Transaction journal updates must be an object.")
        forbidden = sorted(set(updates) - _JOURNAL_MUTABLE_FIELDS)
        if forbidden:
            raise RuntimeError(
                "Transaction journal updates contain immutable or unsupported "
                f"fields: {', '.join(forbidden)}"
            )
        payload.update(updates)
    payload["phase"] = phase
    # Validate the complete candidate before touching the durable journal.
    _validate_transaction_journal_payload(payload)
    _write_journal_payload(path, payload)
    return payload


def _validate_journal_string_list(
    value: object,
    field: str,
    *,
    normalize_names: bool = False,
) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item for item in value
    ):
        raise RuntimeError(f"Transaction journal has an invalid {field} list.")
    normalized = [
        canonicalize_name(item) if normalize_names else item
        for item in value
    ]
    if any(not item.strip() for item in normalized):
        raise RuntimeError(f"Transaction journal has an empty entry in {field}.")
    if len(normalized) != len(set(normalized)):
        raise RuntimeError(f"Transaction journal has duplicate entries in {field}.")
    if normalize_names and normalized != value:
        raise RuntimeError(f"Transaction journal {field} names are not canonical.")
    return normalized


def _validate_journal_version(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"Transaction journal has an invalid {field}.")
    try:
        Version(value)
    except InvalidVersion as exc:
        raise RuntimeError(f"Transaction journal has an invalid {field}.") from exc
    return value


def _validate_journal_baseline_path(value: object) -> Path:
    """Reject relative or traversing baseline paths stored in a transaction journal."""
    if not isinstance(value, str) or not value or "\\0" in value:
        raise RuntimeError("Transaction journal has an invalid baseline path.")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise RuntimeError(
            "Transaction journal baseline path must be absolute and cannot contain '..'."
        )
    try:
        path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError("Transaction journal has an invalid baseline path.") from exc
    return path


def _validate_journal_install_entries(payload: dict) -> dict[str, dict]:
    entries = payload.get("install")
    if not isinstance(entries, list):
        raise RuntimeError("Transaction journal has no valid install plan.")

    by_name: dict[str, dict] = {}
    required_fields = {
        "name",
        "version",
        "previous_version",
        "previous_artifact_sha256",
        "artifact_url",
        "artifact_filename",
        "artifact_sha256",
    }
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or not required_fields.issubset(entry):
            raise RuntimeError(
                f"Transaction journal install entry {index} is incomplete."
            )
        name = entry["name"]
        if not isinstance(name, str) or not name or canonicalize_name(name) != name:
            raise RuntimeError(
                f"Transaction journal install entry {index} has a non-canonical name."
            )
        if name in by_name:
            raise RuntimeError(f"Transaction journal has duplicate install package: {name}")
        _validate_journal_version(entry["version"], f"install version for {name}")

        previous_version = entry["previous_version"]
        previous_digest = entry["previous_artifact_sha256"]
        if previous_version is None:
            if previous_digest is not None:
                raise RuntimeError(
                    f"New package {name} unexpectedly has an original artifact hash."
                )
        else:
            _validate_journal_version(previous_version, f"previous version for {name}")
            if previous_digest is not None and not _valid_sha256(previous_digest):
                raise RuntimeError(
                    f"Transaction journal has an invalid original artifact hash for {name}."
                )

        url = entry["artifact_url"]
        if not isinstance(url, str) or not url:
            raise RuntimeError(f"Transaction journal has an invalid artifact URL for {name}.")
        filename = entry["artifact_filename"]
        try:
            expected_filename = _artifact_filename(url)
        except RuntimeError as exc:
            raise RuntimeError(
                f"Transaction journal has an invalid artifact URL for {name}."
            ) from exc
        if (
            not isinstance(filename, str)
            or filename != expected_filename
            or Path(filename).name != filename
            or any(character in filename for character in (":", "\\", "/", "\\0"))
        ):
            raise RuntimeError(
                f"Transaction journal artifact filename does not match URL for {name}."
            )
        if not _valid_sha256(entry["artifact_sha256"]):
            raise RuntimeError(f"Transaction journal has an invalid artifact hash for {name}.")
        by_name[name] = entry
    return by_name


def _validate_journal_rollback_artifacts(
    records: object,
    install_by_name: dict[str, dict],
    rollback_versions: dict[str, str],
) -> None:
    if not isinstance(records, list):
        raise RuntimeError("Transaction journal has invalid rollback artifact records.")
    seen: set[str] = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise RuntimeError(
                f"Transaction journal rollback artifact {index} is not an object."
            )
        name = record.get("name")
        filename = record.get("filename")
        digest = record.get("sha256")
        if (
            not isinstance(name, str)
            or canonicalize_name(name) != name
            or name in seen
            or not isinstance(filename, str)
            or not filename
            or Path(filename).name != filename
            or "\\" in filename
            or not _valid_sha256(digest)
            or record.get("matches_original") is not True
        ):
            raise RuntimeError(
                f"Transaction journal has an invalid rollback artifact record at index {index}."
            )
        seen.add(name)
        install_entry = install_by_name.get(name)
        if (
            install_entry is None
            or name not in rollback_versions
            or install_entry["previous_version"] != rollback_versions[name]
            or install_entry["previous_artifact_sha256"] is None
            or install_entry["previous_artifact_sha256"].lower() != digest.lower()
        ):
            raise RuntimeError(
                f"Rollback artifact record for {name} does not match the original install plan."
            )


def load_transaction_journal(path: Path) -> dict:
    """Load and semantically validate a transaction journal before recovery."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read transaction journal: {path}") from exc

    return _validate_transaction_journal_payload(payload)



def _validate_transaction_journal_payload(payload: object) -> dict:
    """Validate a complete in-memory journal payload before it is persisted."""
    if (
        not isinstance(payload, dict)
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != JOURNAL_SCHEMA_VERSION
    ):
        raise RuntimeError("Unsupported or invalid transaction journal schema.")

    phase = payload.get("phase")
    if not isinstance(phase, str) or phase not in TRANSACTION_PHASES:
        raise RuntimeError("Transaction journal has an invalid phase.")

    install_by_name = _validate_journal_install_entries(payload)

    rollback_raw = payload.get("rollback_requirements")
    if not isinstance(rollback_raw, list):
        raise RuntimeError("Transaction journal has no valid rollback requirements.")
    rollback_versions: dict[str, str] = {}
    for raw in rollback_raw:
        if not isinstance(raw, str):
            raise RuntimeError("Transaction journal has an invalid rollback requirement.")
        try:
            requirement = Requirement(raw)
        except Exception as exc:
            raise RuntimeError(
                f"Transaction journal has an invalid rollback requirement: {raw!r}"
            ) from exc
        specifiers = list(requirement.specifier)
        if (
            requirement.extras
            or requirement.marker
            or requirement.url
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or "*" in specifiers[0].version
        ):
            raise RuntimeError(
                f"Transaction journal rollback requirement is not an exact pin: {raw!r}"
            )
        name = canonicalize_name(requirement.name)
        version = specifiers[0].version
        _validate_journal_version(version, f"rollback version for {name}")
        if name in rollback_versions or raw != f"{name}=={version}":
            raise RuntimeError(
                f"Transaction journal has a duplicate or non-canonical rollback pin: {raw!r}"
            )
        rollback_versions[name] = version

    expected_rollback = {
        name: entry["previous_version"]
        for name, entry in install_by_name.items()
        if entry["previous_version"] is not None
    }
    if rollback_versions != expected_rollback:
        raise RuntimeError(
            "Transaction journal rollback requirements do not match previous install versions."
        )

    blockers = _validate_journal_string_list(
        payload.get("rollback_blockers"), "rollback blockers", normalize_names=True
    )
    expected_blockers = sorted(
        name for name, entry in install_by_name.items()
        if entry["previous_version"] is not None
        and entry["previous_artifact_sha256"] is None
    )
    if blockers != expected_blockers:
        raise RuntimeError(
            "Transaction journal rollback blockers do not match original artifact provenance."
        )

    newly_introduced = _validate_journal_string_list(
        payload.get("newly_introduced"), "newly introduced packages", normalize_names=True
    )
    expected_new = sorted(
        name for name, entry in install_by_name.items()
        if entry["previous_version"] is None
    )
    if newly_introduced != expected_new:
        raise RuntimeError(
            "Transaction journal newly introduced packages do not match the install plan."
        )

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        raise RuntimeError("Transaction journal has invalid metadata.")

    baseline_commit = payload.get("baseline_commit")
    if baseline_commit is not None:
        if not isinstance(baseline_commit, dict):
            raise RuntimeError("Transaction journal has invalid baseline_commit.")
        required = {"path", "old_payload", "old_sha256", "new_payload", "new_sha256"}
        if set(baseline_commit) != required:
            raise RuntimeError("Transaction journal baseline_commit is incomplete.")
        baseline_path = _validate_journal_baseline_path(baseline_commit["path"])
        old_payload = baseline_commit["old_payload"]
        old_digest = baseline_commit["old_sha256"]
        new_payload = baseline_commit["new_payload"]
        new_digest = baseline_commit["new_sha256"]
        from scripts.managed_baseline import (
            managed_baseline_digest,
            validate_managed_artifact_baseline,
        )
        normalized_new = validate_managed_artifact_baseline(new_payload)
        if normalized_new != new_payload or managed_baseline_digest(new_payload) != new_digest:
            raise RuntimeError("Transaction journal candidate baseline digest is invalid.")
        if old_payload is None:
            if old_digest is not None:
                raise RuntimeError("Transaction journal has an invalid previous baseline digest.")
        else:
            normalized_old = validate_managed_artifact_baseline(old_payload)
            if normalized_old != old_payload or managed_baseline_digest(old_payload) != old_digest:
                raise RuntimeError("Transaction journal previous baseline digest is invalid.")
    elif phase == "committing_baseline":
        raise RuntimeError("Baseline commit phase has no recovery payload.")

    rollback_artifacts = payload.get("rollback_artifacts")
    _validate_journal_rollback_artifacts(
        rollback_artifacts, install_by_name, rollback_versions
    )
    expected_rollback_artifact_names = {
        name for name, entry in install_by_name.items()
        if entry["previous_version"] is not None
        and entry["previous_artifact_sha256"] is not None
    }
    actual_rollback_artifact_names = {
        record["name"] for record in rollback_artifacts
    }
    if actual_rollback_artifact_names != expected_rollback_artifact_names:
        raise RuntimeError(
            "Transaction journal rollback artifacts do not cover every package "
            "with verified original provenance."
        )

    failed_phase = payload.get("failed_phase")
    allowed_failed_phases = TRANSACTION_PHASES - {
        "verified", "rolled_back", "rollback_failed"
    }
    if failed_phase is not None and (
        not isinstance(failed_phase, str) or failed_phase not in allowed_failed_phases
    ):
        raise RuntimeError("Transaction journal has an invalid failed_phase.")
    rollback_failed_phase = payload.get("rollback_failed_phase")
    if rollback_failed_phase is not None and (
        not isinstance(rollback_failed_phase, str)
        or rollback_failed_phase not in {
            "rolling_back_dependencies", "dependencies_rolled_back",
            "rolling_back_source",
        }
    ):
        raise RuntimeError("Transaction journal has an invalid rollback_failed_phase.")
    if "last_error" in payload and not isinstance(payload["last_error"], str):
        raise RuntimeError("Transaction journal has an invalid last_error.")
    if phase == "rollback_failed" and not failed_phase:
        raise RuntimeError("Failed transaction journal has no original failed_phase.")
    if phase != "rollback_failed" and rollback_failed_phase is not None and not failed_phase:
        raise RuntimeError("Rollback failure evidence has no original failed_phase.")

    return payload




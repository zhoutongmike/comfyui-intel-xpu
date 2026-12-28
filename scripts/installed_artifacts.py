"""Collect pip's recorded provenance for installed distributions.

The collector is read-only. It does not inspect or modify installed package files,
run pip, or claim that direct_url.json is a cryptographic attestation of the
installed contents. It extracts the source archive SHA256 recorded by pip when
that information is available.
"""

from __future__ import annotations

import json
import re
from importlib import metadata
from typing import Iterable

from pip._vendor.packaging.utils import canonicalize_name


PROVENANCE_SCHEMA_VERSION = 1
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


def _recorded_archive_sha256(direct_url_text: str | None) -> tuple[str | None, str]:
    """Return (sha256, status) from pip's direct_url.json text."""
    if not direct_url_text:
        return None, "missing_direct_url"

    try:
        payload = json.loads(direct_url_text)
    except (TypeError, json.JSONDecodeError):
        return None, "invalid_direct_url"

    if not isinstance(payload, dict):
        return None, "invalid_direct_url"

    archive_info = payload.get("archive_info")
    if not isinstance(archive_info, dict):
        return None, "missing_archive_info"

    candidates: list[str] = []
    hashes = archive_info.get("hashes")
    if isinstance(hashes, dict) and "sha256" in hashes:
        value = hashes.get("sha256")
        if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
            return None, "invalid_archive_hash"
        candidates.append(value.lower())

    legacy_hash = archive_info.get("hash")
    if legacy_hash is not None:
        if not isinstance(legacy_hash, str) or not legacy_hash.startswith("sha256="):
            return None, "unsupported_archive_hash"
        value = legacy_hash[len("sha256="):]
        if not _SHA256_RE.fullmatch(value):
            return None, "invalid_archive_hash"
        candidates.append(value.lower())

    if not candidates:
        return None, "missing_archive_hash"
    if len(set(candidates)) != 1:
        return None, "conflicting_archive_hashes"
    return candidates[0], "archive_sha256_recorded"


def collect_installed_artifacts(
    distributions: Iterable[metadata.Distribution] | None = None,
) -> dict:
    """Collect installed versions and pip-recorded original archive hashes.

    The returned maps are keyed by PEP 503 canonical distribution names and can
    be passed directly to build_transaction_plan(). Missing/invalid provenance
    is represented explicitly; callers must block exact rollback for packages
    whose original archive SHA256 is unavailable.
    """
    source = metadata.distributions() if distributions is None else distributions

    installed_versions: dict[str, str] = {}
    installed_hashes: dict[str, str] = {}
    provenance: dict[str, dict] = {}

    for dist in source:
        raw_name = dist.metadata.get("Name")
        if not raw_name:
            raise RuntimeError("An installed distribution has no Name metadata.")

        name = canonicalize_name(raw_name)
        version = dist.version
        if not isinstance(version, str) or not version:
            raise RuntimeError(f"Installed distribution {raw_name} has no valid version.")
        if name in installed_versions:
            raise RuntimeError(f"Duplicate installed distribution metadata: {name}")

        try:
            direct_url_text = dist.read_text("direct_url.json")
        except (OSError, UnicodeError):
            direct_url_text = None
            archive_hash, status = None, "unreadable_direct_url"
        else:
            archive_hash, status = _recorded_archive_sha256(direct_url_text)

        installed_versions[name] = version
        if archive_hash is not None:
            installed_hashes[name] = archive_hash

        provenance[name] = {
            "version": version,
            "status": status,
            "archive_sha256": archive_hash,
        }

    return {
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "installed_versions": dict(sorted(installed_versions.items())),
        "installed_artifact_hashes": dict(sorted(installed_hashes.items())),
        "provenance": dict(sorted(provenance.items())),
    }

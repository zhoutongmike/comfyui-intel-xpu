"""Collect pip-recorded and tool-managed provenance for installed distributions.

The collector is read-only. It does not inspect or modify installed package files,
run pip, or claim that provenance metadata is a cryptographic attestation of the
installed contents. It accepts either pip's recorded source archive SHA256 or a
matching artifact baseline written by this updater after a verified installation.
"""

from __future__ import annotations

import json
import re
from importlib import metadata
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from pip._vendor.packaging.utils import canonicalize_name


PROVENANCE_SCHEMA_VERSION = 1
MANAGED_BASELINE_SCHEMA_VERSION = 1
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


def load_managed_artifact_baseline(path: Path) -> dict[str, dict]:
    """Load and strictly validate a baseline created by the updater.

    The baseline is evidence of which wheel this updater previously verified and
    installed. It is not an independent attestation of the current installed
    files; callers must only use a baseline maintained by this updater.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read managed artifact baseline: {path}") from exc

    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int:
        raise RuntimeError("Managed artifact baseline has an invalid schema.")
    if payload["schema_version"] != MANAGED_BASELINE_SCHEMA_VERSION:
        raise RuntimeError("Unsupported managed artifact baseline schema version.")

    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, list):
        raise RuntimeError("Managed artifact baseline has no valid artifacts list.")

    result: dict[str, dict] = {}
    for index, item in enumerate(artifacts):
        if not isinstance(item, dict):
            raise RuntimeError(f"Managed artifact baseline entry {index} is invalid.")

        raw_name = item.get("name")
        version = item.get("version")
        filename = item.get("filename")
        url = item.get("url")
        digest = item.get("sha256")
        if not all(isinstance(value, str) and value for value in
                   (raw_name, version, filename, url)):
            raise RuntimeError(f"Managed artifact baseline entry {index} is incomplete.")

        name = canonicalize_name(raw_name)
        if name in result:
            raise RuntimeError(f"Duplicate managed artifact baseline entry: {name}")
        if not _SHA256_RE.fullmatch(digest or ""):
            raise RuntimeError(f"Managed artifact baseline has invalid SHA256 for {name}.")
        if Path(filename).name != filename or "\\" in filename or filename in {".", ".."}:
            raise RuntimeError(f"Managed artifact baseline has unsafe filename for {name}.")

        parsed = urlparse(url)
        if parsed.scheme not in {"https", "http", "file"}:
            raise RuntimeError(f"Managed artifact baseline has unsupported URL for {name}.")
        if Path(parsed.path).name != filename:
            raise RuntimeError(f"Managed artifact baseline filename does not match URL for {name}.")

        result[name] = {
            "version": version,
            "filename": filename,
            "url": url,
            "sha256": digest.lower(),
        }

    return result


def collect_installed_artifacts(
    distributions: Iterable[metadata.Distribution] | None = None,
    managed_baseline: dict[str, dict] | None = None,
) -> dict:
    """Collect installed versions and exact artifact provenance.

    pip's current direct_url.json record takes precedence. When it has no archive
    hash because the package came from a normal index install, a matching,
    updater-managed baseline may supply the previously verified wheel hash.
    Invalid or contradictory direct_url metadata never falls back to a baseline.
    """
    source = metadata.distributions() if distributions is None else distributions
    baseline: dict[str, dict] = {}
    for raw_name, record in (managed_baseline or {}).items():
        name = canonicalize_name(raw_name)
        if name in baseline or not isinstance(record, dict):
            raise RuntimeError(f"Invalid or duplicate managed artifact baseline entry: {name}")
        version = record.get("version")
        digest = record.get("sha256")
        filename = record.get("filename")
        url = record.get("url")
        if not isinstance(version, str) or not version:
            raise RuntimeError(f"Managed artifact baseline has invalid version for {name}.")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise RuntimeError(f"Managed artifact baseline has invalid SHA256 for {name}.")
        if not isinstance(filename, str) or not filename or Path(filename).name != filename:
            raise RuntimeError(f"Managed artifact baseline has invalid filename for {name}.")
        if not isinstance(url, str) or urlparse(url).scheme not in {"https", "http", "file"}:
            raise RuntimeError(f"Managed artifact baseline has invalid URL for {name}.")
        baseline[name] = {
            "version": version,
            "sha256": digest.lower(),
            "filename": filename,
            "url": url,
        }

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

        source_kind = "recorded_original" if archive_hash is not None else None
        if archive_hash is None and status == "missing_direct_url" and name in baseline:
            managed = baseline[name]
            if managed["version"] == version:
                archive_hash = managed["sha256"]
                status = "managed_baseline_recorded"
                source_kind = "managed_baseline"
            else:
                status = "managed_baseline_version_mismatch"

        installed_versions[name] = version
        if archive_hash is not None:
            installed_hashes[name] = archive_hash

        provenance[name] = {
            "version": version,
            "status": status,
            "source": source_kind,
            "archive_sha256": archive_hash,
        }

    return {
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "installed_versions": dict(sorted(installed_versions.items())),
        "installed_artifact_hashes": dict(sorted(installed_hashes.items())),
        "provenance": dict(sorted(provenance.items())),
    }

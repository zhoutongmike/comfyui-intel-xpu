"""Atomic persistence for updater-managed wheel provenance baselines.

The baseline is trusted local application state, not an anti-tamper attestation.
Only callers that have verified and installed the referenced wheel artifacts
should build and publish a new baseline.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.packaging.version import InvalidVersion, Version


MANAGED_BASELINE_SCHEMA_VERSION = 1
MANAGED_BASELINE_ID = "comfyui-intel-xpu"
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


def _canonical_bytes(payload: dict) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def managed_baseline_digest(payload: dict) -> str:
    """Hash the semantic JSON payload, independent of whitespace formatting."""
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _safe_artifact_url(url: str, filename: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http", "file"}:
        raise RuntimeError("Managed artifact URL must use https, http, or file.")
    if parts.username is not None or parts.password is not None:
        raise RuntimeError("Managed artifact URL must not contain credentials.")
    if parts.scheme in {"http", "https"}:
        # Query strings and fragments may contain temporary credentials or tokens.
        safe = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    else:
        # A local source path can expose a Windows username or private directory.
        # The verified wheel identity and digest are what rollback needs to retain.
        safe = urlunsplit(("file", "", "/" + filename, "", ""))
    if unquote(urlsplit(safe).path).rsplit("/", 1)[-1] != filename:
        raise RuntimeError("Managed artifact filename does not match its source URL.")
    return safe


def validate_managed_artifact_baseline(payload: object) -> dict:
    """Validate and return a normalized baseline payload."""
    if not isinstance(payload, dict):
        raise RuntimeError("Managed artifact baseline must be an object.")
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != MANAGED_BASELINE_SCHEMA_VERSION:
        raise RuntimeError("Unsupported managed artifact baseline schema version.")
    if payload.get("bundle_id") != MANAGED_BASELINE_ID:
        raise RuntimeError("Managed artifact baseline has an unexpected bundle_id.")
    bundle_version = payload.get("bundle_version")
    if not isinstance(bundle_version, str) or not bundle_version:
        raise RuntimeError("Managed artifact baseline has an invalid bundle_version.")
    try:
        Version(bundle_version)
    except InvalidVersion as exc:
        raise RuntimeError("Managed artifact baseline has an invalid bundle_version.") from exc

    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, list):
        raise RuntimeError("Managed artifact baseline has no valid artifacts list.")
    normalized = []
    seen = set()
    for index, item in enumerate(artifacts):
        if not isinstance(item, dict):
            raise RuntimeError(f"Managed artifact baseline entry {index} is invalid.")
        name, version = item.get("name"), item.get("version")
        filename, url, digest = item.get("filename"), item.get("url"), item.get("sha256")
        if not all(isinstance(v, str) and v for v in (name, version, filename, url, digest)):
            raise RuntimeError(f"Managed artifact baseline entry {index} is incomplete.")
        canonical = canonicalize_name(name)
        if canonical != name or canonical in seen:
            raise RuntimeError(f"Managed artifact baseline has a duplicate or non-canonical name: {name}.")
        seen.add(canonical)
        try:
            Version(version)
        except InvalidVersion as exc:
            raise RuntimeError(f"Managed artifact baseline has an invalid version for {name}.") from exc
        if not _SHA256_RE.fullmatch(digest):
            raise RuntimeError(f"Managed artifact baseline has an invalid SHA256 for {name}.")
        if (filename in {".", ".."} or "/" in filename or "\\\\" in filename
                or ":" in filename or not filename.lower().endswith(".whl")):
            raise RuntimeError(f"Managed artifact baseline has an unsafe wheel filename for {name}.")
        safe_url = _safe_artifact_url(url, filename)
        normalized.append({
            "name": canonical,
            "version": version,
            "filename": filename,
            "url": safe_url,
            "sha256": digest.lower(),
        })
    normalized.sort(key=lambda item: item["name"])
    return {
        "schema_version": MANAGED_BASELINE_SCHEMA_VERSION,
        "bundle_id": MANAGED_BASELINE_ID,
        "bundle_version": bundle_version,
        "artifacts": normalized,
    }


def build_managed_artifact_baseline(
    artifacts: list[dict],
    *,
    bundle_version: str,
) -> dict:
    """Build a normalized baseline from artifacts already verified by the caller."""
    return validate_managed_artifact_baseline({
        "schema_version": MANAGED_BASELINE_SCHEMA_VERSION,
        "bundle_id": MANAGED_BASELINE_ID,
        "bundle_version": bundle_version,
        "artifacts": artifacts,
    })


def read_managed_artifact_baseline_payload(path: Path) -> dict | None:
    """Read a baseline payload; return None only when the file does not exist."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read managed artifact baseline: {path}") from exc
    return validate_managed_artifact_baseline(payload)


def _fsync_parent(directory: Path) -> None:
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_managed_artifact_baseline(path: Path, payload: dict) -> str:
    """Atomically replace a baseline after validating the complete candidate."""
    import stat

    normalized = validate_managed_artifact_baseline(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        encoded = (json.dumps(normalized, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary, path)
        _fsync_parent(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()
    return managed_baseline_digest(normalized)

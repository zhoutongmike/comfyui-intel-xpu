"""Classify a ComfyUI version against the project's verified compatibility baseline.

This module is intentionally independent of the installer and performs no
network, filesystem mutation, or package-management operations.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


DEFAULT_MANIFEST_PATH = (
    Path(__file__).resolve().parents[1]
    / "compatibility"
    / "comfyui-version.json"
)
_STABLE_VERSION_PATTERN = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
)
_REQUIRED_FIELDS = {"comfyui_version", "bundle_version"}


def parse_stable_version(value: object, *, field_name: str = "version") -> tuple[int, int, int]:
    """Parse a stable three-component numeric version without string ordering."""
    if not isinstance(value, str):
        raise RuntimeError(f"{field_name} must be a string stable version such as 0.50.0.")

    match = _STABLE_VERSION_PATTERN.fullmatch(value)
    if match is None:
        raise RuntimeError(
            f"{field_name} must be a stable numeric version such as 0.50.0."
        )
    return tuple(int(part) for part in match.groups())


def load_compatibility_manifest(
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
) -> dict[str, str]:
    """Load and validate the compatibility manifest."""
    path = Path(manifest_path)
    try:
        with path.open("r", encoding="utf-8") as manifest_file:
            payload: Any = json.load(manifest_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read compatibility manifest: {path}") from exc

    if not isinstance(payload, dict) or set(payload) != _REQUIRED_FIELDS:
        raise RuntimeError(
            "Compatibility manifest must be an object containing exactly "
            "'comfyui_version' and 'bundle_version'."
        )

    for field in ("comfyui_version", "bundle_version"):
        parse_stable_version(payload[field], field_name=field)

    return {
        "comfyui_version": payload["comfyui_version"],
        "bundle_version": payload["bundle_version"],
    }


def classify_comfyui_version(
    installed_version: str,
    verified_version: str,
) -> str:
    """Return verified, newer_unverified, or older_unverified."""
    installed = parse_stable_version(installed_version, field_name="installed_version")
    verified = parse_stable_version(verified_version, field_name="verified_version")

    if installed == verified:
        return "verified"
    if installed > verified:
        return "newer_unverified"
    return "older_unverified"


def check_comfyui_compatibility(
    installed_version: str,
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
) -> dict[str, str]:
    """Return a compatibility classification and its version context."""
    manifest = load_compatibility_manifest(manifest_path)
    status = classify_comfyui_version(
        installed_version,
        manifest["comfyui_version"],
    )
    return {
        "status": status,
        "installed_version": installed_version,
        "verified_version": manifest["comfyui_version"],
        "bundle_version": manifest["bundle_version"],
    }

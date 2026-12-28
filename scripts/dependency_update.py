"""Helpers for resolving ComfyUI requirements without replacing the XPU runtime.

This module is intentionally side-effect free. The updater owns pip execution,
download staging, installation, verification, and rollback.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Iterable

try:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name
except ImportError as exc:  # pragma: no cover - depends on the Portable pip build
    raise RuntimeError(
        "Portable pip does not expose its vendored packaging parser."
    ) from exc


def load_runtime_manifest(path: Path) -> dict:
    """Load and minimally validate the checked-in XPU runtime manifest."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read XPU runtime manifest: {path}") from exc

    if data.get("schema_version") != 1:
        raise RuntimeError("Unsupported XPU runtime manifest schema_version.")

    target = data.get("target")
    if not isinstance(target, dict):
        raise RuntimeError("XPU runtime manifest is missing target metadata.")
    if target.get("platform") != "win32":
        raise RuntimeError("This updater currently supports the win32 manifest only.")
    if target.get("python_abi") != "cp313":
        raise RuntimeError("This updater currently supports the cp313 manifest only.")

    torch = data.get("torch")
    if not isinstance(torch, dict) or not torch.get("version"):
        raise RuntimeError("XPU runtime manifest is missing the Torch pin.")

    protected = data.get("protected_distributions")
    if not isinstance(protected, list) or not protected:
        raise RuntimeError("XPU runtime manifest has no protected distributions.")

    seen: set[str] = set()
    for item in protected:
        if not isinstance(item, dict):
            raise RuntimeError("Invalid protected distribution entry.")
        name = item.get("distribution")
        version = item.get("version")
        digest = item.get("wheel_sha256")
        wheel = item.get("wheel")
        if not all(isinstance(value, str) and value for value in (name, version, digest, wheel)):
            raise RuntimeError("Protected distributions require name, version, wheel, and SHA256.")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError(f"Invalid wheel SHA256 for {name}.")
        normalized = canonicalize_name(name)
        if normalized in seen:
            raise RuntimeError(f"Duplicate protected distribution: {name}")
        seen.add(normalized)

    return data


def protected_versions(manifest: dict) -> dict[str, str]:
    """Return normalized package names and exact versions that must not change."""
    result = {
        canonicalize_name(manifest["torch"]["distribution"]): manifest["torch"]["version"]
    }
    for item in manifest["protected_distributions"]:
        name = canonicalize_name(item["distribution"])
        if name in result:
            raise RuntimeError(f"Duplicate protected distribution: {name}")
        result[name] = item["version"]
    return result


def _logical_requirement_lines(text: str) -> list[str]:
    """Join backslash-continued requirement lines and discard blank/comment lines."""
    logical: list[str] = []
    pending = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # Requirements in upstream ComfyUI are plain PEP 508 entries. Reject
        # pip directives rather than silently mishandling nested files or indexes.
        if line.startswith("-"):
            raise RuntimeError(
                f"Unsupported pip directive in upstream requirements: {line}"
            )

        if pending:
            pending += line
        else:
            pending = line

        if pending.endswith("\\"):
            pending = pending[:-1] + " "
            continue

        # Strip only whitespace-prefixed inline comments; preserve URL fragments.
        pending = re.sub(r"\\s+#.*$", "", pending).strip()
        if pending:
            logical.append(pending)
        pending = ""

    if pending:
        raise RuntimeError("Upstream requirements end with an incomplete continuation.")
    return logical


def filter_protected_requirements(text: str, manifest: dict) -> tuple[str, list[str]]:
    """Remove direct upstream requirements for packages pinned by the XPU manifest."""
    protected = protected_versions(manifest)
    retained: list[str] = []
    removed: list[str] = []

    for line in _logical_requirement_lines(text):
        try:
            requirement = Requirement(line)
        except Exception as exc:
            raise RuntimeError(f"Cannot parse upstream requirement: {line}") from exc

        name = canonicalize_name(requirement.name)
        if name in protected:
            removed.append(name)
        else:
            retained.append(line)

    return "\n".join(retained) + ("\n" if retained else ""), sorted(set(removed))


def build_constraints(
    manifest: dict,
    extra_exact_versions: dict[str, str] | None = None,
) -> str:
    """Build exact constraints for XPU-pinned packages and temporary safeguards."""
    pins = protected_versions(manifest)
    for name, version in (extra_exact_versions or {}).items():
        normalized = canonicalize_name(name)
        if not isinstance(version, str) or not version:
            raise RuntimeError(f"Invalid temporary constraint for {name}.")
        if normalized in pins and pins[normalized] != version:
            raise RuntimeError(
                f"Temporary constraint conflicts with the XPU manifest: {name}"
            )
        pins[normalized] = version

    return "".join(f"{name}=={pins[name]}\n" for name in sorted(pins))



def verify_protected_wheels(manifest: dict, wheels_dir: Path) -> list[tuple[str, str]]:
    """Verify every protected wheel staged for installation against its manifest hash."""
    verified: list[tuple[str, str]] = []
    for item in manifest["protected_distributions"]:
        wheel_path = wheels_dir / item["wheel"]
        if not wheel_path.is_file():
            raise RuntimeError(f"Required protected wheel is missing: {wheel_path}")

        digest = hashlib.sha256()
        try:
            with wheel_path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise RuntimeError(f"Cannot read protected wheel: {wheel_path}") from exc

        actual = digest.hexdigest()
        expected = item["wheel_sha256"]
        if actual != expected:
            raise RuntimeError(
                f"SHA256 mismatch for {item['distribution']}: "
                f"expected {expected}, found {actual}"
            )
        verified.append((item["distribution"], actual))
    return verified


def verify_installed_versions(
    manifest: dict,
    installed_versions: dict[str, str],
) -> list[str]:
    """Compare normalized installed distribution versions with the manifest pins."""
    expected = protected_versions(manifest)
    normalized_installed = {
        canonicalize_name(name): version
        for name, version in installed_versions.items()
    }
    errors: list[str] = []
    for name, version in expected.items():
        actual = normalized_installed.get(name)
        if actual != version:
            errors.append(
                f"{name}: expected {version}, found {actual if actual is not None else 'not installed'}"
            )
    return errors


def write_requirement_plan(
    requirements_text: str,
    manifest_path: Path,
    output_dir: Path,
    extra_exact_versions: dict[str, str] | None = None,
) -> tuple[Path, Path, list[str]]:
    """Write filtered requirements and constraints into a caller-owned staging dir."""
    manifest = load_runtime_manifest(manifest_path)
    filtered, removed = filter_protected_requirements(requirements_text, manifest)
    constraints = build_constraints(manifest, extra_exact_versions)

    output_dir.mkdir(parents=True, exist_ok=True)
    requirements_path = output_dir / "requirements-upstream-filtered.txt"
    constraints_path = output_dir / "xpu-runtime-constraints.txt"
    requirements_path.write_text(filtered, encoding="utf-8", newline="\n")
    constraints_path.write_text(constraints, encoding="utf-8", newline="\n")
    return requirements_path, constraints_path, removed

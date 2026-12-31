"""Build and validate the side-effect-free preparation stage of an update transaction.

This module only creates command plans and requirement files. It never invokes
pip, installs packages, downloads artifacts, or changes the ComfyUI worktree.
"""

from __future__ import annotations

import re
from pathlib import Path

from pip._vendor.packaging.utils import canonicalize_name

from scripts.pip_network import PipNetworkConfig, pip_network_args

from scripts.dependency_update import protected_versions


_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


def validate_preparation_plan(plan: dict, manifest: dict) -> None:
    """Fail closed unless the plan preserves XPU pins and exact rollback."""
    if not isinstance(plan, dict) or not isinstance(plan.get("install"), list):
        raise RuntimeError("Invalid dependency transaction plan.")

    installed = plan.get("installed_versions")
    if not isinstance(installed, dict):
        raise RuntimeError("Transaction plan has no installed-version snapshot.")

    normalized_installed = {
        canonicalize_name(name): version for name, version in installed.items()
    }
    expected_protected = protected_versions(manifest)
    mismatches = [
        f"{name}: expected {version}, found {normalized_installed.get(name, 'not installed')}"
        for name, version in expected_protected.items()
        if normalized_installed.get(name) != version
    ]
    if mismatches:
        raise RuntimeError(
            "Installed XPU runtime does not match the compatibility manifest: "
            + "; ".join(mismatches)
        )

    planned_names: set[str] = set()
    for item in plan["install"]:
        if not isinstance(item, dict):
            raise RuntimeError("Invalid package in transaction install plan.")
        name = canonicalize_name(item.get("name", ""))
        version = item.get("version")
        digest = item.get("artifact_sha256")
        if not name or not isinstance(version, str) or not version:
            raise RuntimeError("Transaction plan contains an incomplete package identity.")
        if name in planned_names:
            raise RuntimeError(f"Duplicate package in transaction plan: {name}")
        planned_names.add(name)
        if name in expected_protected:
            raise RuntimeError(
                f"Transaction plan attempts to replace protected XPU package: {name}"
            )
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise RuntimeError(f"Transaction plan has no valid target SHA256 for {name}.")
        url = item.get("artifact_url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise RuntimeError(f"Transaction plan has no supported artifact URL for {name}.")
        previous_version = item.get("previous_version")
        if previous_version is not None:
            previous_digest = item.get("previous_artifact_sha256")
            if not isinstance(previous_digest, str) or not _SHA256_RE.fullmatch(previous_digest):
                raise RuntimeError(f"Transaction plan has no valid rollback SHA256 for {name}.")

    blockers = plan.get("rollback_blockers")
    if not isinstance(blockers, list):
        raise RuntimeError("Transaction plan has no valid rollback-blocker list.")
    if blockers:
        raise RuntimeError(
            "Update preparation stopped: exact rollback artifacts cannot be "
            "verified for: " + ", ".join(sorted(blockers))
        )


def write_artifact_requirement_files(
    plan: dict,
    manifest: dict,
    staging_dir: Path,
) -> tuple[Path, Path]:
    """Write exact target and rollback pins after validating transaction safety."""
    validate_preparation_plan(plan, manifest)

    target_lines = []
    rollback_by_name = {}
    for item in sorted(plan["install"], key=lambda entry: entry["name"]):
        # Pin the exact artifact URL and digest from pip's --report. A version
        # pin alone could select a different wheel build from the reported one.
        target_lines.append(
            f"{item['name']} @ {item['artifact_url']} "
            f"--hash=sha256:{item['artifact_sha256']}"
        )
        if item.get("previous_version") is not None:
            digest = item.get("previous_artifact_sha256")
            if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                raise RuntimeError(
                    f"Missing original artifact SHA256 for rollback package {item['name']}."
                )
            rollback_by_name[item["name"]] = (
                f"{item['name']}=={item['previous_version']} --hash=sha256:{digest}"
            )

    rollback_lines = sorted(rollback_by_name.values())
    staging_dir.mkdir(parents=True, exist_ok=True)

    target_path = staging_dir / "target-artifacts.txt"
    rollback_path = staging_dir / "rollback-artifacts.txt"
    target_path.write_text(
        "".join(line + "\n" for line in target_lines),
        encoding="utf-8",
        newline="\n",
    )
    rollback_path.write_text(
        "".join(line + "\n" for line in rollback_lines),
        encoding="utf-8",
        newline="\n",
    )
    return target_path, rollback_path


def build_pip_connectivity_command(
    python_exe: Path,
    network: PipNetworkConfig | None = None,
) -> list[str]:
    """Check index access without installing or changing any distributions."""
    return [
        str(python_exe), "-m", "pip", "index", "versions", "pip",
        "--disable-pip-version-check",
        "--no-input",
        *pip_network_args(network),
    ]


def build_pip_dry_run_command(
    python_exe: Path,
    requirements_file: Path,
    constraints_file: Path,
    report_file: Path,
    network: PipNetworkConfig | None = None,
) -> list[str]:
    """Resolve the complete upstream dependency set without installing it."""
    return [
        str(python_exe), "-m", "pip", "install",
        "--disable-pip-version-check",
        "--no-input",
        "--dry-run",
        "--only-binary=:all:",
        "--report", str(report_file),
        *pip_network_args(network),
        "-r", str(requirements_file),
        "-c", str(constraints_file),
    ]


def build_pip_download_command(
    python_exe: Path,
    requirements_file: Path,
    artifact_dir: Path,
    network: PipNetworkConfig | None = None,
) -> list[str]:
    """Download pinned wheels only; caller must verify every reported SHA256."""
    return [
        str(python_exe), "-m", "pip", "download",
        "--disable-pip-version-check",
        "--no-input",
        "--no-deps",
        "--require-hashes",
        "--only-binary=:all:",
        "--dest", str(artifact_dir),
        *pip_network_args(network),
        "-r", str(requirements_file),
    ]


def build_pip_install_command(
    python_exe: Path,
    plan: dict,
    artifact_dir: Path,
) -> list[str]:
    """Install only explicitly named, pre-verified local wheels.

    Do not consume target-artifacts.txt here: it contains the original remote
    artifact URLs for hash-locked downloading. Installation must be offline
    and use the exact wheel filenames already verified in artifact_dir.
    """
    wheel_paths = []
    for item in sorted(plan.get("install", []), key=lambda entry: entry["name"]):
        filename = item.get("artifact_filename")
        if not isinstance(filename, str) or Path(filename).name != filename or "\\" in filename:
            raise RuntimeError(f"Unsafe staged wheel filename: {filename!r}")
        wheel_path = artifact_dir / filename
        if not wheel_path.is_file():
            raise RuntimeError(f"Verified staged wheel is missing: {wheel_path}")
        wheel_paths.append(str(wheel_path))

    if not wheel_paths:
        return []

    return [
        str(python_exe), "-m", "pip", "install",
        "--disable-pip-version-check",
        "--no-input",
        "--no-index",
        "--no-deps",
        *wheel_paths,
    ]


def build_rollback_commands(
    python_exe: Path,
    plan: dict,
    rollback_requirements_file: Path,
    rollback_artifact_dir: Path,
) -> list[list[str]]:
    """Return rollback commands: remove new packages, then restore exact old wheels."""
    commands: list[list[str]] = []
    new_packages = sorted(plan.get("newly_introduced", []))
    if new_packages:
        commands.append([
            str(python_exe), "-m", "pip", "uninstall",
            "--disable-pip-version-check", "--yes", *new_packages,
        ])

    if plan.get("rollback_requirements"):
        commands.append([
            str(python_exe), "-m", "pip", "install",
            "--disable-pip-version-check",
            "--no-input",
            "--no-index",
            "--no-deps",
            "--require-hashes",
            "--force-reinstall",
            "--find-links", str(rollback_artifact_dir),
            "-r", str(rollback_requirements_file),
        ])
    return commands

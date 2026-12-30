"""Execute the verified local-wheel installation phase of an update transaction.

This adapter deliberately validates every staged wheel before invoking pip.
It does not download artifacts, manage transaction journals, or roll back.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Callable

from pip._vendor.packaging.utils import canonicalize_name, parse_wheel_filename
from pip._vendor.packaging.version import Version

from scripts.transaction_preparation import build_pip_install_command


_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_METADATA_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+")


class DependencyTransactionAdapter:
    """Install only staged wheels matching the transaction's identity and hash."""

    def __init__(
        self,
        python_exe: Path,
        artifact_dir: Path,
        command_runner: Callable[[list[str]], object] | None = None,
    ) -> None:
        self.python_exe = Path(python_exe)
        self.artifact_dir = Path(artifact_dir)
        self.command_runner = command_runner or self._run_command

    @staticmethod
    def _run_command(command: list[str]) -> None:
        subprocess.run(command, check=True)

    def _validate_wheel(self, item: dict) -> None:
        name = item.get("name")
        version = item.get("version")
        filename = item.get("artifact_filename")
        expected_digest = item.get("artifact_sha256")

        if not isinstance(name, str) or not name.strip():
            raise RuntimeError("Invalid package name in transaction plan.")
        if not isinstance(version, str) or not version.strip():
            raise RuntimeError(f"Invalid package version for {name}.")
        if (
            not isinstance(filename, str)
            or not filename
            or Path(filename).name != filename
            or "/" in filename
            or "\\" in filename
            or not filename.lower().endswith(".whl")
        ):
            raise RuntimeError(f"Unsafe staged wheel filename: {filename!r}")
        try:
            filename_name, filename_version, _, _ = parse_wheel_filename(filename)
            filename_identity_matches = (
                canonicalize_name(filename_name) == canonicalize_name(name)
                and filename_version == Version(version)
            )
        except (TypeError, ValueError):
            filename_identity_matches = False

        if not filename_identity_matches:
            raise RuntimeError(
                f"Wheel filename identity mismatch for {name}=={version}: {filename}"
            )

        if not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(expected_digest):
            raise RuntimeError(f"Invalid expected SHA256 for {name}.")

        wheel_path = self.artifact_dir / filename
        if not wheel_path.is_file():
            raise RuntimeError(f"Staged wheel is missing for {name}: {wheel_path}")

        digest = hashlib.sha256()
        with wheel_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest().lower() != expected_digest.lower():
            raise RuntimeError(f"Wheel SHA256 mismatch for {name}: {filename}")

        try:
            with zipfile.ZipFile(wheel_path) as wheel:
                metadata_names = [
                    entry for entry in wheel.namelist()
                    if entry.endswith(".dist-info/METADATA")
                    and entry.count("/") == 1
                ]
                if len(metadata_names) != 1:
                    raise RuntimeError(
                        f"Wheel METADATA validation failed for {name}: "
                        "expected exactly one .dist-info/METADATA file."
                    )
                metadata = BytesParser(policy=policy.default).parsebytes(
                    wheel.read(metadata_names[0])
                )
        except (OSError, zipfile.BadZipFile, KeyError, ValueError) as exc:
            raise RuntimeError(
                f"Wheel METADATA validation failed for {name}: invalid wheel archive."
            ) from exc

        metadata_version_values = metadata.get_all("Metadata-Version", [])
        name_values = metadata.get_all("Name", [])
        version_values = metadata.get_all("Version", [])
        if (
            metadata.defects
            or len(metadata_version_values) != 1
            or not isinstance(metadata_version_values[0], str)
            or not _METADATA_VERSION_RE.fullmatch(metadata_version_values[0])
            or len(name_values) != 1
            or len(version_values) != 1
        ):
            raise RuntimeError(
                f"Wheel METADATA validation failed for {name}: "
                "missing, duplicated, or malformed required headers."
            )

        actual_name = name_values[0]
        actual_version = version_values[0]
        try:
            identity_matches = (
                isinstance(actual_name, str)
                and canonicalize_name(actual_name) == canonicalize_name(name)
                and isinstance(actual_version, str)
                and Version(actual_version) == Version(version)
            )
        except (TypeError, ValueError):
            identity_matches = False

        if not identity_matches:
            raise RuntimeError(
                f"Wheel METADATA identity mismatch for {name}=={version}: "
                f"found {actual_name!r}=={actual_version!r}."
            )

    def install(self, plan: dict) -> None:
        """Revalidate all wheel artifacts, then invoke one offline pip install."""
        if not isinstance(plan, dict) or not isinstance(plan.get("install"), list):
            raise RuntimeError("Invalid dependency transaction install plan.")

        items = plan["install"]
        for item in items:
            if not isinstance(item, dict):
                raise RuntimeError("Invalid package in dependency transaction plan.")

        # Complete validation before constructing or executing the pip command.
        for item in items:
            self._validate_wheel(item)

        command = build_pip_install_command(
            self.python_exe, plan, self.artifact_dir
        )
        if command:
            self.command_runner(command)

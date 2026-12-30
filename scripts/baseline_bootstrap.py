"""Authenticate installed distributions against locally supplied wheel contents.

This proves content equivalence to the supplied wheel, not historical install origin.
Only wheel files that can be mapped safely into purelib/platlib are supported.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import re
import sys
import zipfile
from email.parser import Parser
from importlib import metadata
from pathlib import Path, PurePosixPath

from pip._vendor.packaging.utils import canonicalize_name, parse_wheel_filename

from scripts.managed_baseline import (
    build_managed_artifact_baseline,
    read_managed_artifact_baseline_payload,
    write_managed_artifact_baseline,
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_HASH_CHUNK = 1024 * 1024
_REQUIRED_DISTRIBUTIONS = frozenset({
    "comfyui-embedded-docs",
    "comfyui-frontend-package",
    "comfyui-workflow-templates",
    "comfyui-workflow-templates-core",
    "comfyui-workflow-templates-json",
    "comfyui-workflow-templates-media-assets-03",
})


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_member_path(raw: str) -> PurePosixPath:
    # Wheel paths are POSIX paths even on Windows. Reject Windows separators,
    # drive/UNC forms, NULs, and traversal before PurePosixPath normalizes them.
    parts = raw.split("/")
    if (
        not raw or "\\" in raw or raw.startswith("/") or "\x00" in raw
        or any(part in {"", ".", ".."} for part in parts)
        or ":" in parts[0]
    ):
        raise RuntimeError(f"Unsafe wheel RECORD path: {raw!r}")
    return PurePosixPath(*parts)


def _installed_relative_path(member: PurePosixPath, wheel_data: str) -> PurePosixPath:
    parts = member.parts
    if parts[0] == wheel_data:
        if len(parts) < 3 or parts[1] not in {"purelib", "platlib"}:
            raise RuntimeError(
                f"Unsupported wheel .data scheme entry (not purelib/platlib): {member}"
            )
        return PurePosixPath(*parts[2:])
    if len(parts) >= 2 and parts[0].endswith(".data"):
        raise RuntimeError(f"Unsupported wheel .data scheme entry: {member}")
    return member


def verify_wheel_matches_distribution(
    wheel_path: Path,
    distribution: metadata.Distribution,
) -> dict:
    """Verify wheel identity and every RECORD payload file against installed files."""
    wheel_path = wheel_path.resolve()
    if not wheel_path.is_file() or wheel_path.suffix.lower() != ".whl":
        raise RuntimeError(f"Not a wheel file: {wheel_path}")

    try:
        wheel_name, wheel_version, _build, _tags = parse_wheel_filename(wheel_path.name)
    except Exception as exc:
        raise RuntimeError(f"Invalid wheel filename: {wheel_path.name}") from exc

    installed_name = distribution.metadata.get("Name")
    installed_version = distribution.version
    if not installed_name or canonicalize_name(installed_name) != canonicalize_name(str(wheel_name)):
        raise RuntimeError(f"Wheel package name does not match installed distribution: {wheel_path.name}")
    if installed_version != str(wheel_version):
        raise RuntimeError(
            f"Wheel version mismatch for {installed_name}: installed {installed_version}, wheel {wheel_version}"
        )

    site_root = Path(distribution.locate_file("")).resolve()
    wheel_digest = _sha256_file(wheel_path)
    checked = 0

    try:
        archive = zipfile.ZipFile(wheel_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"Cannot open wheel archive: {wheel_path.name}") from exc

    with archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise RuntimeError(f"Wheel contains duplicate ZIP members: {wheel_path.name}")
        for info in archive.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise RuntimeError(f"Wheel contains a symbolic link: {info.filename}")
        metadata_files = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_files) != 1:
            raise RuntimeError(f"Wheel must contain exactly one dist-info/METADATA: {wheel_path.name}")
        message = Parser().parsestr(archive.read(metadata_files[0]).decode("utf-8"))
        if canonicalize_name(message.get("Name", "")) != canonicalize_name(str(wheel_name)):
            raise RuntimeError("Wheel METADATA name does not match filename.")
        if message.get("Version") != str(wheel_version):
            raise RuntimeError("Wheel METADATA version does not match filename.")

        record_files = [name for name in names if name.endswith(".dist-info/RECORD")]
        if len(record_files) != 1:
            raise RuntimeError("Wheel must contain exactly one dist-info/RECORD.")
        record_text = archive.read(record_files[0]).decode("utf-8")
        rows = list(csv.reader(io.StringIO(record_text, newline="")))
        if not rows:
            raise RuntimeError("Wheel RECORD is empty.")

        seen: set[str] = set()
        wheel_data = record_files[0].split("/", 1)[0].removesuffix(".dist-info") + ".data"
        record_path = PurePosixPath(record_files[0])
        for row in rows:
            if len(row) != 3:
                raise RuntimeError("Wheel RECORD contains a malformed row.")
            raw_path, hash_field, size_field = row
            member = _safe_member_path(raw_path)
            if raw_path in seen:
                raise RuntimeError(f"Wheel RECORD contains duplicate path: {raw_path}")
            seen.add(raw_path)
            if member == record_path:
                if hash_field or size_field:
                    raise RuntimeError("Wheel RECORD must not hash or size itself.")
                continue
            if not hash_field or not size_field:
                raise RuntimeError(f"Wheel RECORD omits hash or size for {raw_path}")
            algorithm, separator, encoded_digest = hash_field.partition("=")
            if not separator or algorithm != "sha256":
                raise RuntimeError(f"Wheel RECORD uses unsupported hash for {raw_path}")
            try:
                expected_digest = base64.b64decode(encoded_digest + "=" * (-len(encoded_digest) % 4), altchars=b"-_", validate=True).hex()
                expected_size = int(size_field)
            except (ValueError, TypeError) as exc:
                raise RuntimeError(f"Wheel RECORD has invalid hash/size for {raw_path}") from exc
            if not _SHA256_RE.fullmatch(expected_digest) or expected_size < 0:
                raise RuntimeError(f"Wheel RECORD has invalid hash/size for {raw_path}")

            try:
                payload = archive.read(raw_path)
            except KeyError as exc:
                raise RuntimeError(f"Wheel RECORD references a missing member: {raw_path}") from exc
            actual_wheel_digest = hashlib.sha256(payload).hexdigest()
            if len(payload) != expected_size or actual_wheel_digest != expected_digest:
                raise RuntimeError(f"Wheel RECORD integrity check failed for {raw_path}")

            relative = _installed_relative_path(member, wheel_data)
            installed_path = (site_root / Path(*relative.parts)).resolve()
            try:
                installed_path.relative_to(site_root)
            except ValueError as exc:
                raise RuntimeError(f"Installed path escapes site-packages: {raw_path}") from exc
            if not installed_path.is_file():
                raise RuntimeError(f"Installed file is missing: {installed_path}")
            if installed_path.stat().st_size != expected_size or _sha256_file(installed_path) != expected_digest:
                raise RuntimeError(f"Installed file does not match wheel RECORD: {installed_path}")
            checked += 1

        if record_path.as_posix() not in seen:
            raise RuntimeError("Wheel RECORD does not contain its own empty self-entry.")
        unrecorded = {
            name for name in names
            if not name.endswith("/")
            and name not in seen
            and not name.endswith((".dist-info/RECORD.jws", ".dist-info/RECORD.p7s"))
        }
        if unrecorded:
            raise RuntimeError(f"Wheel contains unrecorded members: {sorted(unrecorded)!r}")

    if checked == 0:
        raise RuntimeError("Wheel RECORD contains no verifiable payload files.")
    return {
        "name": canonicalize_name(str(wheel_name)),
        "version": str(wheel_version),
        "filename": wheel_path.name,
        "url": wheel_path.as_uri(),
        "sha256": wheel_digest,
        "verified_files": checked,
    }


def certify_wheel_directory(
    wheel_dir: Path,
    baseline_path: Path,
    *,
    bundle_version: str,
    distributions=None,
    required_names=_REQUIRED_DISTRIBUTIONS,
) -> dict:
    """Verify all supplied wheels, then atomically merge them into the baseline."""
    wheel_dir = wheel_dir.expanduser().resolve()
    if not wheel_dir.is_dir():
        raise RuntimeError(f"Wheel directory does not exist: {wheel_dir}")
    installed = list(metadata.distributions() if distributions is None else distributions)
    by_name = {}
    for dist in installed:
        raw_name = dist.metadata.get("Name")
        if not raw_name:
            continue
        name = canonicalize_name(raw_name)
        if name in by_name:
            raise RuntimeError(f"Duplicate installed distribution: {name}")
        by_name[name] = dist

    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError(f"No wheel files found in {wheel_dir}")
    required = {canonicalize_name(name) for name in required_names}
    supplied = set()
    for wheel in wheels:
        try:
            wheel_name, _version, _build, _tags = parse_wheel_filename(wheel.name)
        except Exception as exc:
            raise RuntimeError(f"Invalid wheel filename: {wheel.name}") from exc
        supplied.add(canonicalize_name(str(wheel_name)))
    if supplied != required:
        missing = sorted(required - supplied)
        unexpected = sorted(supplied - required)
        raise RuntimeError(
            f"Wheel set must exactly match required distributions; missing={missing}, unexpected={unexpected}"
        )
    candidates = []
    seen_names = set()
    for wheel in wheels:
        try:
            name, _version, _build, _tags = parse_wheel_filename(wheel.name)
        except Exception as exc:
            raise RuntimeError(f"Invalid wheel filename: {wheel.name}") from exc
        canonical = canonicalize_name(str(name))
        if canonical in seen_names:
            raise RuntimeError(f"Multiple supplied wheels for {canonical}")
        seen_names.add(canonical)
        if canonical not in by_name:
            raise RuntimeError(f"No matching installed distribution for wheel: {wheel.name}")
        candidates.append(verify_wheel_matches_distribution(wheel, by_name[canonical]))

    old_payload = read_managed_artifact_baseline_payload(baseline_path)
    merged = {item["name"]: dict(item) for item in (old_payload or {}).get("artifacts", [])}
    for candidate in candidates:
        previous = merged.get(candidate["name"])
        if previous and (
            previous["version"] != candidate["version"]
            or previous["sha256"] != candidate["sha256"]
        ):
            raise RuntimeError(
                f"Refusing to replace existing baseline entry for {candidate['name']}."
            )
        merged[candidate["name"]] = {
            key: candidate[key] for key in ("name", "version", "filename", "url", "sha256")
        }
    payload = build_managed_artifact_baseline(
        list(merged.values()), bundle_version=bundle_version
    )
    digest = write_managed_artifact_baseline(baseline_path, payload)
    return {
        "result": "verified",
        "semantic": "content_equivalence_not_historical_install_provenance",
        "verified_artifacts": candidates,
        "baseline_path": str(baseline_path),
        "baseline_sha256": digest,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify installed files against supplied wheels and create a managed baseline."
    )
    parser.add_argument("--portable-root", type=Path, required=True)
    parser.add_argument("--wheel-dir", type=Path, required=True)
    parser.add_argument("--bundle-version", default="0.1.0")
    args = parser.parse_args()
    root = args.portable_root.expanduser().resolve()
    baseline = root / ".comfyui-intel-xpu-updater" / "managed-artifact-baseline.json"
    result = certify_wheel_directory(
        args.wheel_dir,
        baseline,
        bundle_version=args.bundle_version,
    )
    print(f"Baseline certification result: {result['result']}")
    print(f"Semantic: {result['semantic']}")
    print(f"Verified artifacts: {len(result['verified_artifacts'])}")
    print(f"Baseline: {result['baseline_path']}")
    print(f"Baseline SHA256: {result['baseline_sha256']}")
    for item in result["verified_artifacts"]:
        print(f"  {item['name']}=={item['version']}: {item['verified_files']} files; {item['sha256']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"BASELINE CERTIFICATION FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)

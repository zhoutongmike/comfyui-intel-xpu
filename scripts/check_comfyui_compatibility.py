"""Command-line check for a ComfyUI Windows Portable installation.

The version file is parsed as text; it is never imported or executed.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from scripts.comfyui_compatibility import (
    DEFAULT_MANIFEST_PATH,
    check_comfyui_compatibility,
)


_VERSION_ASSIGNMENT = re.compile(
    r'^\s*__version__\s*=\s*["\']([^"\']+)["\']',
    re.MULTILINE,
)


def read_installed_comfyui_version(portable_root: str | Path) -> str:
    """Read __version__ from the Portable ComfyUI version file without executing it."""
    root = Path(portable_root).expanduser()
    version_file = root / "ComfyUI" / "comfyui_version.py"

    if not version_file.is_file():
        raise RuntimeError(
            "Cannot find ComfyUI version file: "
            f"{version_file}\n"
            "Check that --portable-root points to the directory containing ComfyUI\\."
        )

    try:
        source = version_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Cannot read ComfyUI version file: {version_file}") from exc

    match = _VERSION_ASSIGNMENT.search(source)
    if match is None:
        raise RuntimeError(
            "Cannot parse __version__ from ComfyUI version file: "
            f"{version_file}"
        )
    return match.group(1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check a ComfyUI Windows Portable version against this project's verified baseline."
    )
    parser.add_argument(
        "--portable-root",
        required=True,
        help="Portable directory containing ComfyUI\\ and python_embeded\\.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        installed_version = read_installed_comfyui_version(args.portable_root)
        result = check_comfyui_compatibility(installed_version, args.manifest)
    except RuntimeError as exc:
        print(f"Compatibility check failed: {exc}", file=sys.stderr)
        return 2

    print(f"Installed ComfyUI: v{result['installed_version']}")
    print(f"Verified ComfyUI:  v{result['verified_version']}")
    print(f"XPU bundle:        v{result['bundle_version']}")

    status = result["status"]
    if status == "verified":
        print("Result: VERIFIED — this ComfyUI version matches the project's verified baseline.")
    elif status == "newer_unverified":
        print("Result: NEWER, NOT VERIFIED — this version is newer than the project's verified baseline.")
        print("The XPU components may work, but compatibility has not been confirmed.")
    else:
        print("Result: OLDER, NOT VERIFIED — this version is older than the project's verified baseline.")
        print("An older version is not automatically considered verified.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

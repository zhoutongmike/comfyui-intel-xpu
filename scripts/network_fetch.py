"""Run Git network fetches in a disposable bare repository and bounded worker process.

The caller's repository is only touched after the remote fetch succeeds, when the
already-fetched tag is imported from the local scratch repository.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlparse
import re

import pygit2


CONNECT_TIMEOUT_MS = 15_000
SERVER_TIMEOUT_MS = 30_000
FETCH_TIMEOUT_SECONDS = 180
OFFICIAL_REPOSITORY_URL = "https://github.com/Comfy-Org/ComfyUI.git"


def redact_error(message: str) -> str:
    """Remove URL user-info, query values, and fragments from error text."""
    message = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[REDACTED]@", message)
    message = re.sub(r"([?])[^#\s]*", r"\1[REDACTED]", message)
    return re.sub(r"(#)[^\s]*", r"\1[REDACTED]", message)


def _worker_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--remote-url", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--proxy")
    args = parser.parse_args(argv)

    repo = None
    remote = None
    obj = None
    commit = None
    try:
        pygit2.settings.server_connect_timeout = CONNECT_TIMEOUT_MS
        pygit2.settings.server_timeout = SERVER_TIMEOUT_MS
        repo = pygit2.init_repository(args.repository, bare=True)
        remote = repo.remotes.create_anonymous(args.remote_url)
        tag_ref = f"refs/tags/v{args.version}"
        remote.fetch([f"+{tag_ref}:{tag_ref}"], proxy=args.proxy)
        obj = repo.revparse_single(tag_ref)
        commit = obj.peel(pygit2.Commit)
        print(json.dumps({"ok": True, "commit": str(commit.id)}))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redact_error(str(exc))}))
        return 1
    finally:
        remote = None
        obj = None
        commit = None
        if repo is not None:
            repo.free()
        repo = None
        gc.collect()


def fetch_release_tag(
    repo: pygit2.Repository,
    version: str,
    *,
    remote_url: str = OFFICIAL_REPOSITORY_URL,
    proxy: str | None = None,
    timeout: int = FETCH_TIMEOUT_SECONDS,
    scratch_parent: str | Path | None = None,
) -> pygit2.Commit:
    """Fetch a release tag in isolation, then import it locally into *repo*."""
    if not isinstance(timeout, int) or timeout <= 0:
        raise ValueError("Fetch timeout must be a positive integer.")

    scratch = Path(tempfile.mkdtemp(prefix="comfyui-git-fetch-", dir=scratch_parent))
    bare_path = scratch / "objects.git"
    command = [
        sys.executable,
        "-s",
        str(Path(__file__).resolve()),
        "--worker",
        "--repository",
        str(bare_path),
        "--remote-url",
        remote_url,
        "--version",
        version,
    ]
    if proxy is not None:
        command.extend(["--proxy", proxy])

    try:
        try:
            completed = subprocess.run(
                command,
                cwd=str(Path(__file__).resolve().parents[1]),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"Git fetch exceeded the {timeout}-second total time limit; "
                "the isolated fetch process was terminated."
            ) from None

        payload = None
        for line in reversed(completed.stdout.splitlines()):
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and "ok" in candidate:
                payload = candidate
                break

        if completed.returncode != 0 or not payload or not payload.get("ok"):
            detail = payload.get("error", "") if payload else completed.stderr
            detail = redact_error(str(detail)).strip()
            raise RuntimeError(
                "Isolated Git fetch failed."
                + (f" {detail}" if detail else "")
            )

        # Copy the completed object database into the destination repository.
        # A local libgit2 fetch may keep source pack files open on Windows even
        # after dropping the Remote wrapper, preventing deterministic cleanup.
        source_objects = bare_path / "objects"
        destination_objects = Path(repo.path) / "objects"
        destination_objects.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_objects, destination_objects, dirs_exist_ok=True)

        tag_ref = f"refs/tags/v{version}"
        # The worker reports the exact commit OID. Avoid reopening the scratch
        # repository in this process: libgit2 can retain pack-index handles on
        # Windows even after Repository.free().
        commit_oid = pygit2.Oid(hex=payload["commit"])
        repo.references.create(tag_ref, commit_oid, force=True)

        tag_object = repo.revparse_single(tag_ref)
        result_commit = tag_object.peel(pygit2.Commit)
        tag_object = None
        return result_commit
    finally:
        # Retry transient Windows sharing/AV locks. Cleanup failure must never
        # turn a completed and imported fetch into a false network failure.
        gc.collect()
        cleanup_error = None
        for attempt in range(6):
            try:
                shutil.rmtree(scratch)
                cleanup_error = None
                break
            except OSError as exc:
                cleanup_error = exc
                if attempt < 5:
                    import time
                    time.sleep(0.2 * (2 ** attempt))
        if cleanup_error is not None:
            print(
                "WARNING: fetched Git scratch directory could not be removed; "
                f"it is safe to delete later: {scratch} ({cleanup_error})",
                file=sys.stderr,
            )


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))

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
SCRATCH_PREFIX = "comfyui-git-fetch-"
SCRATCH_MARKER = ".comfyui-updater-owned"
SCRATCH_MARKER_VERSION = 1


def _scratch_marker_content() -> str:
    return json.dumps({"version": SCRATCH_MARKER_VERSION, "pid": os.getpid()})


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


def _remove_scratch_directory(path: Path, *, attempts: int = 6) -> OSError | None:
    """Remove one updater-owned scratch directory with transient-lock retries."""
    import time

    cleanup_error = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            cleanup_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.2 * (2 ** attempt))
    return cleanup_error


def _process_is_alive(pid: int) -> bool | None:
    """Return True/False when process state is known, otherwise None.

    Windows os.kill(pid, 0) is not a safe liveness probe: non-console signals
    can terminate the target process. Use query-only Win32 access instead.
    """
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_INVALID_PARAMETER = 87

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_exit_code.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        handle = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            return False if error == ERROR_INVALID_PARAMETER else None

        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code(handle, ctypes.byref(exit_code)):
                return None
            return exit_code.value == STILL_ACTIVE
        finally:
            close_handle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def cleanup_stale_scratch_directories(
    scratch_parent: str | Path | None = None,
) -> tuple[int, int]:
    """Retry cleanup only for marked scratch directories directly under the parent.

    A candidate must have the updater's exact prefix, be a real directory (not
    a symlink), resolve directly beneath the selected parent, and contain the
    exact ownership marker written when it was created.
    """
    parent = Path(scratch_parent) if scratch_parent is not None else Path(tempfile.gettempdir())
    parent = parent.resolve()
    cleaned = 0
    retained = 0

    try:
        candidates = list(parent.glob(f"{SCRATCH_PREFIX}*"))
    except OSError as exc:
        print(f"WARNING: could not scan updater Git scratch directory: {exc}", file=sys.stderr)
        return cleaned, 1

    for candidate in candidates:
        try:
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            resolved = candidate.resolve()
            if resolved.parent != parent or not resolved.name.startswith(SCRATCH_PREFIX):
                continue
            marker = candidate / SCRATCH_MARKER
            if marker.is_symlink() or not marker.is_file():
                continue
            try:
                ownership = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                # An absent, unreadable, or malformed marker is not proof of
                # ownership. Leave the directory untouched.
                continue
            if (
                not isinstance(ownership, dict)
                or ownership.get("version") != SCRATCH_MARKER_VERSION
                or not isinstance(ownership.get("pid"), int)
                or ownership["pid"] <= 0
            ):
                continue
            owner_pid = ownership["pid"]
            process_alive = _process_is_alive(owner_pid)
            if process_alive is not False:
                # Preserve directories when the owner is alive or its state
                # cannot be established safely.
                continue
            error = _remove_scratch_directory(candidate)
            if error is None:
                cleaned += 1
            else:
                retained += 1
                print(
                    "WARNING: updater-owned Git scratch directory remains locked; "
                    f"will retry on a later run: {candidate} ({error})",
                    file=sys.stderr,
                )
        except OSError as exc:
            retained += 1
            print(
                "WARNING: could not inspect or clean updater Git scratch directory; "
                f"will retry on a later run: {candidate} ({exc})",
                file=sys.stderr,
            )
    return cleaned, retained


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

    # Recover directories left behind by a previous process before creating
    # another isolated fetch workspace.
    cleanup_stale_scratch_directories(scratch_parent)
    scratch = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=scratch_parent))
    marker = scratch / SCRATCH_MARKER
    marker.write_text(_scratch_marker_content(), encoding="utf-8")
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
        cleanup_error = _remove_scratch_directory(scratch)
        if cleanup_error is not None:
            print(
                "WARNING: updater-owned Git scratch directory could not be removed; "
                f"it will be retried on a later run: {scratch} ({cleanup_error})",
                file=sys.stderr,
            )


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))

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
import stat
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
SCRATCH_MARKER_VERSION = 2



def _scratch_marker_content(
    owner_pid: int | None = None,
    worker_pid: int | None = None,
) -> str:
    return json.dumps({
        "version": SCRATCH_MARKER_VERSION,
        "owner_pid": os.getpid() if owner_pid is None else owner_pid,
        "worker_pid": worker_pid,
    })


def _write_scratch_marker(
    marker: Path,
    *,
    owner_pid: int,
    worker_pid: int | None,
) -> None:
    """Atomically publish scratch ownership information."""
    temporary = marker.with_name(f"{marker.name}.tmp-{os.getpid()}")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(_scratch_marker_content(owner_pid, worker_pid))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(
                "WARNING: temporary Git scratch marker could not be removed: "
                f"{temporary} ({exc})",
                file=sys.stderr,
            )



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
    """Remove updater-owned scratch, handling Windows read-only files safely."""
    import time

    root = Path(path).resolve()

    def handle_remove_error(function, failed_path, exc_info):
        error = exc_info[1]
        if os.name != "nt" or not isinstance(error, PermissionError):
            raise error

        target = Path(failed_path)
        if target.is_symlink():
            raise error

        try:
            target.resolve().relative_to(root)
        except (OSError, ValueError):
            raise error

        # On Windows, Git/libgit2 pack files may carry the read-only bit.
        # Change attributes only inside this updater-owned scratch directory.
        os.chmod(target, stat.S_IWRITE)
        function(failed_path)

    cleanup_error = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(path, onerror=handle_remove_error)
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
    """Remove v2 scratch directories only after both processes have exited.

    Legacy v1 and incomplete markers are preserved because they cannot prove
    that no worker is still using the directory.
    """
    parent = Path(scratch_parent) if scratch_parent is not None else Path(tempfile.gettempdir())
    parent = parent.resolve()
    cleaned = 0
    retained = 0

    try:
        candidates = list(parent.glob(f"{SCRATCH_PREFIX}*"))
    except OSError as exc:
        print(
            f"WARNING: could not scan updater Git scratch directory: {exc}",
            file=sys.stderr,
        )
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
                continue

            if not isinstance(ownership, dict):
                continue
            marker_version = ownership.get("version")
            if type(marker_version) is not int or marker_version != SCRATCH_MARKER_VERSION:
                continue

            owner_pid = ownership.get("owner_pid")
            worker_pid = ownership.get("worker_pid")

            if type(owner_pid) is not int or owner_pid <= 0:
                continue
            if type(worker_pid) is not int or worker_pid <= 0:
                continue

            # The owner is checked first. Unknown or active means preserve.
            if _process_is_alive(owner_pid) is not False:
                continue
            if _process_is_alive(worker_pid) is not False:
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

    cleanup_stale_scratch_directories(scratch_parent)
    scratch = Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=scratch_parent))
    marker = scratch / SCRATCH_MARKER
    owner_pid = os.getpid()

    try:
        _write_scratch_marker(
            marker,
            owner_pid=owner_pid,
            worker_pid=None,
        )
    except BaseException:
        try:
            cleanup_error = _remove_scratch_directory(scratch)
            if cleanup_error is not None:
                print(
                    "WARNING: scratch directory could not be removed after "
                    f"ownership marker initialization failed: {scratch} "
                    f"({cleanup_error})",
                    file=sys.stderr,
                )
        except Exception as cleanup_exc:
            print(
                "WARNING: unexpected error while cleaning scratch directory "
                f"after ownership marker initialization failed: {scratch} "
                f"({cleanup_exc})",
                file=sys.stderr,
            )
        raise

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

    worker = None
    worker_finished = True

    try:
        try:
            worker = subprocess.Popen(
                command,
                cwd=str(Path(__file__).resolve().parents[1]),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise RuntimeError(
                f"Could not start isolated Git fetch worker: {exc}"
            ) from exc

        worker_finished = False

        try:
            _write_scratch_marker(
                marker,
                owner_pid=owner_pid,
                worker_pid=worker.pid,
            )
        except BaseException:
            # Preserve the marker-write exception. Cleanup is best-effort;
            # an unknown worker state must leave scratch data untouched.
            try:
                worker.kill()
            except Exception:
                pass

            # Never wait indefinitely if termination failed. If the worker
            # cannot be confirmed stopped, the scratch directory is preserved.
            try:
                worker.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    worker.kill()
                except Exception:
                    pass
                try:
                    worker.communicate(timeout=5)
                except Exception:
                    pass
            except Exception:
                pass

            try:
                worker_finished = worker.poll() is not None
            except Exception:
                worker_finished = False
            raise

        try:
            stdout, stderr = worker.communicate(timeout=timeout)
            worker_finished = worker.poll() is not None
        except subprocess.TimeoutExpired:
            try:
                worker.terminate()
            except Exception:
                # The worker may already have exited, or termination may fail.
                pass

            try:
                stdout, stderr = worker.communicate(timeout=5)
            except Exception:
                # Whether the first wait timed out or failed, force termination
                # and make one final bounded attempt to collect process output.
                try:
                    worker.kill()
                except Exception:
                    pass

                try:
                    stdout, stderr = worker.communicate(timeout=5)
                except Exception as exc:
                    try:
                        worker_finished = worker.poll() is not None
                    except Exception:
                        worker_finished = False

                    if not worker_finished:
                        raise RuntimeError(
                            "Git fetch timed out; worker exit could not be "
                            "confirmed. Scratch data was preserved."
                        ) from exc

                    raise RuntimeError(
                        "Git fetch worker exited, but its output could not "
                        "be collected after termination."
                    ) from exc

            worker_finished = worker.poll() is not None
            if not worker_finished:
                raise RuntimeError(
                    "Git fetch timed out; worker exit could not be confirmed. "
                    "Scratch data was preserved."
                )

            raise RuntimeError(
                f"Git fetch exceeded the {timeout}-second total time limit; "
                "the isolated fetch process was terminated."
            ) from None

        if not worker_finished:
            raise RuntimeError(
                "Isolated Git fetch worker exit could not be confirmed."
            )

        payload = None
        for line in reversed(stdout.splitlines()):
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and "ok" in candidate:
                payload = candidate
                break

        if worker.returncode != 0 or not payload or not payload.get("ok"):
            detail = payload.get("error", "") if payload else stderr
            detail = redact_error(str(detail)).strip()
            raise RuntimeError(
                "Isolated Git fetch failed."
                + (f" {detail}" if detail else "")
            )

        source_objects = bare_path / "objects"
        destination_objects = Path(repo.path) / "objects"
        destination_objects.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_objects, destination_objects, dirs_exist_ok=True)

        tag_ref = f"refs/tags/v{version}"
        commit_oid = pygit2.Oid(hex=payload["commit"])
        repo.references.create(tag_ref, commit_oid, force=True)

        tag_object = repo.revparse_single(tag_ref)
        result_commit = tag_object.peel(pygit2.Commit)
        tag_object = None
        return result_commit

    finally:
        if worker is None:
            worker_finished = True
        else:
            try:
                worker_finished = worker.poll() is not None
            except Exception:
                # Unknown process state is not proof of worker exit.
                worker_finished = False

        if worker_finished:
            gc.collect()
            cleanup_error = _remove_scratch_directory(scratch)
            if cleanup_error is not None:
                print(
                    "WARNING: updater-owned Git scratch directory could not be removed; "
                    f"it will be retried on a later run: {scratch} ({cleanup_error})",
                    file=sys.stderr,
                )
        else:
            print(
                "WARNING: isolated Git worker may still be using its scratch directory; "
                f"preserving it for safety: {scratch}",
                file=sys.stderr,
            )



if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))

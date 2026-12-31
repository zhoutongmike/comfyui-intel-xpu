#!/usr/bin/env python
"""Update official ComfyUI source without modifying the Portable Python environment.

This updater intentionally does not install requirements.txt or run pip.
"""

from __future__ import annotations

import argparse
from bisect import bisect_left
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, urlsplit, urlunsplit

import pygit2

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

from scripts import network_fetch
from scripts.pip_network import PipNetworkConfig


OFFICIAL_REMOTE_URLS = {
    "https://github.com/Comfy-Org/ComfyUI",
    "https://github.com/Comfy-Org/ComfyUI.git",
    "https://github.com/Comfy-Org/ComfyUI/",
    "https://github.com/Comfy-Org/ComfyUI.git/",
    "git@github.com:Comfy-Org/ComfyUI.git",
    "ssh://git@github.com/Comfy-Org/ComfyUI.git",
}
VERSION_PATTERN = re.compile(r'^\s*__version__\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
TAG_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")

TRACKED_CHANGE_FLAGS = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED
    | pygit2.GIT_STATUS_INDEX_RENAMED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
    | pygit2.GIT_STATUS_WT_MODIFIED
    | pygit2.GIT_STATUS_WT_DELETED
    | pygit2.GIT_STATUS_WT_RENAMED
    | pygit2.GIT_STATUS_WT_TYPECHANGE
    | pygit2.GIT_STATUS_CONFLICTED
    | pygit2.GIT_STATUS_WT_NEW
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Update ComfyUI source to a specific official release tag."
    )
    parser.add_argument(
        "--portable-root",
        required=True,
        help="Path containing ComfyUI\\ and python_embeded\\.",
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Exact official ComfyUI release version, for example 0.50.0.",
    )
    network_group = parser.add_mutually_exclusive_group()
    network_group.add_argument("--proxy", help="HTTP(S) proxy URL for Git fetch.")
    network_group.add_argument("--mirror", help="GitHub mirror URL ending in / or .git.")
    return parser.parse_args()


def read_version(comfyui_dir: Path) -> str:
    version_file = comfyui_dir / "comfyui_version.py"
    if not version_file.is_file():
        raise RuntimeError(f"Cannot find version file: {version_file}")

    match = VERSION_PATTERN.search(version_file.read_text(encoding="utf-8"))
    if not match:
        raise RuntimeError(f"Cannot parse ComfyUI version from: {version_file}")
    return match.group(1)


def normalized_remote_url(url: str) -> str:
    return url.strip().rstrip("/")


def ensure_official_repository(repo: pygit2.Repository) -> pygit2.Remote:
    try:
        remote = repo.remotes["origin"]
    except KeyError as exc:
        raise RuntimeError("The ComfyUI repository has no 'origin' remote.") from exc

    actual_url = normalized_remote_url(remote.url)
    accepted_urls = {normalized_remote_url(url) for url in OFFICIAL_REMOTE_URLS}
    if actual_url not in accepted_urls:
        raise RuntimeError(
            "The origin remote is not the official ComfyUI repository.\n"
            f"Found: {remote.url}\n"
            "Expected: https://github.com/Comfy-Org/ComfyUI"
        )
    return remote


def ensure_no_tracked_changes(repo: pygit2.Repository) -> None:
    changes = []
    for path, flags in repo.status().items():
        if flags & TRACKED_CHANGE_FLAGS:
            changes.append(path)

    if changes:
        preview = "\n".join(f"  - {path}" for path in changes[:20])
        suffix = "\n  ..." if len(changes) > 20 else ""
        raise RuntimeError(
            "The ComfyUI Git working tree contains tracked local changes. "
            "The updater will not stash, reset, or overwrite them.\n"
            f"{preview}{suffix}\n"
            "Commit or revert these changes yourself, then run the updater again."
        )


def normalize_repo_path(path: str) -> str:
    """Normalize Git paths for Windows case-insensitive comparisons."""
    return path.replace("\\", "/").strip("/").casefold()


def paths_conflict(ignored_path: str, tracked_path: str) -> bool:
    """Return whether two paths overlap as files or directory prefixes."""
    ignored = normalize_repo_path(ignored_path)
    tracked = normalize_repo_path(tracked_path)

    return (
        ignored == tracked
        or ignored.startswith(tracked + "/")
        or tracked.startswith(ignored + "/")
    )


def collect_tracked_paths(
    repo: pygit2.Repository,
    tree: pygit2.Tree,
    prefix: str = "",
) -> set[str]:
    """Collect every tracked file, symlink, and submodule path in a tree."""
    paths: set[str] = set()

    for entry in tree:
        path = f"{prefix}/{entry.name}" if prefix else entry.name
        if entry.type == pygit2.GIT_OBJECT_TREE:
            paths.update(collect_tracked_paths(repo, repo[entry.id], path))
        else:
            paths.add(path)

    return paths


def scan_ignored_paths(
    repo: pygit2.Repository,
    worktree_root: Path,
    current_tracked_paths: set[str],
) -> list[str]:
    """Find ignored user files, traversing ignored directories safely.

    Git may force-track placeholder files inside directories ignored by
    .gitignore. Such tracked files are not user data that checkout would
    unexpectedly overwrite, so exclude exact paths already tracked by the
    current commit. Continue walking ignored directories to find genuinely
    ignored, untracked files beneath them.
    """
    ignored_paths: list[str] = []
    current_tracked = {
        normalize_repo_path(path) for path in current_tracked_paths
    }

    def raise_walk_error(error: OSError) -> None:
        raise RuntimeError(
            f"Cannot completely scan the ComfyUI working tree: {error}"
        ) from error

    for current, dirs, files in os.walk(
        worktree_root,
        topdown=True,
        followlinks=False,
        onerror=raise_walk_error,
    ):
        current_path = Path(current)
        remaining_dirs: list[str] = []

        for name in dirs:
            # Skip only the repository's administrative directory at its root.
            if current_path == worktree_root and name.casefold() == ".git":
                continue

            full_path = current_path / name
            relative = full_path.relative_to(worktree_root).as_posix()

            try:
                is_ignored = repo.path_is_ignored(relative)
            except Exception as exc:
                raise RuntimeError(
                    f"Cannot determine whether path is ignored: {relative}"
                ) from exc

            if full_path.is_symlink() or full_path.is_junction():
                # Do not follow directory symlinks or Windows junctions.
                # Treat an ignored link itself as a user path, unless tracked.
                if is_ignored and normalize_repo_path(relative) not in current_tracked:
                    ignored_paths.append(relative)
                continue

            # Do not record an ignored directory as one giant conflict. Its
            # contents must be inspected individually to distinguish tracked
            # placeholders from ignored user files.
            remaining_dirs.append(name)

        dirs[:] = remaining_dirs

        for name in files:
            if current_path == worktree_root and name.casefold() == ".git":
                continue

            relative = (current_path / name).relative_to(worktree_root).as_posix()
            try:
                is_ignored = repo.path_is_ignored(relative)
            except Exception as exc:
                raise RuntimeError(
                    f"Cannot determine whether path is ignored: {relative}"
                ) from exc

            if (
                is_ignored
                and normalize_repo_path(relative) not in current_tracked
            ):
                ignored_paths.append(relative)

    return sorted(set(ignored_paths), key=str.casefold)


def build_tracked_path_index(
    tracked_paths: set[str],
) -> tuple[dict[str, str], list[str]]:
    """Build a case-insensitive lookup index once per Git tree."""
    normalized = {
        normalize_repo_path(path): path
        for path in tracked_paths
    }
    return normalized, sorted(normalized)


def find_conflicting_tracked_path(
    ignored_path: str,
    normalized_paths: dict[str, str],
    ordered_paths: list[str],
) -> str | None:
    """Find one tracked path overlapping an ignored path using indexed lookups."""
    ignored = normalize_repo_path(ignored_path)

    # Check the ignored path itself and every tracked-file ancestor.
    parts = ignored.split("/")
    for index in range(1, len(parts) + 1):
        candidate = "/".join(parts[:index])
        if candidate in normalized_paths:
            return normalized_paths[candidate]

    # Check whether a tracked path exists below the ignored path.
    descendant_prefix = ignored + "/"
    position = bisect_left(ordered_paths, descendant_prefix)
    if (
        position < len(ordered_paths)
        and ordered_paths[position].startswith(descendant_prefix)
    ):
        return normalized_paths[ordered_paths[position]]

    return None


def ensure_no_ignored_path_conflicts(
    repo: pygit2.Repository,
    worktree_root: Path,
    old_commit: pygit2.Commit,
    target_commit: pygit2.Commit,
) -> None:
    """Reject updates that could overwrite ignored data during checkout or rollback."""
    current_paths = collect_tracked_paths(repo, old_commit.tree)
    target_paths = collect_tracked_paths(repo, target_commit.tree)
    ignored_paths = scan_ignored_paths(repo, worktree_root, current_paths)
    if not ignored_paths:
        print("Ignored-path safety check: no ignored, untracked files found.")
        return

    current_index = build_tracked_path_index(current_paths)
    target_index = build_tracked_path_index(target_paths)

    conflicts: list[tuple[str, str, str]] = []
    for ignored_path in ignored_paths:
        for commit_name, path_index in (
            ("current", current_index),
            ("target", target_index),
        ):
            tracked_path = find_conflicting_tracked_path(
                ignored_path, path_index[0], path_index[1]
            )
            if tracked_path is not None:
                conflicts.append((ignored_path, commit_name, tracked_path))

    if conflicts:
        preview = "\n".join(
            f"  - ignored: {ignored_path} | {commit_name} commit tracks: {tracked_path}"
            for ignored_path, commit_name, tracked_path in conflicts[:20]
        )
        suffix = "\n  ..." if len(conflicts) > 20 else ""
        raise RuntimeError(
            "Ignored files or directories conflict with paths in the current or "
            "target ComfyUI commit. The update was stopped to protect user data.\n"
            f"{preview}{suffix}\n"
            "Move or back up the conflicting ignored data yourself, then run the updater again."
        )

    print(
        f"Ignored-path safety check: {len(ignored_paths)} ignored path(s), "
        "no conflicts with current or target commit."
    )


def create_backup_branch(repo: pygit2.Repository, old_commit: pygit2.Commit) -> str:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"backup_before_update_{timestamp}"
    name = base_name
    suffix = 1

    while name in repo.branches.local:
        suffix += 1
        name = f"{base_name}_{suffix}"

    repo.branches.local.create(name, old_commit)
    return name


def resolve_release_tag(repo: pygit2.Repository, version: str) -> pygit2.Commit:
    tag_name = f"v{version}"
    tag_ref = f"refs/tags/{tag_name}"
    try:
        tag_object = repo.revparse_single(tag_ref)
    except (KeyError, ValueError) as exc:
        raise RuntimeError(
            f"Official release tag {tag_name} was not found after fetching."
        ) from exc

    try:
        return tag_object.peel(pygit2.Commit)
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError(f"Tag {tag_name} does not resolve to a commit.") from exc


def fetch_tag(
    repo: pygit2.Repository,
    remote_url: str,
    version: str,
    proxy: str | None = None,
    mirror: str | None = None,
) -> pygit2.Commit:
    """Fetch a release tag through the isolated worker and import it locally."""
    selected_url = resolve_mirror_remote_url(mirror) if mirror is not None else remote_url
    return network_fetch.fetch_release_tag(
        repo, version, remote_url=selected_url, proxy=proxy
    )


def valid_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def classify_network_url(value: str) -> str:
    """Classify a supplied URL using the agreed path-suffix convention."""
    if not valid_http_url(value):
        raise RuntimeError("请输入有效的 HTTP(S) URL。The supplied network URL must be a valid HTTP(S) URL.")

    path = urlparse(value).path
    if path.endswith("/") or path.endswith(".git"):
        return "mirror"
    return "proxy"



def classify_pip_network_url(value: str) -> str:
    """Classify a PyPI mirror by its trailing slash; .git is not a pip index."""
    if not valid_http_url(value):
        raise RuntimeError("请输入有效的 HTTP(S) URL。The supplied network URL must be a valid HTTP(S) URL.")
    return "index" if urlparse(value).path.endswith("/") else "proxy"



def sanitize_artifact_url(url: str) -> str:
    """Strip credential-bearing URL components while retaining the artifact location."""
    parts = urlsplit(url)
    # Remove user-info, query parameters, and fragments. Keep host, port and path.
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def redact_url_credentials(message: str) -> str:
    """Remove URL user-info, query values, and fragments from error text."""
    redacted = re.sub(
        r"(?i)(https?://)[^/\s@]+@",
        r"\1[REDACTED]@",
        message,
    )
    redacted = re.sub(r"([?])[^#\s]*", r"\1[REDACTED]", redacted)
    redacted = re.sub(r"(#)[^\s]*", r"\1[REDACTED]", redacted)
    return redacted

def validate_network_options(
    proxy: str | None = None,
    mirror: str | None = None,
) -> None:
    """Validate explicit CLI network modes without changing their classification."""
    if proxy is not None and mirror is not None:
        raise RuntimeError("请指定 --proxy 或 --mirror 中的一个。Specify either --proxy or --mirror, not both.")
    if proxy is not None and classify_network_url(proxy) != "proxy":
        raise RuntimeError("--proxy URL 不能以 '/' 或 '.git' 结尾。--proxy URL must not end its path with '/' or '.git'.")
    if mirror is not None and classify_network_url(mirror) != "mirror":
        raise RuntimeError("--mirror URL 路径必须以 '/' 或 '.git' 结尾。--mirror URL path must end with '/' or '.git'.")


def resolve_mirror_remote_url(mirror: str) -> str:
    """Resolve a mirror prefix or a complete mirrored repository URL."""
    if urlparse(mirror).path.endswith(".git"):
        return mirror
    if not urlparse(mirror).path.endswith("/"):
        raise RuntimeError("镜像 URL 路径必须以 '/' 或 '.git' 结尾。Mirror URL must end its path with '/' or '.git'.")
    return f"{mirror}https://github.com/Comfy-Org/ComfyUI.git"


def _fetch_with_network_option(repo, remote, version, *, proxy=None, mirror=None):
    if proxy is not None:
        print("正在通过隔离 Git fetch 测试提供的代理…… Testing the supplied proxy using an isolated Git fetch ...")
    elif mirror is not None:
        print("正在通过隔离 Git fetch 测试提供的 GitHub 镜像…… Testing the supplied GitHub mirror using an isolated Git fetch ...")
    return fetch_tag(repo, remote.url, version, proxy=proxy, mirror=mirror)


def obtain_release_tag(repo, remote, version, *, proxy=None, mirror=None, pip_network=None):
    """Fetch in an isolated repository; explicit network options take priority."""
    validate_network_options(proxy, mirror)
    if proxy is not None or mirror is not None:
        mode = "proxy" if proxy is not None else "GitHub mirror"
        try:
            _fetch_with_network_option(repo, remote, version, proxy=proxy, mirror=mirror)
        except Exception as exc:
            raise RuntimeError(
                f"已配置的网络连接失败。Configured {mode} fetch failed: {redact_url_credentials(str(exc))}"
            ) from None
        return resolve_release_tag(repo, version)

    print(f"Fetching official release tag v{version} ...")
    try:
        _fetch_with_network_option(repo, remote, version)
    except Exception as direct_error:
        # Keep the prompt bilingual; the launcher is expected to use a Unicode-capable console.
        prompt = (
            "GitHub 直连失败。请输入代理 URL（末尾不要带斜杠）"
            "或镜像 URL（以 / 或 .git 结尾）；直接按 Enter 取消。 Direct GitHub fetch failed. Enter a proxy URL (no trailing slash) or mirror URL (ending in / or .git), or press Enter to cancel: "
        )
        while True:
            try:
                supplied_url = input(prompt).strip()
            except EOFError:
                supplied_url = ""
            if not supplied_url:
                raise RuntimeError(
                    "GitHub 获取已取消，未修改任何源文件。GitHub fetch was cancelled. No source files were changed. "
                    + redact_url_credentials(str(direct_error))
                ) from None
            try:
                mode = classify_network_url(supplied_url)
            except RuntimeError:
                raise RuntimeError(
                    "请输入有效的 HTTP(S) URL。The supplied network URL must be a valid HTTP(S) URL."
                ) from None
            try:
                if mode == "proxy":
                    _fetch_with_network_option(repo, remote, version, proxy=supplied_url)
                    if pip_network is not None:
                        pip_network.proxy = supplied_url
                else:
                    _fetch_with_network_option(repo, remote, version, mirror=supplied_url)
            except Exception as retry_error:
                label = "proxy" if mode == "proxy" else "GitHub mirror"
                print(
                    f"{label} 连接失败。{label} fetch failed: "
                    f"{redact_url_credentials(str(retry_error))}"
                )
                print("请输入另一个网络 URL，或直接按 Enter 取消。 Enter another network URL, or press Enter to cancel.")
                continue
            return resolve_release_tag(repo, version)
    return resolve_release_tag(repo, version)


def checkout_detached(repo: pygit2.Repository, commit: pygit2.Commit) -> None:
    # checkout_tree() synchronizes the worktree and index. Keep the explicit
    # read/write step before moving HEAD as an additional index synchronization.
    repo.checkout_tree(commit, strategy=pygit2.GIT_CHECKOUT_SAFE)
    index = repo.index
    index.read_tree(commit.tree)
    index.write()
    repo.set_head(commit.id)


def rollback(repo: pygit2.Repository, old_commit: pygit2.Commit) -> None:
    print("Attempting to restore the previous ComfyUI source revision ...")
    # The updater checked that the worktree was clean before starting and
    # created a backup branch before checkout. A failed SAFE checkout can
    # leave the worktree and index partially updated, so rollback must force
    # the old tree back into place before synchronizing the index and HEAD.
    repo.checkout_tree(old_commit, strategy=pygit2.GIT_CHECKOUT_FORCE)
    index = repo.index
    index.read_tree(old_commit.tree)
    index.write()
    repo.set_head(old_commit.id)


def run() -> int:
    args = parse_args()
    if not TAG_PATTERN.fullmatch(args.version):
        raise RuntimeError(
            "Version must be a stable numeric release such as 0.50.0 "
            "(without the leading v)."
        )

    portable_root = Path(args.portable_root).expanduser().resolve()
    comfyui_dir = (portable_root / "ComfyUI").resolve()
    python_exe = portable_root / "python_embeded" / "python.exe"

    if not python_exe.is_file():
        raise RuntimeError(f"ComfyUI Portable Python was not found: {python_exe}")
    if not (comfyui_dir / ".git").exists():
        raise RuntimeError(f"ComfyUI Git repository was not found: {comfyui_dir}")

    current_version = read_version(comfyui_dir)
    target_version = args.version
    if current_version == target_version:
        print(f"ComfyUI is already at v{target_version}; nothing to do.")
        return 0

    print(f"Current ComfyUI version: v{current_version}")
    print(f"Target ComfyUI version:  v{target_version}")
    print("Python environment and installed packages will not be modified.")

    repo = pygit2.Repository(str(comfyui_dir))
    remote = ensure_official_repository(repo)
    ensure_no_tracked_changes(repo)

    if repo.head_is_unborn:
        raise RuntimeError("The ComfyUI repository has no current commit.")

    old_commit = repo[repo.head.target].peel(pygit2.Commit)

    # Network access happens before creating a backup branch or touching the worktree.
    # A failed fetch must never trigger a source rollback.
    target_commit = obtain_release_tag(
        repo, remote, target_version, proxy=args.proxy, mirror=args.mirror
    )

    # Check both revisions before creating a rollback branch or touching the worktree.
    # FORCE rollback can overwrite ignored files if either tree tracks an overlapping path.
    ensure_no_ignored_path_conflicts(repo, comfyui_dir, old_commit, target_commit)

    backup_branch = create_backup_branch(repo, old_commit)
    print(f"Rollback branch created: {backup_branch}")

    try:
        print(f"Checking out v{target_version} ...")
        checkout_detached(repo, target_commit)

        installed_version = read_version(comfyui_dir)
        if installed_version != target_version:
            raise RuntimeError(
                "Version verification failed after checkout: "
                f"expected {target_version}, found {installed_version}."
            )

        print("Source update completed successfully.")
        print(f"ComfyUI version: v{installed_version}")
        print(f"Commit: {target_commit.id}")
        print(f"Rollback branch: {backup_branch}")
        print("No pip command was run; installed Python packages were left untouched.")
        return 0

    except Exception:
        try:
            rollback(repo, old_commit)
            print("The previous source revision has been restored.")
        except Exception as rollback_error:
            print(
                "WARNING: Automatic rollback could not be completed.\n"
                f"Rollback error: {rollback_error}\n"
                f"Preserved rollback branch: {backup_branch}"
            )
        raise


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except Exception as exc:
        print(f"\nUPDATE FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)

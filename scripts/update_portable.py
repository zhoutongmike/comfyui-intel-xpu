"""Production orchestration for a transactional ComfyUI Portable update.

The updater stages and verifies every target and rollback wheel before it lets
the transaction coordinator modify the ComfyUI worktree or Python environment.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import platform
import subprocess
import shutil
import sys
from datetime import datetime, timezone
from importlib import metadata
from uuid import uuid4
from pathlib import Path

import pygit2
from pip._vendor.packaging.utils import canonicalize_name

# Running this file directly places scripts/ rather than the Portable root on sys.path.
# Add the parent so the updater can consistently import its sibling modules.
_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

from scripts.dependency_transaction_adapter import DependencyTransactionAdapter
from scripts.dependency_update import (
    load_runtime_manifest,
    verify_installed_versions,
    write_requirement_plan,
)
from scripts.installed_artifacts import collect_installed_artifacts, load_managed_artifact_baseline
from scripts.managed_baseline import (
    build_managed_artifact_baseline,
    managed_baseline_digest,
    read_managed_artifact_baseline_payload,
)
from scripts.source_update_adapter import (
    build_source_update_operations,
    cleanup_stale_preflight_scratch,
    prepare_source_update,
    prepare_source_update_read_only,
)
from scripts.transaction_coordinator import recover_transaction, run_transaction, updater_lock
from scripts.pip_network import PipNetworkConfig
from scripts.update_comfyui import classify_pip_network_url, redact_url_credentials, sanitize_artifact_url
from scripts.transaction_preparation import (
    build_pip_connectivity_command,
    build_pip_download_command,
    build_pip_dry_run_command,
    build_rollback_commands,
    write_artifact_requirement_files,
)
from scripts.update_transaction import (
    build_transaction_plan_from_environment,
    load_transaction_journal,
    verify_install_artifacts,
    verify_rollback_artifacts,
)


class PipNetworkOperationError(RuntimeError):
    """A pip online operation failed because its network connection failed."""


class PipNetworkConfigurationCancelled(RuntimeError):
    """The user cancelled proxy/index configuration after a failed probe."""


def _looks_like_pip_network_failure(output: str) -> bool:
    markers = (
        "connectionerror", "connection refused", "connection reset",
        "connection timed out", "connecttimeout", "readtimeout",
        "proxyerror", "name or service not known", "temporary failure in name resolution",
        "could not resolve", "network is unreachable", "remote end closed connection",
        "remotedisconnected", "could not fetch url", "tls/ssl",
        "sslerror", "certificate verify failed",
        "winerror 10061", "winerror 10060", "winerror 11001",
        "errno 111", "errno 113", "errno 101",
    )
    lowered = output.casefold()
    return any(marker in lowered for marker in markers)


def _run_command(
    command: list[str], *, label: str, network_operation: bool = False
) -> subprocess.CompletedProcess:
    """Run a child process and include its captured output in failures."""
    print(f"\\n[{label}]")
    safe_command = [redact_url_credentials(part) for part in command]
    print(" ".join(f'"{part}"' if " " in part else part for part in safe_command))
    result = subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.stdout:
        safe_output = redact_url_credentials(result.stdout)
        print(safe_output, end="" if safe_output.endswith("\\n") else "\\n")
    if result.returncode:
        message = f"{label} failed with exit code {result.returncode}."
        if network_operation and _looks_like_pip_network_failure(result.stdout or ""):
            raise PipNetworkOperationError(message)
        raise RuntimeError(message)
    return result


def _portable_paths(portable_root: Path) -> tuple[Path, Path, Path]:
    root = portable_root.expanduser().resolve()
    python_exe = root / "python_embeded" / "python.exe"
    comfyui_dir = root / "ComfyUI"
    if not python_exe.is_file():
        raise RuntimeError(f"ComfyUI Portable Python was not found: {python_exe}")
    if not comfyui_dir.is_dir():
        raise RuntimeError(f"ComfyUI directory was not found: {comfyui_dir}")
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise RuntimeError("The XPU Portable updater currently supports Windows x64 only.")
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError(
            f"Expected Portable Python 3.13, found {platform.python_version()}."
        )
    try:
        running_python = Path(sys.executable).resolve()
        expected_python = python_exe.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError("Cannot safely resolve the running Portable Python executable.") from exc
    if running_python != expected_python:
        raise RuntimeError(
            "Updater must run inside the selected ComfyUI Portable interpreter; "
            f"expected {expected_python}, running {running_python}."
        )
    return root, python_exe, comfyui_dir


def _target_requirements_text(comfyui_dir: Path, source_record: dict) -> str:
    """Read requirements.txt from the fetched target commit, not the old worktree."""
    repo = pygit2.Repository(str(comfyui_dir))
    try:
        commit = repo[pygit2.Oid(hex=source_record["target_commit"])].peel(pygit2.Commit)
        blob = commit.tree["requirements.txt"]
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError(
            "The target ComfyUI commit does not contain a root requirements.txt."
        ) from exc
    try:
        return blob.data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuntimeError("Target ComfyUI requirements.txt is not valid UTF-8.") from exc


def _installed_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for dist in metadata.distributions():
        raw_name = dist.metadata.get("Name")
        if not raw_name:
            raise RuntimeError("An installed Python distribution has no Name metadata.")
        name = canonicalize_name(raw_name)
        if name in versions:
            raise RuntimeError(f"Duplicate installed distribution metadata: {name}")
        versions[name] = dist.version
    return versions


def _build_baseline_candidate(old_payload: dict | None, plan: dict, bundle_version: str) -> dict:
    """Merge newly verified updater-installed wheels into the existing baseline."""
    artifacts = {
        item["name"]: dict(item)
        for item in (old_payload or {}).get("artifacts", [])
    }
    for item in plan.get("install", []):
        artifacts[item["name"]] = {
            "name": item["name"],
            "version": item["version"],
            "filename": item["artifact_filename"],
            "url": item["artifact_url"],
            "sha256": item["artifact_sha256"],
        }
    return build_managed_artifact_baseline(
        list(artifacts.values()),
        bundle_version=bundle_version,
    )


def _expected_rollback_hashes(plan: dict) -> dict[str, str]:
    return {
        item["name"]: item["previous_artifact_sha256"]
        for item in plan.get("install", [])
        if item.get("previous_version") is not None
        and item.get("previous_artifact_sha256") is not None
    }


def _verify_dependency_state(
    plan: dict,
    manifest: dict,
    *,
    expect_old: bool = False,
) -> None:
    current = _installed_versions()
    protected_errors = verify_installed_versions(manifest, current)
    if protected_errors:
        raise RuntimeError(
            "Protected XPU runtime verification failed: " + "; ".join(protected_errors)
        )

    for item in plan.get("install", []):
        name = item["name"]
        expected = item["previous_version"] if expect_old else item["version"]
        actual = current.get(name)
        if expected is None:
            if actual is not None:
                raise RuntimeError(
                    f"Rollback verification failed: newly introduced package {name} "
                    f"remains installed at {actual}."
                )
        elif actual != expected:
            stage = "rollback" if expect_old else "post-install"
            raise RuntimeError(
                f"{stage} verification failed for {name}: expected {expected}, found {actual}."
            )


def _rollback_callback(
    python_exe: Path,
    plan: dict,
    rollback_requirements: Path,
    rollback_dir: Path,
    manifest: dict,
):
    """Build an idempotent dependency rollback callback from journaled paths."""
    def rollback_dependencies() -> None:
        current = _installed_versions()
        new_to_remove = []
        for name in sorted(plan.get("newly_introduced", [])):
            actual = current.get(name)
            if actual is None:
                continue
            expected_new = next(
                item["version"] for item in plan["install"] if item["name"] == name
            )
            if actual != expected_new:
                raise RuntimeError(
                    f"Refusing to uninstall {name}: expected transaction version "
                    f"{expected_new}, found {actual}."
                )
            new_to_remove.append(name)

        commands = build_rollback_commands(
            python_exe, plan, rollback_requirements, rollback_dir
        )
        if new_to_remove:
            uninstall = [
                str(python_exe), "-m", "pip", "uninstall",
                "--disable-pip-version-check", "--yes", *new_to_remove,
            ]
            _run_command(uninstall, label="Remove newly introduced dependencies")

        # Reinstalling a hash-verified wheel with --force-reinstall is safe to
        # repeat after interruption; the command is deliberately idempotent.
        restore = next(
            (command for command in commands if command[3] == "install"),
            None,
        )
        if restore is not None:
            _run_command(restore, label="Restore exact previous dependency wheels")

        _verify_dependency_state(plan, manifest, expect_old=True)
        _run_command(
            [str(python_exe), "-m", "pip", "check"],
            label="Verify dependency consistency after rollback",
        )

    return rollback_dependencies


def _build_baseline_commit(
    baseline_path: Path,
    old_payload: dict | None,
    new_payload: dict,
) -> dict:
    return {
        "path": str(baseline_path.resolve()),
        "old_payload": old_payload,
        "old_sha256": managed_baseline_digest(old_payload) if old_payload is not None else None,
        "new_payload": new_payload,
        "new_sha256": managed_baseline_digest(new_payload),
    }


def _transaction_child_path(value: object, transaction_dir: Path, label: str) -> Path:
    """Resolve a journaled path and refuse paths outside its transaction directory."""
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"Transaction journal has no valid {label} path.")
    candidate = Path(value)
    if not candidate.is_absolute() or ".." in candidate.parts:
        raise RuntimeError(f"Transaction journal has an unsafe {label} path.")
    try:
        resolved = candidate.resolve(strict=False)
        parent = transaction_dir.resolve(strict=True)
        resolved.relative_to(parent)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(
            f"Transaction journal {label} path escapes its transaction directory."
        ) from exc
    return resolved


def _validate_recovery_artifact_inputs(
    journal: dict,
    info: dict,
    transaction_dir: Path,
) -> tuple[Path, Path]:
    """Bind rollback files to the journal plan and the transaction's own directory."""
    requirements_path = _transaction_child_path(
        info.get("rollback_requirements_file"), transaction_dir,
        "rollback requirements file",
    )
    artifact_dir = _transaction_child_path(
        info.get("rollback_artifact_dir"), transaction_dir,
        "rollback artifact directory",
    )
    if not requirements_path.is_file() or not artifact_dir.is_dir():
        raise RuntimeError("Transaction rollback requirements or wheel directory is missing.")

    expected_lines = []
    for item in journal.get("install", []):
        previous = item.get("previous_version")
        if previous is None:
            continue
        digest = item.get("previous_artifact_sha256")
        if not isinstance(digest, str):
            raise RuntimeError(
                f"Transaction journal is missing the original wheel hash for {item['name']}."
            )
        expected_lines.append(
            f"{item['name']}=={previous} --hash=sha256:{digest}"
        )
    expected_text = "".join(line + "\\n" for line in sorted(expected_lines))
    try:
        actual_text = requirements_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RuntimeError("Cannot read the transaction rollback requirements file.") from exc
    if actual_text != expected_text:
        raise RuntimeError(
            "Rollback requirements file does not match the immutable transaction journal."
        )
    return requirements_path, artifact_dir


def _recover_pending_transactions(
    state_dir: Path,
    portable_root: Path,
    python_exe: Path,
    manifest: dict,
    baseline_path: Path,
) -> None:
    transaction_root = state_dir / "transactions"
    if not transaction_root.exists():
        return

    for journal_path in sorted(transaction_root.glob("*/journal.json")):
        journal = load_transaction_journal(journal_path)
        if journal["phase"] in {"verified", "rolled_back"}:
            continue
        info = journal.get("metadata", {})
        required = {
            "source_update",
            "rollback_requirements_file",
            "rollback_artifact_dir",
        }
        if not required.issubset(info):
            raise RuntimeError(
                f"Cannot safely recover transaction with incomplete metadata: {journal_path}"
            )

        plan = journal
        transaction_dir = journal_path.parent
        rollback_requirements, rollback_dir = _validate_recovery_artifact_inputs(
            journal, info, transaction_dir
        )
        verified_rollback = verify_rollback_artifacts(
            plan["rollback_requirements"],
            rollback_dir,
            _expected_rollback_hashes(plan),
        )
        source_ops = build_source_update_operations(
            info["source_update"],
            expected_portable_root=portable_root,
        )
        rollback_dependencies = _rollback_callback(
            python_exe, plan, rollback_requirements, rollback_dir, manifest
        )
        print(f"Recovering interrupted transaction: {journal_path}")
        outcome = recover_transaction(
            journal_path,
            rollback_dependencies=rollback_dependencies,
            rollback_source=source_ops.rollback_source,
            expected_baseline_path=baseline_path,
        )
        print(f"Recovery result: {outcome}")
        if outcome == "verified":
            raise RuntimeError(
                "A previously interrupted update completed its baseline commit. "
                "Review the recovered environment, then run the updater again if another update is needed."
            )


def _ensure_pip_connectivity(
    python_exe: Path,
    network: PipNetworkConfig,
) -> None:
    """Probe the effective PyPI index and let the user configure one override."""
    def probe() -> None:
        _run_command(
            build_pip_connectivity_command(python_exe, network),
            label="Test PyPI connectivity",
            network_operation=True,
        )

    try:
        probe()
        return
    except PipNetworkOperationError as direct_error:
        print("PyPI 连通性测试失败。PyPI connectivity test failed: " + redact_url_credentials(str(direct_error)))

    while True:
        try:
            supplied_url = input(
                "请输入代理 URL（路径不以 / 或 .git 结尾）或 PyPI 镜像 URL（路径以 / 结尾），直接按 Enter 取消。 Enter a proxy URL (path must not end in / or .git) or a PyPI mirror URL (path must end in /), or press Enter to cancel: "
            ).strip()
        except EOFError:
            supplied_url = ""
        if not supplied_url:
            raise PipNetworkConfigurationCancelled(
                "PyPI 连接配置已取消。PyPI connectivity configuration was cancelled."
            ) from None
        try:
            mode = classify_pip_network_url(supplied_url)
        except RuntimeError:
            print("请输入有效的 HTTP(S) 代理或 PyPI 镜像 URL。Enter a valid HTTP(S) proxy or PyPI mirror URL.")
            continue
        if mode == "proxy":
            network.proxy = supplied_url
        else:
            network.index_url = supplied_url
        try:
            probe()
            return
        except PipNetworkOperationError as exc:
            print("PyPI 连通性测试失败。PyPI connectivity test failed: " + redact_url_credentials(str(exc)))
            continue


def _sanitize_pip_report(report: dict) -> dict:
    """Return a report copy with credential-bearing artifact URLs redacted."""
    sanitized = dict(report)
    install = []
    for entry in report.get("install", []):
        if not isinstance(entry, dict):
            install.append(entry)
            continue
        safe_entry = dict(entry)
        download_info = safe_entry.get("download_info")
        if isinstance(download_info, dict):
            safe_download_info = dict(download_info)
            url = safe_download_info.get("url")
            if isinstance(url, str):
                safe_download_info["url"] = sanitize_artifact_url(url)
            safe_entry["download_info"] = safe_download_info
        install.append(safe_entry)
    sanitized["install"] = install
    return sanitized


def _write_sanitized_pip_report(report_path: Path, report: dict) -> None:
    """Persist a sanitized pip report as valid JSON with a trailing newline."""
    safe_report = _sanitize_pip_report(report)
    report_path.write_text(
        json.dumps(safe_report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _sanitize_plan_artifact_urls(plan: dict) -> None:
    """Remove URL user-info, query strings, and fragments before persistence."""
    for item in plan.get("install", []):
        url = item.get("artifact_url")
        if isinstance(url, str):
            item["artifact_url"] = sanitize_artifact_url(url)


def _remove_temporary_requirement_file(path: Path) -> None:
    """Remove the credential-bearing target requirement file after pip use."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(
            "Could not remove the temporary target artifact requirement file."
        ) from exc



@contextmanager
def _owned_transaction_preparation(
    transaction_dir: Path,
    journal_path: Path,
    *,
    preflight_only: bool,
):
    """Remove only this attempt's directory unless it contains durable output.

    The journal is the authoritative boundary: once published, transaction
    recovery owns the directory and its rollback artifacts. A completed
    read-only preflight report is also a user-facing output and is retained.
    """
    transaction_dir.mkdir(parents=True, exist_ok=False)
    try:
        yield
    finally:
        preserve_directory = journal_path.exists() or (
            preflight_only and (transaction_dir / "preflight-report.json").is_file()
        )
        if not preserve_directory:
            try:
                shutil.rmtree(transaction_dir)
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(
                    "Warning: could not clean this updater-owned preparation directory; "
                    f"it will be left for later cleanup: {transaction_dir} ({exc})"
                )


def _prepare_source_stage(
    portable_root: Path,
    comfyui_dir: Path,
    target_version: str,
    state_dir: Path,
    *,
    preflight_only: bool,
    proxy: str | None,
    mirror: str | None,
    pip_network: PipNetworkConfig,
) -> tuple[dict, str]:
    """Resolve and validate the target release without mutating user state."""
    if preflight_only:
        cleanup_stale_preflight_scratch(state_dir)
        source_record, requirements_text = prepare_source_update_read_only(
            portable_root,
            target_version,
            state_dir / f".preflight-git-{uuid4().hex}",
            proxy=proxy,
            mirror=mirror,
            pip_network=pip_network,
        )
    else:
        source_record = prepare_source_update(
            portable_root, target_version, proxy=proxy, mirror=mirror,
            pip_network=pip_network,
        )
        requirements_text = _target_requirements_text(comfyui_dir, source_record)
    return source_record, requirements_text


def _prepare_source_stage_with_retry(*args, **kwargs) -> tuple[dict, str]:
    """Retry only a configured GitHub network fetch before any transaction mutation."""
    while True:
        try:
            return _prepare_source_stage(*args, **kwargs)
        except RuntimeError as exc:
            message = str(exc)
            is_configured_network_failure = (
                "Configured proxy fetch failed:" in message
                or "Configured GitHub mirror fetch failed:" in message
            )
            if not is_configured_network_failure:
                raise

            print(message)
            try:
                choice = input(
                    "网络连接失败，重新执行当前阶段(Y)或退出(N)。 Network connection failed. Retry the current stage (Y) or exit (N): "
                ).strip().casefold()
            except EOFError:
                choice = "n"

            if choice == "y":
                print("正在重新执行源码准备阶段…… Retrying the source preparation stage only ...")
                continue
            if choice == "n" or not choice:
                raise RuntimeError(
                    "源码准备阶段已取消，尚未开始事务修改。Source preparation stage was cancelled. No transaction mutation was started."
                ) from None
            print("请输入 Y 或 N。Please enter Y or N.")


@contextmanager
def _prepare_dependency_stage(
    python_exe: Path, target_version: str, manifest_path: Path, manifest: dict,
    state_dir: Path, source_record: dict, requirements_text: str,
    managed_baseline: dict, *, preflight_only: bool,
    pip_network: PipNetworkConfig,
):
    """Prepare and verify dependency artifacts, keeping owned resources alive through execution."""
    transaction_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        + f"-{source_record['target_version'].replace('.', '-')}"
    )
    transaction_dir = state_dir / "transactions" / transaction_id
    staging_dir = transaction_dir / "staging"
    target_dir = transaction_dir / "target-wheels"
    rollback_dir = transaction_dir / "rollback-wheels"
    report_path = transaction_dir / "pip-install-report.json"
    with _owned_transaction_preparation(
        transaction_dir, transaction_dir / "journal.json",
        preflight_only=preflight_only,
    ):
        _ensure_pip_connectivity(python_exe, pip_network)
        filtered_requirements, constraints_file, removed = write_requirement_plan(
            requirements_text,
            manifest_path,
            staging_dir,
        )
        if removed:
            print("Protected requirements omitted from upstream plan: " + ", ".join(removed))

        dry_run = build_pip_dry_run_command(
            python_exe, filtered_requirements, constraints_file, report_path, pip_network
        )
        _run_command(
            dry_run,
            label="Resolve target ComfyUI dependencies (dry-run)",
            network_operation=True,
        )
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            if not isinstance(report, dict):
                raise json.JSONDecodeError("pip report root must be an object", "", 0)
            _write_sanitized_pip_report(report_path, report)
        except (OSError, json.JSONDecodeError) as exc:
            try:
                report_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise RuntimeError("pip did not produce a valid, safely stored install report.") from exc

        plan = build_transaction_plan_from_environment(
            report,
            managed_baseline=managed_baseline,
        )
        from scripts.transaction_preparation import validate_preparation_plan
        if preflight_only and plan.get("rollback_blockers"):
            report = {
                "schema_version": 1, "mode": "preflight-only", "result": "blocked",
                "source": {"current_version": source_record["old_version"], "target_version": source_record["target_version"], "current_commit": source_record["old_commit"], "target_commit": source_record["target_commit"]},
                "installed_versions": plan.get("installed_versions", {}),
                "planned_install": [
                    {**item, "artifact_url": sanitize_artifact_url(item["artifact_url"])}
                    for item in plan.get("install", [])
                ],
                "rollback_blockers": sorted(plan["rollback_blockers"]),
                "target_wheels_verified": 0, "rollback_wheels_verified": 0,
                "note": "No source checkout or Python package installation was performed.",
            }
            report_path = transaction_dir / "preflight-report.json"
            report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print("Preflight blocked by missing exact rollback provenance: " + ", ".join(report["rollback_blockers"]))
            print(f"Preflight report: {report_path}")
            yield {"preflight_only": True}
            return
        validate_preparation_plan(plan, manifest)

        target_requirements, rollback_requirements = write_artifact_requirement_files(
            plan, manifest, staging_dir
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        rollback_dir.mkdir(parents=True, exist_ok=True)

        try:
            if plan["install"]:
                _run_command(
                    build_pip_download_command(
                        python_exe, target_requirements, target_dir, pip_network
                    ),
                    label="Download target dependency wheels",
                    network_operation=True,
                )
        finally:
            # The exact report URLs are needed only until the target wheels have
            # been downloaded. Never carry credential-bearing URLs into the journal.
            _sanitize_plan_artifact_urls(plan)
            _remove_temporary_requirement_file(target_requirements)

        verified_targets = verify_install_artifacts(plan, target_dir)
        print(f"Verified target wheels: {len(verified_targets)}")

        if plan["rollback_requirements"]:
            _run_command(
                build_pip_download_command(python_exe, rollback_requirements, rollback_dir, pip_network),
                label="Download exact rollback dependency wheels",
                network_operation=True,
            )
        rollback_artifacts = verify_rollback_artifacts(
            plan["rollback_requirements"],
            rollback_dir,
            _expected_rollback_hashes(plan),
        )
        print(f"Verified rollback wheels: {len(rollback_artifacts)}")

        # Confirm that all pinned XPU components are still intact immediately
        # before the transaction is allowed to mutate the source or environment.
        installed_now = _installed_versions()
        protected_errors = verify_installed_versions(manifest, installed_now)
        if protected_errors:
            raise RuntimeError(
                "Protected XPU runtime changed during preparation: " + "; ".join(protected_errors)
            )

        if preflight_only:
            report = {
                "schema_version": 1, "mode": "preflight-only", "result": "ready",
                "source": {"current_version": source_record["old_version"], "target_version": source_record["target_version"], "current_commit": source_record["old_commit"], "target_commit": source_record["target_commit"]},
                "installed_versions": plan.get("installed_versions", {}),
                "planned_install": plan.get("install", []), "rollback_blockers": [],
                "target_wheels_verified": len(verified_targets),
                "rollback_wheels_verified": len(rollback_artifacts),
                "note": "No source checkout or Python package installation was performed.",
            }
            report_path = transaction_dir / "preflight-report.json"
            report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print("Preflight result: READY")
            print(f"Preflight report: {report_path}")
            yield {"preflight_only": True}
            return
        yield {
            "preflight_only": False,
            "transaction_dir": transaction_dir,
            "target_dir": target_dir,
            "rollback_dir": rollback_dir,
            "rollback_requirements": rollback_requirements,
            "rollback_artifacts": rollback_artifacts,
            "plan": plan,
        }

@contextmanager
def _prepare_dependency_stage_with_retry(*args, **kwargs):
    """Retry only dependency preparation after a classified pip network failure.

    Each failed attempt exits its preparation context first, allowing its
    unjournaled, updater-owned directory to be cleaned before the next attempt.
    The already completed source-stage result is passed through unchanged.
    """
    while True:
        stage = _prepare_dependency_stage(*args, **kwargs)
        try:
            prepared = stage.__enter__()
        except PipNetworkOperationError as exc:
            print(str(exc))
            while True:
                try:
                    choice = input(
                        "网络连接失败，重新执行当前阶段(Y)或退出(N)。 Network connection failed. Retry the current stage (Y) or exit (N): "
                    ).strip().casefold()
                except EOFError:
                    choice = "n"

                if choice == "y":
                    print("正在重新执行依赖准备阶段…… Retrying the dependency preparation stage only ...")
                    break
                if choice == "n" or not choice:
                    raise RuntimeError(
                        "依赖准备阶段已取消，尚未开始事务修改。Dependency preparation stage was cancelled. "
                        "No transaction mutation was started."
                    ) from None
                print("请输入 Y 或 N。Please enter Y or N.")
            continue

        try:
            yield prepared
        except BaseException:
            stage.__exit__(*sys.exc_info())
            raise
        else:
            stage.__exit__(None, None, None)
        return


def _prepare_and_run_update(
    portable_root: Path,
    python_exe: Path,
    comfyui_dir: Path,
    target_version: str,
    manifest_path: Path,
    manifest: dict,
    state_dir: Path,
    baseline_path: Path,
    *,
    preflight_only: bool = False,
    proxy: str | None = None,
    mirror: str | None = None,
    pip_network: PipNetworkConfig | None = None,
) -> None:
    pip_network = pip_network or PipNetworkConfig()
    print(f"Current Portable Python: {python_exe}")
    print(f"ComfyUI target release: v{target_version}")

    old_payload = read_managed_artifact_baseline_payload(baseline_path)
    managed_baseline = (
        load_managed_artifact_baseline(baseline_path)
        if old_payload is not None
        else {}
    )

    source_record, requirements_text = _prepare_source_stage_with_retry(
        portable_root, comfyui_dir, target_version, state_dir,
        preflight_only=preflight_only, proxy=proxy, mirror=mirror,
        pip_network=pip_network,
    )
    print(
        "Source preflight complete: "
        f"v{source_record['old_version']} -> v{source_record['target_version']}"
    )
    with _prepare_dependency_stage_with_retry(
        python_exe, target_version, manifest_path, manifest, state_dir,
        source_record, requirements_text, managed_baseline,
        preflight_only=preflight_only, pip_network=pip_network,
    ) as prepared:
        if prepared["preflight_only"]:
            return
        transaction_dir = prepared["transaction_dir"]
        target_dir = prepared["target_dir"]
        rollback_dir = prepared["rollback_dir"]
        rollback_requirements = prepared["rollback_requirements"]
        rollback_artifacts = prepared["rollback_artifacts"]
        plan = prepared["plan"]
        source_ops = build_source_update_operations(
            source_record,
            expected_portable_root=portable_root,
        )
        dependency_adapter = DependencyTransactionAdapter(python_exe, target_dir)
        rollback_callback = _rollback_callback(
            python_exe, plan, rollback_requirements, rollback_dir, manifest
        )

        def dependency_install() -> None:
            dependency_adapter.install(plan)

        def verify() -> None:
            source_ops.verify()
            _verify_dependency_state(plan, manifest)
            _run_command(
                [str(python_exe), "-m", "pip", "check"],
                label="Verify installed dependency consistency",
            )

        baseline_commit = None
        if plan["install"]:
            candidate = _build_baseline_candidate(
                old_payload, plan, bundle_version="0.1.0"
            )
            baseline_commit = _build_baseline_commit(
                baseline_path, old_payload, candidate
            )

        metadata_record = {
            "source_update": source_record,
            "portable_root": str(portable_root),
            "target_version": target_version,
            "manifest_path": str(manifest_path.resolve()),
            "rollback_requirements_file": str(rollback_requirements.resolve()),
            "rollback_artifact_dir": str(rollback_dir.resolve()),
            "target_artifact_dir": str(target_dir.resolve()),
        }

        print(
            f"Prepared transaction: {len(plan['install'])} package(s) to install, "
            f"{len(plan['rollback_requirements'])} package(s) to restore on rollback."
        )
        outcome = run_transaction(
            transaction_dir / "journal.json",
            plan,
            source_update=source_ops.source_update,
            dependency_install=dependency_install,
            verify=verify,
            rollback_dependencies=rollback_callback,
            rollback_source=source_ops.rollback_source,
            rollback_artifacts=rollback_artifacts,
            metadata=metadata_record,
            baseline_commit=baseline_commit,
            expected_baseline_path=baseline_path if baseline_commit else None,
        )
        print(f"Update transaction result: {outcome}")
        print(f"Transaction journal: {transaction_dir / 'journal.json'}")
        print(f"Rollback branch: {source_record['backup_branch']}")
        if outcome != "verified":
            raise RuntimeError(f"Update did not reach the verified state: {outcome}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safely update ComfyUI Portable source and Python dependencies."
    )
    parser.add_argument("--portable-root", type=Path, required=True)
    parser.add_argument("--version", required=True, help="Official ComfyUI release, e.g. 0.50.0")
    parser.add_argument("--preflight-only", action="store_true", help="Resolve and verify update/rollback artifacts without changing source or installed packages.")
    network_group = parser.add_mutually_exclusive_group()
    network_group.add_argument(
        "--proxy", help="HTTP(S) proxy URL; its path must not end with '/' or '.git'."
    )
    network_group.add_argument(
        "--mirror", help="GitHub mirror URL; its path must end with '/' or '.git'."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "compatibility" / "xpu-runtime.json",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Persistent updater state directory (defaults inside Portable root).",
    )
    return parser.parse_args()


def run() -> int:
    args = parse_args()
    from scripts.update_comfyui import validate_network_options
    validate_network_options(getattr(args, "proxy", None), getattr(args, "mirror", None))
    portable_root, python_exe, comfyui_dir = _portable_paths(args.portable_root)
    manifest_path = args.manifest.expanduser().resolve()
    manifest = load_runtime_manifest(manifest_path)
    if manifest["target"]["architecture"] != "x86_64":
        raise RuntimeError("The XPU runtime manifest does not target x86_64.")
    if manifest["target"]["python_abi"] != "cp313":
        raise RuntimeError("The XPU runtime manifest does not target CPython 3.13.")

    state_dir = (
        args.state_dir.expanduser().resolve()
        if args.state_dir is not None
        else portable_root / ".comfyui-intel-xpu-updater"
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    baseline_path = state_dir / "managed-artifact-baseline.json"

    # One lock per Portable root covers recovery, all preparation work, and
    # transaction execution. It must not depend on --state-dir, which is
    # user-configurable and could otherwise permit concurrent updates.
    with updater_lock(portable_root):
        # The updater must never start a new transaction while an older one needs
        # recovery. Recovery uses only journaled paths and exact recorded artifacts.
        if not args.preflight_only:
            _recover_pending_transactions(
                state_dir, portable_root, python_exe, manifest, baseline_path
            )
        _prepare_and_run_update(
            portable_root,
            python_exe,
            comfyui_dir,
            args.version,
            manifest_path,
            manifest,
            state_dir,
            baseline_path,
            preflight_only=args.preflight_only,
            proxy=getattr(args, "proxy", None),
            mirror=getattr(args, "mirror", None),
            pip_network=PipNetworkConfig(proxy=getattr(args, "proxy", None)),
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except Exception as exc:
        print(f"\\nUPDATE FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)

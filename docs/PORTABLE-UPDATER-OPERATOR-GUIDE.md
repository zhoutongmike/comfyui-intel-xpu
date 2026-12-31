# ComfyUI Portable Transactional Updater — Operator Guide

This guide describes the Windows x64 / CPython 3.13 updater in this repository. It updates a ComfyUI Portable checkout and its Python dependencies as one journaled transaction.

## 1. Scope and safety

- Supported target: Windows x64, CPython 3.13, using the selected Portable installation's own embedded Python.
- The runtime manifest currently targets Intel Arc BMG and pins the tested XPU stack. Do not casually edit compatibility/xpu-runtime.json or bypass its protected-package checks.
- The updater stages and verifies target and rollback artifacts before package installation. It uses a transaction journal and recovery/rollback machinery.
- Run against a disposable copy first if the target installation contains irreplaceable work. Do not run two updater instances against the same Portable root.
- Close ComfyUI and other processes that may modify its checkout or embedded Python environment before updating.

The updater validates that the interpreter executing it is exactly:

    <portable-root>\python_embeded\python.exe

Using system Python, a different Portable's Python, or another Python version is rejected. The current implementation supports Windows x64 and Python 3.13 only.

## 2. Run an update

Check out this repository and run the command from its repository root. Replace the example Portable path and target version:

    & "C:\ComfyUI_windows_portable\python_embeded\python.exe" -s ".\scripts\update_portable.py" --portable-root "C:\ComfyUI_windows_portable" --version "0.50.0"

Important:
- The Python executable in the command must belong to the target Portable, not the updater repository or system Python.
- The script path and default manifest are resolved from the updater repository checkout.
- --portable-root must point to the Portable root containing both python_embeded\python.exe and ComfyUI\.
- Select an official ComfyUI release version. The source updater validates the release tag and target tree.

Optional arguments:

| Argument | Purpose |
| --- | --- |
| --proxy URL | Temporary HTTP(S) proxy for GitHub and pip network operations during this run. |
| --mirror URL | Temporary GitHub acceleration mirror; affects GitHub fetches only. |
| --manifest PATH | Runtime compatibility manifest. Defaults to compatibility\xpu-runtime.json in this repository. |
| --state-dir PATH | Persistent updater state directory. Defaults to <portable-root>\.comfyui-intel-xpu-updater. |
| --preflight-only | Resolve and verify source, target, and rollback artifacts without changing the ComfyUI source checkout or installed packages. |

--proxy and --mirror are mutually exclusive. URL suffix classification is intentional:
- Proxy URL path must not end in / or .git.
- GitHub mirror URL path must end in / or .git.

Do not add credentials to screenshots or public logs. The updater redacts URL credentials in its diagnostics and persisted artifact reports, but treat the state directory as operational data.

## 3. Network behavior

The default behavior is direct access:
- GitHub source operations use the official GitHub source.
- pip uses the configured/default PyPI index.

There is no silent regional mirror selection, automatic mirror ranking, or automatic cross-fallback.

### Proxy

A proxy selected with --proxy, or selected interactively after a connection failure, applies to both GitHub and pip for the current updater run. It is transient: the updater does not write it to global Git/pip configuration, permanent environment variables, transaction journals, or reports.

### GitHub mirror

A GitHub mirror applies only to GitHub fetches. It is not used for pip. A direct GitHub failure prompts for a proxy or GitHub mirror; the selected mode is tested and used explicitly.

### PyPI mirror

A PyPI mirror applies only to pip. There is no PyPI-mirror CLI argument: if the PyPI connectivity probe fails, the updater prompts for either an HTTP(S) proxy or a PyPI mirror URL. A proxy is shared with GitHub and pip; a PyPI mirror changes pip only. Press Enter at the prompt to cancel.

The updater probes pip connectivity before dependency installation, including when a proxy was already selected for GitHub. A failed configured connection offers the current-stage retry/exit interaction; it does not silently switch to another network mode.

All network prompts present Chinese first and English immediately alongside or below it.

## 4. Retry semantics

A retry repeats only the failed stage:

- A source-stage retry repeats source preparation/update only.
- A dependency-stage retry repeats dependency preparation only. It reuses the successfully completed source-stage result; it does not fetch or apply the ComfyUI source again.
- The prompt means retry the current stage, not restart the whole updater.

If an error occurs after source files or installed packages have started changing, do not blindly rerun the stage. The updater must first use the existing transaction journal/coordinator to recover or roll back to a safe boundary. On the next normal invocation, pending transaction recovery is checked before a new update begins.

If the process is interrupted, rerun the same updater command against the same Portable root and state directory to let normal transaction recovery inspect the journal. Read the recovery output before proceeding. Do not manually edit or delete transaction journals.

## 5. Preflight-only mode

Example:

    & "C:\ComfyUI_windows_portable\python_embeded\python.exe" -s ".\scripts\update_portable.py" --portable-root "C:\ComfyUI_windows_portable" --version "0.50.0" --preflight-only

This mode resolves and verifies the requested source and dependency artifacts without changing the ComfyUI source checkout or installed Python packages. It does not run the transaction or pip installation, and it skips pending-transaction recovery.

It is not a fully read-only operation:
- It acquires the Portable-wide updater lock.
- It performs network access and may download target and rollback wheels.
- It creates updater state and transaction-preparation directories.
- It writes a preflight report and retains prepared artifacts for inspection.
- It may leave owned scratch data for later cleanup if Windows temporarily prevents deletion.

Do not interpret preflight-only as no disk writes or use it to bypass recovery of an interrupted transaction.

## 6. State, locks, and recovery data

By default, durable updater state is stored under:

    <portable-root>\.comfyui-intel-xpu-updater\

The updater also uses a Portable-wide lock file:

    <portable-root>\.comfyui-intel-xpu-updater.lock

The state directory may contain:
- managed-artifact-baseline.json: local rollback trust anchor.
- transactions\<transaction-id>\journal.json: transaction state and recovery metadata.
- Target and rollback wheel directories, requirement plans, pip reports, and preflight reports.
- Updater-owned Git scratch and cleanup metadata.

Do not manually delete a transaction directory containing a journal, rollback wheels, or other recovery artifacts while its transaction is unresolved. Do not remove the baseline to work around a provenance error. Keep the Portable root and state directory together when moving or restoring an installation.

Normal recovery skips transactions already marked verified or rolled_back. For an unresolved journal it validates the recorded rollback artifacts and invokes transaction recovery. A recovery result indicating that a previous update completed its baseline commit requires you to review the recovered environment before starting another update.

## 7. Baseline certification

Baseline certification is a separate, opt-in operation; it is not part of a normal update or preflight. See BASELINE-CERTIFICATION.md for the full procedure.

The baseline verifies content equivalence between supplied wheels and installed files using wheel RECORD SHA256/size entries. It does not prove historical installation origin. The CLI currently requires exactly the six ComfyUI dependency distributions listed in the certification documentation. Only create or change a baseline when you understand the rollback-provenance implications and can obtain the exact installed-version wheels from a trusted source.

## 8. After the update

After the updater reports successful transaction verification:

1. Review the reported ComfyUI version and source revision.
2. Confirm the protected XPU distributions remain at the versions required by the runtime manifest.
3. Run the target Portable's normal launch script and confirm ComfyUI starts.
4. Run representative workflows available in that installation. For the validated XPU setup, the project has exercised Illustrious SDXL and Z-Image Turbo.
5. If startup, imports, or inference fail, preserve the updater state and journal. Capture the complete error output before attempting manual package changes.

The transaction verifier performs its own package/artifact checks; a separate pip check can be used as an additional diagnostic, not as a substitute for transaction verification.

## 9. Windows scratch cleanup

Git fetch uses updater-owned isolated scratch locations. On Windows, libgit2 may briefly leave pack/index files read-only or unavailable. Cleanup uses bounded retries and, for an owned path, clears the read-only attribute before retrying deletion. It never force-deletes unrelated paths or removes user data.

If cleanup still cannot complete, the updater reports a warning and leaves the owned scratch directory for a later stale-cleanup attempt. A cleanup warning is distinct from a failed source fetch or failed transaction; read the surrounding operation result and preserve the path until the updater can safely clean it.

## 10. Troubleshooting checklist

- Interpreter rejected: verify that the command invokes the exact target Portable's python_embeded\python.exe, and that it is Python 3.13 on Windows x64.
- GitHub connection failure: retry direct access, or provide one explicit proxy or GitHub mirror when prompted. Do not enter a PyPI mirror in the GitHub prompt.
- PyPI connection failure: provide an HTTP(S) proxy or a PyPI index/mirror URL when prompted. Do not expect a GitHub mirror to affect pip.
- Retry prompt: Y retries only the current failed stage; N exits. It does not restart successful earlier stages.
- Recovery required: preserve the state directory and journal. Rerun the updater against the same Portable root; do not manually delete recovery artifacts.
- Baseline/provenance blocked: do not fabricate a baseline or remove rollback wheels. Follow the separate certification procedure only when the exact installed package contents can be verified.
- Scratch cleanup warning: preserve the updater-owned scratch path; cleanup is bounded and may be retried later.

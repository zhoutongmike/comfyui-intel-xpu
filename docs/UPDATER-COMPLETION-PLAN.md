# Transactional Updater Completion Plan

Status: active implementation plan. This document replaces the former network-only plan and is the source of truth for the remaining updater work.

## 1. Goal and scope

Complete and validate the ComfyUI Portable transactional updater as one coherent workflow. The work remaining is primarily:

1. PyPI connectivity checks and optional index-mirror handling for dependency operations.
2. End-to-end workflow integration, especially stage-local retry, cleanup, and safe exit behavior.
3. Automated and real-machine verification of the completed flow.

This plan is not a proposal to rebuild the updater. Existing, tested functionality is retained.

## 2. Existing implementation — do not re-implement

The following capabilities are already present in the development branch and are considered implemented. They should be changed only when integration reveals a concrete defect:

- GitHub release-tag fetching is shared by the normal source-update path and read-only preflight path.
- GitHub fetch supports direct access, an explicitly supplied HTTP(S) proxy, and a user-selected GitHub acceleration mirror.
- The GitHub mirror/proxy choice is temporary to the current operation. The official `origin`, global Git configuration, system proxy settings, and persistent environment are not changed.
- Git fetch runs in an isolated subprocess/scratch area with timeouts. Preflight fetch keeps objects and refs isolated from the user's working repository.
- Fetch results are imported only after successful fetch; the requested release tag and source tree are validated.
- Proxy credentials are redacted from diagnostics. Scratch cleanup and stale owned-scratch recovery are implemented.
- Source update, dependency update, transaction journal/coordinator, recovery and rollback machinery already exist.
- The updater includes protected XPU dependency handling, wheel/artifact integrity checks, baseline certification, and exact rollback provenance safeguards.
- The updater has already completed CI and local 0.49.0 → 0.50.0 upgrade validation. The resulting ComfyUI 0.50.0 instance started and both the Illustrious SDXL and Z-Image Turbo workflows completed successfully.

### Known Windows cleanup issue — outstanding follow-up

On Windows, libgit2 may retain a handle to a fetched `.idx` file briefly. Scratch cleanup can then fail with `WinError 5 (Access is denied)`. The current behavior warns and leaves the updater-owned directory for a later cleanup attempt rather than incorrectly reporting a successful fetch as failed.

This is **not fully resolved**. Track it as an explicit follow-up: investigate the handle lifetime and cleanup timing, then implement and test a bounded, safe cleanup strategy. It must:
- Retry deletion only for paths demonstrably owned by this updater.
- Use bounded retries/backoff and stop when the handle remains unavailable; never hang the updater.
- Preserve the successful fetch result when cleanup alone fails.
- Keep failed-to-delete paths discoverable for a later cleanup attempt.
- Never force-delete, take ownership of, or remove unrelated/user data.
- Include Windows-specific regression tests that reproduce a temporarily locked pack/index file and verify both eventual cleanup and safe give-up behavior.

Do not confuse this issue with the Portable-wide updater process lock: that lock is already implemented and its tests must remain passing.

## 3. Agreed network policy

Keep the network behavior deliberately simple:

### 3.1 Defaults

- GitHub: connect directly to the official GitHub source.
- PyPI: use the official configured/default PyPI index.
- Do not silently choose a regional mirror, probe multiple regions, or automatically fail over across a list of indexes.
- Do not add a preliminary CLI argument-entry wizard. Ask for network configuration only when the relevant connection test fails.

### 3.2 Proxy

- If the user configures a proxy, that proxy applies globally to network operations for the remainder of this updater run: GitHub Git operations and pip operations.
- Pass the proxy explicitly to each relevant client/API. Do not assume that libgit2, pip, or Windows automatically share proxy settings.
- Keep the proxy value in memory only. Do not persist credentials or the proxy URL in journals, reports, source metadata, global Git/pip configuration, or permanent environment variables.
- Redact credentials in all output, errors, and logs.

### 3.3 Mirrors

- A GitHub acceleration mirror is used only for GitHub fetches.
- A PyPI mirror/index is used only for pip connectivity, dependency resolution, wheel download, and installation.
- Selecting a mirror does not redirect unrelated hosts or the other package/source ecosystem.
- Mirror configuration is temporary for the current updater run and must not overwrite the user's persistent pip configuration.

### 3.4 GitHub connection failure

The existing GitHub direct-fetch fallback remains in place: ask the user for a proxy URL or GitHub acceleration mirror, classify it using the already implemented agreed URL-suffix convention, and retry using only the selected mode. Do not add another type-selection menu or automatic proxy/mirror cross-fallback.

### 3.5 Bilingual network prompts and diagnostics — outstanding

All user-facing network-failure interactions must be bilingual Chinese and English, with Chinese presented first and the English translation immediately alongside or below it. This is particularly important for users in mainland China, who may encounter GitHub/PyPI connectivity problems more frequently.

Apply this consistently to:
- GitHub direct-fetch failure and the prompt for a proxy/mirror URL.
- GitHub proxy/mirror test failure and the prompt to enter another URL or cancel.
- PyPI connectivity failure and the prompt for a proxy/PyPI index or cancellation.
- Configured proxy/mirror connection-test failures.
- The stage-local retry/exit prompt and any concise network-related diagnostic needed to make the next action clear.

Keep prompts concise and preserve the existing interaction semantics. Do not change URL classification, introduce a new menu, or silently switch network modes. Technical names, URLs, exception details, and command output may remain unchanged; the surrounding explanation and action prompt must be bilingual.

## 4. Remaining work

### Phase A — pip connectivity and mirror support

1. Identify every pip network operation in the dependency update path, including index/connectivity checks, dependency resolution, wheel downloads, installation, and any rollback/recovery path that may need to retrieve artifacts.
2. Before dependency installation begins, perform a standalone pip connectivity test. Perform this test regardless of whether a proxy was configured earlier.
3. With no user network override, test the official/default PyPI index.
4. If the test fails, offer the same simple interaction pattern used by the GitHub network fallback: the user may configure a proxy or a PyPI mirror/index, or cancel. Do not introduce a separate complex configuration flow.
5. A configured proxy is shared with GitHub and pip for the current run. A configured PyPI mirror affects pip only.
6. Carry the selected pip network settings through every relevant pip subprocess/API call. Do not let a later resolver, wheel download, install, or recovery call silently fall back to a different index or bypass the configured proxy.
7. Keep network settings transient and redact credentials. Do not write them to transaction journals, reports, or persistent user configuration.
8. If the pip connectivity test fails after configuration, report the failure and offer the stage retry/exit interaction described in Phase B.

Acceptance:
- Direct PyPI connectivity succeeds without prompting when available.
- A proxy works for pip when configured, including when it was first selected during the GitHub stage.
- A PyPI mirror works for pip and is not used for GitHub.
- A GitHub mirror is not used for pip.
- The connectivity test runs before dependency installation and does not mutate installed packages.
- All pip network paths use the same effective per-run network configuration.
- No secrets or temporary network configuration are persisted.

### Phase B — complete workflow and stage-local retry

The updater must treat each major operation as a stage with a clear boundary, owned temporary resources, and a known safe state.

Expected high-level sequence:

1. Initial validation and transaction/recovery checks.
2. Read-only source preflight and target release validation.
3. Source update stage: fetch and apply the selected ComfyUI release using the existing transaction safeguards.
4. Dependency network preflight: test pip connectivity and obtain any required temporary proxy or PyPI mirror setting.
5. Dependency update stage: resolve/download/install the planned dependencies while preserving protected XPU packages and rollback provenance.
6. Post-update validation and transaction finalization.

The implementation should preserve the repository's existing transaction architecture and exact stage boundaries; this list defines the user-visible workflow, not permission to replace the coordinator with a new one.

#### Stage-local retry semantics — mandatory

A retry restarts only the stage that failed. It must never restart the entire updater merely because a network request failed.

Examples:

- If GitHub connectivity fails during the source-update stage and the user chooses retry, clean up resources owned by that source-update attempt and rerun the source-update stage.
- If pip connectivity or a pip network operation fails during the dependency stage and the user chooses retry, clean up resources owned by that dependency-stage attempt and rerun the dependency stage. Do not fetch or apply ComfyUI source again if that earlier stage already completed successfully.
- A completed earlier stage remains completed and is not repeated by a later stage retry.

Use this bilingual retry/exit prompt for a failed network operation:

```text
网络连接失败，重新执行当前阶段(Y)或退出(N)
Network connection failed. Retry the current stage (Y) or exit (N).
```

In this context, retry means rerun only the current failed stage, not restart the full updater.

#### Failure after mutation has started

- If failure occurs before a stage mutates user state, clean that attempt's temporary resources and retry or exit.
- If failure occurs after a stage has begun modifying source files or installed packages, first use the existing transaction journal/coordinator to restore the stage to its defined safe retry boundary. Only then may the stage be retried.
- Never blindly repeat a partially completed mutation.
- On exit, clean temporary resources owned by the current attempt while preserving transaction journal, backups, and other recovery data required for a safe later resume/rollback.
- Do not delete successful outputs or state belonging to completed earlier stages.

#### Cleanup and state ownership

For every retry, cancellation, and error path, define and test:
- Which temporary directories/files/processes belong to the current stage attempt.
- Which resources must be removed before retry.
- Which durable transaction records/backups must remain for recovery.
- How a partially completed mutation is rolled back or normalized before another attempt.
- How cleanup behaves when Windows file handles temporarily prevent deletion.
- That cleanup never removes user data or resources from a completed stage.

Acceptance:
- A source-stage retry does not duplicate or corrupt source changes.
- A dependency-stage retry does not re-run a successful source update.
- A retry after partial mutation first reaches a safe transaction state.
- Choosing N exits safely after current-attempt cleanup and preserves recovery information.
- Choosing Y retries only the current stage.
- Both choices work for GitHub and pip failures.
- No retry path loops indefinitely without returning control to the user after a failed configured connection.

### Phase C — end-to-end integration and regression

1. Wire the network configuration context through the existing updater entry point, source adapter, dependency updater, and transaction coordinator as needed. Prefer a small shared per-run configuration object over duplicated flags or global mutable configuration.
2. Ensure preflight-only/read-only operations remain read-only and do not start pip installation.
3. Ensure a failed pip connectivity check occurs before package mutation.
4. Verify that the user-visible prompts and retry semantics are consistent and that successful stages are not repeated.
5. Keep the existing protected-XPU-package, artifact baseline, hash verification, rollback, journal recovery, and source repository isolation safeguards intact.
6. Update relevant operator documentation only after the implemented behavior and tests agree.

## 5. Test plan

Add focused tests first, then integration tests. At minimum cover:

### Network configuration
- Default direct GitHub and PyPI behavior.
- Explicit proxy selected during the GitHub stage is reused by later pip operations.
- PyPI mirror affects pip only; GitHub mirror affects GitHub only.
- No accidental persistent configuration changes.
- Credential redaction in errors and logs.
- Pip connectivity test runs even when a proxy was already configured.
- Pip connectivity failure and successful mirror/proxy reconfiguration.

### Stage retry and cleanup
- GitHub failure → retry → only source stage runs again.
- Pip failure → retry → only dependency stage runs again; completed source stage remains untouched.
- Retry and exit both clean current-attempt temporary resources.
- Exit preserves transaction journal/backups required for recovery.
- Failure after partial source mutation invokes transaction recovery before retry.
- Failure after partial package mutation invokes the established rollback/recovery path before retry.
- Cleanup tolerates transient Windows file locks without deleting unrelated paths.
- A failed configured retry returns to the user rather than silently switching modes or looping forever.
- All network failure, URL-entry, retry, and cancellation prompts are bilingual Chinese/English, with Chinese first.

### Regression and real-machine validation
- Existing unit and workflow suites continue to pass on Windows / Python 3.13.
- Read-only preflight leaves the user's ComfyUI HEAD, refs, index, and worktree unchanged.
- A complete local update succeeds with direct GitHub + direct PyPI.
- A complete local update succeeds with an explicitly configured proxy.
- A complete local update succeeds with a GitHub mirror and direct PyPI.
- A complete local update succeeds with direct GitHub and a PyPI mirror.
- Verify a dependency-stage retry without repeating the successful source stage.
- Start ComfyUI and run representative workflows after the completed update.

## 6. Implementation order

Proceed incrementally and test each step before moving on:

1. Audit and map every pip network call and its current arguments/environment.
2. Implement the pip connectivity probe and temporary proxy/index propagation.
3. Add focused tests for pip direct/proxy/mirror behavior and secret redaction.
4. Integrate the network configuration into the existing dependency stage.
5. Audit the transaction coordinator and stage resource ownership for retry/exit behavior.
6. Implement source-stage and dependency-stage retry boundaries using existing recovery mechanisms.
7. Add retry, cancellation, cleanup, and partial-mutation regression tests.
8. Run the full Windows CI suite.
9. Perform local real-network scenarios and one complete end-to-end updater run.
9.1. Add and verify bilingual Chinese/English network prompts for GitHub and PyPI failure, proxy/mirror testing, retry, and cancellation.
10. Investigate and resolve (or explicitly document a justified safe limitation for) the Windows libgit2 scratch-directory cleanup issue, with bounded cleanup retries and Windows regression tests.
11. Review operator documentation, including bilingual prompt behavior and the Windows cleanup limitation.
12. Mark this plan complete only after all acceptance criteria, Windows lock follow-up, and final CI checks are satisfied.

## 7. Explicit non-goals

To keep the updater maintainable, do not add:

- Automatic regional mirror selection or latency-based source ranking.
- Automatic fallback across a list of mirrors.
- A large network-error taxonomy or elaborate URL validation framework.
- A separate pre-run CLI wizard for entering proxy or mirror values.
- Persistent mutation of Git, pip, Windows proxy, or environment configuration.
- Whole-updater restart when only the current stage needs retry.
- Reimplementation of the already completed GitHub fetch, transaction, or rollback features without a demonstrated defect.

# Transactional Updater Completion Plan

Status: **acceptance and validation tracking**. Core implementation is complete on feature/comfyui-updater-prototype; the remaining work is final real-network scenario coverage and documentation review. Do not mark the project complete until the outstanding acceptance items in this plan have evidence.

## 1. Goal and scope

Deliver a safe Windows x64 / CPython 3.13 ComfyUI Portable updater that updates source and dependencies as a journaled transaction while preserving the tested Intel XPU runtime, rollback provenance, and user data.

The implementation work described in the original plan is complete. Current work is to close the remaining real-network validation matrix, review operator documentation against the implementation, and keep CI/regression coverage green.

## 2. Implemented capabilities

The following are implemented and covered by automated tests unless otherwise noted:

- Official GitHub release-tag fetching with isolated scratch/object storage, target-tag/tree validation, and safe import into the target checkout.
- Explicit per-run GitHub proxy or GitHub mirror selection; no silent regional mirror selection or automatic cross-fallback.
- pip connectivity probe before dependency installation, with per-run proxy propagation and a pip-only PyPI index/mirror option.
- Credential redaction and sanitized persisted pip artifact reports.
- Target and rollback dependency resolution/download, wheel integrity verification, protected XPU package checks, and exact rollback artifact provenance.
- Transaction journal/coordinator, Portable-wide process lock, interruption recovery, rollback, and baseline commit handling.
- Stage-local retry: source-stage retries do not restart dependency work; dependency-stage retries do not repeat a successful source update. Partial mutation is normalized through transaction recovery/rollback before retry.
- Attempt-owned preparation cleanup that preserves journals and durable preflight output.
- Bilingual Chinese-first / English-second network prompts and diagnostics.
- Windows libgit2 scratch cleanup with bounded retries, safe read-only attribute handling for updater-owned paths, and deferred cleanup when a handle remains unavailable.
- Baseline certification utility and XPU runtime compatibility manifest.
- Preflight-only artifact resolution without source checkout or installed-package mutation. It still performs network and state-directory writes; it is not a fully read-only/no-disk-write mode.

## 3. Agreed network policy

- Default GitHub access is direct to the official source; default pip access is the configured/default PyPI index.
- No automatic regional mirror selection, latency probing, or automatic failover across multiple mirrors.
- An explicit HTTP(S) proxy applies to GitHub and pip for the current run only.
- A GitHub mirror applies to GitHub fetches only.
- A PyPI mirror/index applies to pip only and is offered interactively after a failed pip connectivity probe.
- Network settings are transient and are not written to persistent Git/pip configuration, journals, or reports. Credentials are redacted.
- Network prompts are bilingual, Chinese first. A retry repeats only the failed stage.

## 4. Implementation status

### Phase A — pip connectivity and mirror support

**Complete**

Implemented: standalone pip connectivity probe before dependency mutation; direct/default PyPI, shared per-run proxy, pip-only index/mirror, propagation through pip operations, credential redaction, and failure/reconfiguration handling.

### Phase B — complete workflow and stage-local retry

**Complete**

Implemented: source-stage and dependency-stage retry boundaries, current-attempt cleanup, preservation of completed earlier-stage outputs, and transaction recovery/rollback before retry after partial mutation.

### Phase C — integration, regression, and operator documentation

**Implementation complete; final acceptance pending**

Implemented: entry-point integration, Portable-wide lock, recovery checks, bilingual prompts, Windows scratch cleanup, and regression tests. The operator guide is being added alongside this plan. Final acceptance still depends on the real-network matrix below.

## 5. Verification evidence

### Automated and CI evidence already obtained

- Full Windows/Python 3.13 test suite: **301 passed, 2 skipped**, no warnings.
- tests.test_network_fetch: **21 passed**, including Windows read-only pack/index scratch cleanup regression coverage.
- tests.test_update_comfyui_network and tests.test_update_portable: **45 passed**.
- tests.test_source_update_adapter_integration: **9 passed**, no cleanup warnings.
- GitHub Actions workflow run **52981032113**: successful.
- Latest implementation commit: **84757e1** — fix: complete updater network and cleanup handling.

### Real-machine evidence already obtained

- A local ComfyUI Portable installation completed the 0.49.0 → 0.50.0 update.
- The updated 0.50.0 instance launched successfully.
- Illustrious SDXL and Z-Image Turbo workflows completed successfully on the updated installation.
- A separate E2E Portable copy also completed the update and representative workflow checks.

These results validate the exercised direct path and local transaction flow; they do not by themselves prove every proxy/mirror combination below.

## 6. Remaining acceptance matrix

Record the environment, target version, result, and relevant log/report for each scenario. Do not claim a scenario passed until it has been run end to end.

| Scenario | Status |
| --- | --- |
| Direct GitHub + direct PyPI full update | Previously exercised in local update; retain run evidence during final review |
| Explicit proxy used for GitHub and pip in one full update | Not yet confirmed end to end |
| GitHub mirror + direct PyPI full update | Not yet confirmed end to end |
| Direct GitHub + PyPI mirror full update | Not yet confirmed end to end |
| Induced dependency network failure, then retry dependency stage without repeating source update | Automated stage-boundary tests exist; real-machine end-to-end scenario not yet confirmed |
| Final Windows CI after documentation changes | Pending |

Also confirm during final review:
- Preflight-only leaves the ComfyUI checkout and installed packages unchanged while retaining its report/artifacts.
- A pending transaction is recovered before a new normal update starts.
- Operator instructions match the actual CLI, network prompts, state paths, and recovery behavior.

## 7. Finalization checklist

- [x] pip connectivity probe and PyPI mirror support.
- [x] Shared transient proxy and isolated GitHub/PyPI mirror semantics.
- [x] Stage-local retry and current-attempt cleanup.
- [x] Bilingual Chinese/English network prompts.
- [x] Windows libgit2 scratch cleanup fix and regression tests.
- [x] Full automated suite and existing CI run.
- [x] Local 0.49.0 → 0.50.0 update and representative workflow validation.
- [ ] Review the operator guide against the latest implementation.
- [ ] Complete or explicitly disposition each remaining real-network scenario.
- [ ] Run and record final Windows CI after documentation updates.
- [ ] Mark this plan complete only when all required acceptance evidence is recorded.

## 8. Explicit non-goals

Do not add:
- Automatic regional mirror selection, latency-based source ranking, or silent multi-mirror failover.
- Persistent mutation of Git, pip, Windows proxy, or environment configuration.
- Whole-updater restart when only the current stage needs retry.
- A large network-error taxonomy or elaborate pre-run network wizard.
- Reimplementation of existing source-fetch, transaction, rollback, or baseline safeguards without a demonstrated defect.

# Updater network support plan

Status: deferred until the current updater test phase is complete.

## Why this is tracked

The transactional updater has two source-fetch paths:

- The normal update path uses `obtain_release_tag()`, which already offers an interactive HTTP(S) proxy retry and a user-supplied GitHub mirror URL after a direct fetch fails.
- The read-only preflight path uses `prepare_source_update_read_only()` and fetches the release tag through an isolated bare repository. That fetch currently bypasses the proxy/mirror fallback, so a preflight can time out even when the normal path has fallback handling.

This is a coverage gap, not evidence that Windows system proxy settings are automatically consumed by libgit2.

## Sequencing

Do not implement this feature while the current transactional updater validation is in progress. First complete the existing updater tests and the planned local preflight/update validation. Then implement and test network support as a separate change.

## Planned implementation

1. Extract a shared release-tag fetch/retry helper usable by both the normal repository and the isolated preflight repository.
2. Preserve the current order: direct GitHub fetch, explicit HTTP(S) proxy retry, then a user-supplied trusted mirror URL.
3. Ensure the mirror fetch writes objects/refs only into the repository supplied by the caller. In preflight, this must remain the disposable isolated bare repository under updater scratch state.
4. Add optional non-interactive `--proxy` and `--mirror` arguments while retaining interactive prompts for ordinary use.
5. Do not assume that Windows system proxy settings are honored. If automatic environment/system proxy support is added, define and test its precedence explicitly.
6. Redact credentials in proxy and mirror URLs from console output, exceptions, reports, and logs.
7. Do not silently rewrite the official origin URL or persist a user-supplied mirror as the repository's remote.
8. Add automated coverage for direct success, direct failure followed by proxy success, proxy failure followed by mirror success, cancellation, invalid URLs, credential redaction, and isolation of preflight refs/worktree.
9. Verify that failed network attempts do not change the user's ComfyUI HEAD, refs, index, or worktree, and do not start a package installation.

## Acceptance criteria

- Both normal update and `--preflight-only` use the same tested fallback behavior.
- Proxy and mirror configuration can be supplied non-interactively.
- User-supplied mirror URLs are used only for the current fetch unless the user explicitly requests persistence.
- All existing transaction, protected-XPU-package, exact rollback provenance, and SHA256 verification safeguards remain unchanged.
- CI passes on Windows / Python 3.13 before local network scenarios are considered complete.

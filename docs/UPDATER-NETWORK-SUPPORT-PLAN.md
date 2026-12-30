# Updater network support plan

Status: planned for implementation after the transactional updater's successful local update and inference validation.

## Why this is tracked

The transactional updater has two source-fetch paths:

- The normal update path uses `obtain_release_tag()`.
- The read-only preflight path uses `prepare_source_update_read_only()` and fetches the release tag through an isolated bare repository.

Both paths need consistent network behavior. The isolated preflight fetch must support the same proxy and mirror options, while keeping all preflight Git objects and refs inside its disposable scratch repository.

This is a libgit2 configuration issue. Windows system proxy settings and generic environment variables should not be assumed to work automatically.

## Agreed interactive behavior

When a direct fetch from official GitHub fails, display the following bilingual prompt:

```text
直连Github失败，请输入代理地址（末尾不要带/）或加速镜像地址（以/或者.git结尾)：

Direct connection to GitHub failed. Enter a proxy URL (without a trailing /) or a GitHub mirror URL (ending in / or .git):
```

Classify the user's HTTP(S) URL by its URL path ending:

1. A URL path ending in `/` is a GitHub mirror URL.
2. A URL path ending in `.git` is a GitHub mirror URL.
3. Any other valid HTTP(S) URL is a proxy URL.
4. Check the URL path for the `.git` suffix; query strings and fragments do not determine the classification.
5. The prompt communicates this convention. The interaction does not include a separate type-selection menu, ambiguity-resolution step, or additional confirmation.
6. Retry using the detected mode only. Do not automatically try the other mode after a failure.
7. If the selected configuration fails, report the error with credentials redacted, then allow the user to enter a replacement URL or cancel. Apply the same classification rules to a replacement URL.
8. This input prompt is bilingual. Other updater messages retain the project's existing language and style.

This is the agreed product behavior for URL classification. The implementation should use these rules directly rather than adding further URL heuristics.

## Planned implementation

1. Extract a shared release-tag fetch helper usable by both the normal repository and the isolated preflight repository.
2. Attempt the official GitHub URL directly first. After a direct fetch failure, display the bilingual prompt above and classify the supplied URL using the agreed suffix rules.
3. In proxy mode, pass the proxy explicitly to libgit2's fetch operation (for example, `fetch(proxy=...)`). Do not rely on implicit environment or system proxy handling.
4. In mirror mode, use a temporary remote pointed at the supplied mirror URL. Fetch the requested release tag and verify that it resolves to the expected commit and provides the required source tree, including `requirements.txt`.
5. Ensure mirror fetches write objects and refs only into the repository supplied by the caller. For preflight, this remains the isolated bare repository under updater scratch state.
6. Add optional non-interactive `--proxy` and `--mirror` arguments. Keep explicit CLI options unambiguous, while ordinary interactive use follows the agreed URL auto-detection behavior.
7. Redact credentials in proxy and mirror URLs from console output, exceptions, reports, and logs. Avoid displaying raw secret-bearing exceptions.
8. Do not change the official `origin` URL, persist a user-supplied mirror, modify global Git configuration, or mutate system proxy environment variables.
9. Keep proxy and mirror configuration in memory for the current operation. Do not write these values into transaction journals, preflight reports, or source metadata.
10. Add automated coverage for direct success, direct failure followed by proxy success, direct failure followed by mirror success, URL suffix classification, replacement input and cancellation, failed retries, credential redaction, and preflight repository isolation.
11. Verify that failed network attempts do not change the user's ComfyUI HEAD, refs, index, or worktree, and do not start package installation.

## Acceptance criteria

- Both normal update and `--preflight-only` use the same tested fetch behavior.
- The bilingual prompt and URL suffix classification match the agreed interaction above.
- Proxy and mirror configuration can be supplied non-interactively.
- User-supplied mirror URLs are used only for the current fetch.
- The official `origin`, global Git configuration, system proxy settings, and persistent environment variables remain unchanged.
- Network configuration is absent from transaction journals, reports, and source metadata.
- Existing transaction, protected-XPU-package, exact rollback provenance, and SHA256 verification safeguards remain unchanged.
- CI passes on Windows / Python 3.13 before local network scenarios are considered complete.

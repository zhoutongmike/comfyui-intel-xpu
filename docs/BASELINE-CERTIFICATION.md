# Installed artifact baseline certification

This is a separate, opt-in utility. It does not install packages, change the
ComfyUI checkout, or modify the normal updater transaction.

## Meaning of certification

The utility proves **content equivalence**: every supported file listed in a
supplied wheel's RECORD is internally hash-valid and the corresponding installed
file has the same SHA256 and size. It does **not** prove that the installed
package was historically installed from that wheel or URL. The generated
baseline is a local rollback trust anchor based on this content comparison.

## Supported wheel layout

- Root files and `.data/purelib` / `.data/platlib` files are mapped to the
  installed distribution's site-packages directory.
- Every non-RECORD RECORD row must include a valid SHA256 and size.
- The RECORD file itself must have empty hash and size.
- Unsupported `.data` schemes (scripts, headers, data), unsafe paths,
  symbolic links, duplicate ZIP members/RECORD rows, unrecorded archive members,
  missing files, and any mismatch fail closed.
- Installer-generated files not listed in the wheel RECORD are not treated as
  wheel payload. Files listed in RECORD must match exactly.

## Workflow

Run from the selected Portable interpreter after downloading the exact wheels
for the currently installed versions into a dedicated directory:

```powershell
& .\python_embeded\python.exe -m pip download --no-deps --only-binary=:all: --dest .\baseline-wheels package==VERSION
& .\python_embeded\python.exe -s .\scripts\baseline_bootstrap.py --portable-root (Get-Location).Path --wheel-dir .\baseline-wheels
```

Supply one wheel for each distribution to certify. Download only from an index
you trust. Review the printed package names, versions, file counts, and hashes.
The tool requires exactly the six ComfyUI dependency distributions implicated
by the current rollback-provenance block. The test suite may inject a smaller
set to exercise isolated cases; the command-line tool cannot. It writes the
baseline only after every wheel passes. Existing entries with a different
version or digest are never overwritten; unrelated existing entries are retained.

The utility does not download wheels itself and does not run as part of update
or preflight. A failed check leaves the baseline untouched.

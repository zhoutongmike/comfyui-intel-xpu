# Project Direction and Development Plan

> Status: planning document
>
> This document records the agreed project direction and the next implementation tasks. It is not a promise that every planned feature is already implemented or supported.

## 1. Project positioning

This repository primarily serves ordinary ComfyUI users and secondarily serves developers.

- **Ordinary users** should be able to keep using the official ComfyUI Windows Portable distribution, add the XPU components from this project with a simple installation process, and use the commonly tested image-generation workflows without needing to understand the underlying implementation.
- **Developers** can inspect the build workflows, hardware and operator tests, ComfyUI integration work, and compatibility research. They may use these materials as references for their own experiments, including on other Intel GPU hardware.

This project is **not** a pre-modified ComfyUI distribution or a fixed-version all-in-one package. Users obtain ComfyUI from its official source. This repository distributes the XPU runtime components and the scripts needed to install and maintain them.

The current practical validation target is Windows Portable on Intel Arc B570. References to other Intel GPU families are for research and knowledge sharing; they do not imply official support for those devices.

## 2. User-facing support scope

The project aims to provide a ready-to-use experience for common workflows that have been tested, such as:

- ComfyUI startup and model loading;
- ordinary text-to-image generation;
- common LoRA usage;
- other common workflows explicitly verified by the project.

Compatibility with every advanced ComfyUI feature, every third-party custom node, every model architecture, or every newly introduced upstream feature is **not guaranteed**.

The README and user guide should communicate this limitation plainly. Detailed technical evidence and known limitations belong in the developer-facing documents already under `docs/`; the installer should not turn these details into a complicated user questionnaire.

## 3. Repository name

The current repository name, `comfyui-intel-xpu-build`, emphasizes build engineering and does not fully describe the user-facing installation toolkit.

Preferred candidate:

- **`comfyui-intel-xpu`** — concise, easy to understand, and broad enough to cover the runtime package, installer, updater, and developer documentation.

Other candidates considered:

- `comfyui-intel-xpu-support`
- `comfyui-intel-xpu-toolkit`

No repository rename is performed by this planning document. The final name should be confirmed before changing the GitHub repository name and updating links.

## 4. Release distribution

The user-facing GitHub Release should provide one ZIP archive rather than asking users to download several individual wheels and build metadata files.

The archive is expected to contain:

- the first-install BAT entry point and its Python implementation;
- the wheel files required by the current XPU bundle;
- the updater and reinstaller script templates (to be copied into the Portable root by the installer, or otherwise installed there as part of successful setup).

Proposed archive layout:

```text
comfyui-intel-xpu-v<bundle-version>.zip
├── install_xpu.bat
├── install.py
├── update_comfyui.bat       # installed into Portable root by installer
├── update.py                # updater implementation/template
├── reinstall_xpu.bat        # installed into Portable root by installer
└── wheels/
    ├── omni_xpu_kernel-....whl
    ├── comfy_kitchen-....whl
    └── comfy_kitchen_xpu_runtime-....whl
```

The exact internal packaging layout may be refined during implementation, but the user-facing requirement is one ZIP file.

Build metadata, wheel-content listings, manifests, and checksums may remain useful internally for build validation and developer auditing. They do not need to be included as separate user-facing Release downloads. The release workflow should produce and publish the ZIP as the primary user download.

## 5. Ordinary-user installation flow

The user downloads the **official ComfyUI Windows Portable** distribution and extracts it normally.

They then extract the project ZIP into the same directory that contains `run_intel_gpu.bat`, merging the supplied files and folders into the Portable root.

Expected initial layout before installation:

```text
C:\ComfyUI\
├── ComfyUI\
├── python_embeded\
├── update\
├── run_intel_gpu.bat
├── install_xpu.bat
├── install.py
└── wheels\
    ├── *.whl
    └── ...
```

The user runs `install_xpu.bat`. The BAT file is the entry point; it locates and validates a Windows Portable installation and invokes the Python implementation using that Portable's own `python_embeded\python.exe`. The installer should not depend on the user's system Python or PowerShell version.

The installer should perform the necessary checks and setup with minimal interaction:

1. Locate the Portable root and confirm the expected Portable layout.
2. Read the ComfyUI version and compare it with the version recorded by the project.
3. If the installed version is newer than the latest verified version, clearly warn the user and allow them to cancel or explicitly continue.
4. Locate the required wheels in the local `wheels\` directory first. If required files are absent, attempt to obtain them from the corresponding GitHub Release.
5. Install the pinned XPU components without unnecessarily changing unrelated dependencies.
6. Run a short post-install check to confirm that PyTorch can see the XPU, the OmniXPU native extension loads, and the Kitchen XPU backend initializes.
7. On success, install the project update and reinstallation entry points into the Portable root and report the result.

The installer is intended to make the common path simple. It is not intended to diagnose or support every possible Windows, driver, Python, or third-party package configuration.

## 6. Local wheel storage and recovery

The extracted `wheels\` directory in the Portable root is the local package cache/source for the project's pinned wheel files.

The install, update, and reinstall operations should:

1. Prefer the required wheel files already present in the local `wheels\` directory.
2. Download the required files from the appropriate GitHub Release only when they are missing or incomplete.
3. Use the versions associated with the selected project bundle rather than silently substituting arbitrary newer packages.

Keeping the wheels locally allows users to reinstall the XPU components without downloading them again.

## 7. Portable-root scripts

After successful installation, the expected Portable root should look approximately like this:

```text
C:\ComfyUI\
├── ComfyUI\
├── python_embeded\
├── update\
│   └── official ComfyUI update scripts
├── wheels\
│   └── project XPU wheel files
├── run_intel_gpu.bat
├── install_xpu.bat
├── update_comfyui.bat
└── reinstall_xpu.bat
```

The official scripts under `update\` are retained. The project provides separate entry points in the Portable root:

- **`install_xpu.bat`** — first-time installation.
- **`reinstall_xpu.bat`** — reinstall the pinned XPU components for the current Portable installation, for example after an official update overwrites a required package.
- **`update_comfyui.bat`** — the project's ComfyUI update entry point.

The installer should place or refresh the update and reinstall entry points in the Portable root after successful setup. The project should not require users to replace or permanently modify the official updater files.

## 8. ComfyUI update behavior

The project updater is planned to offer two modes:

- **Update to latest verified version (recommended):** update ComfyUI to the latest version recorded as verified by this project.
- **Update to latest upstream version:** allow the user to try the latest official ComfyUI version, with a clear warning that XPU compatibility and newly introduced features are not guaranteed.

The updater must protect the XPU runtime dependencies. Updating ComfyUI source code and changing Python packages are separate concerns. The updater must not blindly allow upstream dependency installation to replace the required XPU-specific packages.

The exact update procedure is **not yet finalized**. It must first be investigated and tested against the official Portable update scripts and the current working installation. In particular, verify how the upstream updater changes source code, handles Python requirements, and determines the installed ComfyUI version before implementing the project updater.

The reinstall operation is a recovery path, not a ComfyUI updater. It should reinstall the project's pinned XPU dependencies for the current Portable directory and should not require the current ComfyUI version to be in the verified list merely to attempt recovery. If the current version is unverified, the user should still receive an appropriate warning.

## 9. Compatibility version record

A small machine-readable file will record the latest ComfyUI version verified by the project and the corresponding XPU bundle version.

Proposed location:

```text
compatibility/comfyui-version.json
```

The initial schema should remain deliberately simple, for example:

```json
{
  "comfyui_version": "0.49.0",
  "bundle_version": "0.1.0"
}
```

The values above reflect the current planning baseline and must be checked against the actual validation and Release records when the file is created.

For the ordinary installation flow, compare official ComfyUI version numbers; commit hashes are not required for the intended stable Portable use case. Development branches and locally modified source trees are outside the project's compatibility guarantee.

Version comparison must be numeric/version-aware rather than a plain string comparison. The installer should distinguish at least:

- installed version equals the latest verified version;
- installed version is newer and therefore not yet verified;
- installed version is older (which does not automatically mean that every older release has been verified).

## 10. Planned repository content

The existing build workflows and technical validation documents remain valuable and should be retained.

Planned additions or changes:

```text
repository/
├── .github/workflows/              # retain existing build workflows
├── compatibility/
│   └── comfyui-version.json        # add
├── scripts/                        # add source/templates for user scripts
│   ├── install_xpu.bat
│   ├── install.py
│   ├── update_comfyui.bat
│   ├── update.py
│   └── reinstall_xpu.bat
├── docs/
│   ├── USER-GUIDE.md               # add, ordinary-user instructions
│   ├── WINDOWS-B570-PORTABLE-DEPLOYMENT.md
│   │                                # add, reproducible B570 deployment record
│   └── existing technical documents
└── README.md                       # revise user-first entry points
```

This is a target structure, not a requirement to create every file in one change. The exact source layout may differ from the files copied into the Release ZIP.

## 11. Implementation plan

### Phase 1 — Record the project direction

- [x] Agree on the user-first project positioning and non-integrated-package approach.
- [x] Agree on the single-ZIP Release distribution concept.
- [x] Agree on Portable-root installation and script entry points.
- [x] Record the planned update/reinstall behavior and unresolved update investigation.
- [ ] Confirm the final repository name.

### Phase 2 — Establish user-facing version and documentation

- [ ] Add the simple ComfyUI compatibility version record.
- [ ] Add the ordinary-user guide with download, extraction, installation, and update instructions.
- [ ] Add the B570 Portable deployment record based on the current verified installation.
- [ ] Revise README so ordinary users can find the Release and quick-start instructions immediately.

### Phase 3 — Build the installation package

- [ ] Implement the BAT entry point and Portable-Python-based installer.
- [ ] Implement ComfyUI version detection and the unverified-version warning.
- [ ] Implement local-wheel-first lookup and GitHub Release fallback.
- [ ] Install the pinned XPU dependencies.
- [ ] Add the short post-install checks.
- [ ] Copy/install the updater and reinstaller entry points into the Portable root.
- [ ] Test the complete process on the current B570 Portable installation.

### Phase 4 — Simplify Release assets

- [ ] Update the release workflow to assemble the wheel files and user scripts into one ZIP.
- [ ] Keep internal build validation and provenance checks where they are useful.
- [ ] Publish the ZIP as the primary user-facing Release asset.
- [ ] Update the Release description with the extraction location and installation steps.

### Phase 5 — Implement and validate update/reinstall

- [ ] Inspect and test the official Portable updater behavior on the current installation.
- [ ] Determine how to update ComfyUI without unintentionally replacing pinned XPU dependencies.
- [ ] Implement the recommended verified-version update mode.
- [ ] Implement the optional latest-upstream update mode with a warning.
- [ ] Implement and test XPU reinstallation after simulating an overwritten or missing XPU dependency.
- [ ] Confirm that the official updater remains available and unmodified.

## 12. Explicit non-goals

The project does not currently plan to:

- distribute a modified or bundled ComfyUI installation;
- guarantee compatibility with all advanced ComfyUI features or third-party custom nodes;
- officially support every Intel GPU family;
- provide a general Windows environment diagnosis or user support service;
- add a separate diagnostics/reporting system;
- require ordinary users to run the developer-level operator and model validation suite.

These boundaries keep the installation experience simple and the maintenance scope realistic.

---

This plan may be revised as implementation and testing reveal practical constraints. Completed items should be marked only after they have been implemented and verified.

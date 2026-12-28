from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.dependency_update import (
    build_constraints,
    filter_protected_requirements,
    load_runtime_manifest,
    protected_versions,
    write_requirement_plan,
    verify_installed_versions,
    verify_protected_wheels,
)


def sample_manifest() -> dict:
    return {
        "schema_version": 1,
        "target": {
            "platform": "win32",
            "architecture": "x86_64",
            "python_abi": "cp313",
            "gpu_target": "intel-arc-bmg",
        },
        "torch": {
            "distribution": "torch",
            "version": "2.14.1+xpu",
            "build": "xpu",
            "abi_minor": "2.14",
        },
        "protected_distributions": [
            {
                "distribution": "comfy-kitchen",
                "version": "0.2.41",
                "wheel": "comfy_kitchen-0.2.41-py3-none-any.whl",
                "wheel_sha256": "e" * 64,
            },
            {
                "distribution": "comfy-kitchen-xpu-runtime",
                "version": "0.2.41",
                "wheel": "comfy_kitchen_xpu_runtime-0.2.41-py3-none-any.whl",
                "wheel_sha256": "5" * 64,
            },
            {
                "distribution": "omni-xpu-kernel",
                "version": "0.2.0b4+torch214.bmg",
                "wheel": "omni_xpu_kernel-0.2.0b4+torch214.bmg-cp313-cp313-win_amd64.whl",
                "wheel_sha256": "a" * 64,
            },
        ],
    }


class RuntimeManifestTests(unittest.TestCase):
    def test_load_and_normalize_protected_names(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "manifest.json"
            path.write_text(json.dumps(sample_manifest()), encoding="utf-8")
            manifest = load_runtime_manifest(path)

        pins = protected_versions(manifest)
        self.assertEqual(pins["torch"], "2.14.1+xpu")
        self.assertEqual(pins["comfy-kitchen"], "0.2.41")
        self.assertEqual(pins["comfy-kitchen-xpu-runtime"], "0.2.41")
        self.assertEqual(pins["omni-xpu-kernel"], "0.2.0b4+torch214.bmg")

    def test_rejects_bad_hash(self):
        manifest = sample_manifest()
        manifest["protected_distributions"][0]["wheel_sha256"] = "not-a-hash"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Invalid wheel SHA256"):
                load_runtime_manifest(path)

    def test_rejects_duplicate_protected_names(self):
        manifest = sample_manifest()
        duplicate = dict(manifest["protected_distributions"][0])
        duplicate["distribution"] = "Comfy_Kitchen"
        manifest["protected_distributions"].append(duplicate)
        with self.assertRaises(RuntimeError):
            protected_versions(manifest)


class RequirementsPlanningTests(unittest.TestCase):
    def test_filters_protected_direct_requirements_only(self):
        manifest = sample_manifest()
        source = """# upstream requirements
torch
comfy-kitchen==0.2.45
comfyui-frontend-package==1.62.3
comfy-aimdo==0.6.2
some-extra>=1.0 ; python_version >= "3.10"
"""
        filtered, removed = filter_protected_requirements(source, manifest)

        self.assertEqual(
            filtered,
            "comfyui-frontend-package==1.62.3\n"
            "comfy-aimdo==0.6.2\n"
            'some-extra>=1.0 ; python_version >= "3.10"\n',
        )
        self.assertEqual(removed, ["comfy-kitchen", "torch"])

    def test_rejects_pip_directives_instead_of_guessing(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported pip directive"):
            filter_protected_requirements("-r other-requirements.txt\n", sample_manifest())

    def test_constraints_are_exact_and_conflicts_are_rejected(self):
        manifest = sample_manifest()
        constraints = build_constraints(
            manifest,
            {"torchvision": "0.29.1+xpu", "torchaudio": "2.11.0+xpu"},
        )
        self.assertIn("torch==2.14.1+xpu\n", constraints)
        self.assertIn("torchvision==0.29.1+xpu\n", constraints)
        self.assertIn("torchaudio==2.11.0+xpu\n", constraints)
        with self.assertRaisesRegex(RuntimeError, "conflicts"):
            build_constraints(manifest, {"torch": "2.14.1"})

    def test_writes_filtered_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps(sample_manifest()), encoding="utf-8")
            req_path, constraints_path, removed = write_requirement_plan(
                "torch\ncomfy-aimdo==0.6.2\n",
                manifest_path,
                root / "stage",
            )

            self.assertEqual(req_path.read_text(encoding="utf-8"), "comfy-aimdo==0.6.2\n")
            self.assertIn("torch==2.14.1+xpu", constraints_path.read_text(encoding="utf-8"))
            self.assertEqual(removed, ["torch"])


    def test_verifies_protected_wheel_hashes(self):
        manifest = sample_manifest()
        with tempfile.TemporaryDirectory() as temp:
            wheels = Path(temp)
            for item in manifest["protected_distributions"]:
                data = b"test wheel bytes:" + item["distribution"].encode("utf-8")
                (wheels / item["wheel"]).write_bytes(data)
                item["wheel_sha256"] = hashlib.sha256(data).hexdigest()

            verified = verify_protected_wheels(manifest, wheels)
            self.assertEqual(len(verified), 3)

            first = manifest["protected_distributions"][0]
            (wheels / first["wheel"]).write_bytes(b"tampered")
            with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
                verify_protected_wheels(manifest, wheels)

    def test_rejects_missing_protected_wheel(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "missing"):
                verify_protected_wheels(sample_manifest(), Path(temp))

    def test_verifies_installed_versions(self):
        manifest = sample_manifest()
        installed = {
            "Torch": "2.14.1+xpu",
            "comfy_kitchen": "0.2.41",
            "comfy-kitchen-xpu-runtime": "0.2.41",
            "omni_xpu_kernel": "0.2.0b4+torch214.bmg",
        }
        self.assertEqual(verify_installed_versions(manifest, installed), [])
        installed["comfy_kitchen"] = "0.2.45"
        errors = verify_installed_versions(manifest, installed)
        self.assertTrue(any("comfy-kitchen: expected 0.2.41" in error for error in errors))


if __name__ == "__main__":
    unittest.main()

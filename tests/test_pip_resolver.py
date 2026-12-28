from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import venv
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.transaction_preparation import (
    write_artifact_requirement_files,
    build_pip_download_command,
    build_pip_install_command,
    build_rollback_commands,
)
from scripts.update_transaction import (
    build_transaction_plan,
    verify_install_artifacts,
    verify_rollback_artifacts,
)


def build_wheel(wheelhouse: Path, name: str, version: str, requires=()) -> Path:
    normalized = name.replace("-", "_")
    dist_info = f"{normalized}-{version}.dist-info"
    filename = f"{normalized}-{version}-py3-none-any.whl"
    path = wheelhouse / filename
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {name}\n"
        f"Version: {version}\n"
        + "".join(f"Requires-Dist: {requirement}\n" for requirement in requires)
        + "\n"
    ).encode("utf-8")
    wheel_metadata = (
        "Wheel-Version: 1.0\n"
        "Generator: dependency-resolver-test\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    files = {
        f"{dist_info}/METADATA": metadata,
        f"{dist_info}/WHEEL": wheel_metadata,
    }
    record_name = f"{dist_info}/RECORD"

    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        for filename_in_wheel, data in files.items():
            archive.writestr(filename_in_wheel, data)
        rows = []
        for filename_in_wheel, data in files.items():
            digest = base64.urlsafe_b64encode(
                hashlib.sha256(data).digest()
            ).decode("ascii").rstrip("=")
            rows.append(f"{filename_in_wheel},sha256={digest},{len(data)}")
        rows.append(f"{record_name},,")
        archive.writestr(record_name, "\n".join(rows) + "\n")

    return path


class PipResolverIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.wheelhouse = self.root / "wheelhouse"
        self.wheelhouse.mkdir()
        self.environment = self.root / "venv"
        venv.EnvBuilder(with_pip=True).create(self.environment)
        if sys.platform == "win32":
            self.python = self.environment / "Scripts" / "python.exe"
        else:
            self.python = self.environment / "bin" / "python"

        build_wheel(self.wheelhouse, "torch", "2.14.1+xpu")
        build_wheel(self.wheelhouse, "torch", "2.15.0")
        build_wheel(self.wheelhouse, "comfy-kitchen", "0.2.41")
        build_wheel(self.wheelhouse, "comfy-kitchen", "0.2.45")
        build_wheel(self.wheelhouse, "comfy-kitchen-xpu-runtime", "0.2.41")
        build_wheel(self.wheelhouse, "omni-xpu-kernel", "0.2.0b4+torch214.bmg")
        build_wheel(self.wheelhouse, "omni-xpu-kernel", "0.2.0b5+torch215.bmg")
        build_wheel(self.wheelhouse, "comfy-aimdo", "0.6.2")
        build_wheel(self.wheelhouse, "comfy-aimdo", "0.6.3")
        build_wheel(
            self.wheelhouse,
            "xpu-indirect-probe",
            "1.0",
            (
                "torch>=2.0",
                "comfy-kitchen>=0.2.0",
                "comfy-kitchen-xpu-runtime==0.2.41",
                "omni-xpu-kernel>=0.2.0b4",
            ),
        )
        build_wheel(
            self.wheelhouse,
            "xpu-conflict-probe",
            "1.0",
            ("omni-xpu-kernel>=0.2.0",),
        )

        self.constraints = self.root / "constraints.txt"
        self.constraints.write_text(
            "torch==2.14.1+xpu\n"
            "comfy-kitchen==0.2.41\n"
            "comfy-kitchen-xpu-runtime==0.2.41\n"
            "omni-xpu-kernel==0.2.0b4+torch214.bmg\n",
            encoding="utf-8",
        )
        self._run(
            "install",
            "--no-index",
            "--find-links",
            str(self.wheelhouse),
            "torch==2.14.1+xpu",
            "comfy-kitchen==0.2.41",
            "comfy-kitchen-xpu-runtime==0.2.41",
            "omni-xpu-kernel==0.2.0b4+torch214.bmg",
            "comfy-aimdo==0.6.2",
        )

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, *arguments, check=True):
        return subprocess.run(
            [str(self.python), "-m", "pip", *arguments],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=check,
        )

    def _dry_run(self, requirement: str, report: Path):
        requirements = self.root / "requirements.txt"
        requirements.write_text(requirement + "\n", encoding="utf-8")
        return self._run(
            "install",
            "--dry-run",
            "--report",
            str(report),
            "--no-index",
            "--find-links",
            str(self.wheelhouse),
            "-r",
            str(requirements),
            "-c",
            str(self.constraints),
            check=False,
        )

    def test_keeps_xpu_packages_installed_and_plans_official_update(self):
        report_path = self.root / "report.json"
        result = self._dry_run(
            "comfy-aimdo>=0.6.3\nxpu-indirect-probe==1.0",
            report_path,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

        report = json.loads(report_path.read_text(encoding="utf-8"))
        planned = {
            item["metadata"]["name"].lower(): item["metadata"]["version"]
            for item in report.get("install", [])
        }
        self.assertEqual(planned.get("comfy-aimdo"), "0.6.3")
        self.assertEqual(planned.get("xpu-indirect-probe"), "1.0")
        self.assertNotIn("torch", planned)
        self.assertNotIn("comfy-kitchen", planned)
        self.assertNotIn("comfy-kitchen-xpu-runtime", planned)
        self.assertNotIn("omni-xpu-kernel", planned)


    def test_report_to_hash_locked_download_and_artifact_verification(self):
        # Serve the temporary wheelhouse over HTTP so pip's report contains
        # ordinary HTTP artifact URLs, matching an index/find-links update.
        handler = lambda *args, **kwargs: SimpleHTTPRequestHandler(
            *args, directory=str(self.wheelhouse), **kwargs
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(thread.join, timeout=5)

        base_url = f"http://127.0.0.1:{server.server_port}/"
        report_path = self.root / "end-to-end-report.json"
        requirements = self.root / "end-to-end-requirements.txt"
        requirements.write_text(
            "comfy-aimdo>=0.6.3\n"
            "xpu-indirect-probe==1.0\n",
            encoding="utf-8",
        )
        result = self._run(
            "install", "--dry-run", "--report", str(report_path),
            "--find-links", base_url, "--find-links", str(self.wheelhouse),
            "-r", str(requirements), "-c", str(self.constraints),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

        report = json.loads(report_path.read_text(encoding="utf-8"))
        old_aimdo = self.wheelhouse / "comfy_aimdo-0.6.2-py3-none-any.whl"
        old_digest = hashlib.sha256(old_aimdo.read_bytes()).hexdigest()
        installed_versions = {
            "torch": "2.14.1+xpu",
            "comfy-kitchen": "0.2.41",
            "comfy-kitchen-xpu-runtime": "0.2.41",
            "omni-xpu-kernel": "0.2.0b4+torch214.bmg",
            "comfy-aimdo": "0.6.2",
        }
        plan = build_transaction_plan(
            report, installed_versions, {"comfy-aimdo": old_digest}
        )
        # The runtime plan entry point attaches this environment snapshot;
        # this test uses the pure planner directly, so provide the same field.
        plan["installed_versions"] = installed_versions
        self.assertEqual(plan["rollback_blockers"], [])
        self.assertIn(
            "comfy-aimdo",
            {item["name"] for item in plan["install"]},
        )
        self.assertNotIn(
            "torch",
            {item["name"] for item in plan["install"]},
        )

        runtime_manifest = {
            "torch": {"distribution": "torch", "version": "2.14.1+xpu"},
            "protected_distributions": [
                {"distribution": "comfy-kitchen", "version": "0.2.41"},
                {"distribution": "comfy-kitchen-xpu-runtime", "version": "0.2.41"},
                {"distribution": "omni-xpu-kernel", "version": "0.2.0b4+torch214.bmg"},
            ],
        }
        target_file, rollback_file = write_artifact_requirement_files(
            plan, runtime_manifest, self.root / "staging"
        )
        self.assertTrue(rollback_file.is_file())

        artifact_dir = self.root / "downloaded-artifacts"
        artifact_dir.mkdir()
        command = build_pip_download_command(
            self.python, target_file, artifact_dir
        )
        downloaded = subprocess.run(
            command, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, check=False,
        )
        self.assertEqual(downloaded.returncode, 0, downloaded.stdout)

        verified = verify_install_artifacts(plan, artifact_dir)
        self.assertEqual(
            {name for name, _digest in verified},
            {item["name"] for item in plan["install"]},
        )
        for name, digest in verified:
            expected = next(
                item["artifact_sha256"] for item in plan["install"]
                if item["name"] == name
            )
            self.assertEqual(digest, expected)

        # Fetch the exact original wheel using the rollback requirement's
        # version pin and SHA256, then verify both identity and provenance.
        rollback_dir = self.root / "downloaded-rollback-artifacts"
        rollback_dir.mkdir()
        rollback_command = build_pip_download_command(
            self.python, rollback_file, rollback_dir
        )
        # Restrict rollback retrieval to the same controlled wheelhouse used
        # to record the original artifact hash. Do not let pip substitute a
        # same-version wheel from the public index.
        rollback_command.extend([
            "--no-index",
            "--find-links",
            base_url,
        ])
        rollback_download = subprocess.run(
            rollback_command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        self.assertEqual(rollback_download.returncode, 0, rollback_download.stdout)

        rollback_verified = verify_rollback_artifacts(
            plan["rollback_requirements"],
            rollback_dir,
            {"comfy-aimdo": old_digest},
        )
        self.assertEqual(len(rollback_verified), 1)
        self.assertEqual(rollback_verified[0][0], "comfy-aimdo")
        self.assertEqual(
            rollback_verified[0][2],
            old_digest,
        )

        # Execute the staged update in this disposable venv. The install
        # command must use only the verified local wheel paths.
        install_command = build_pip_install_command(
            self.python, plan, artifact_dir
        )
        self.assertTrue(install_command)
        self.assertNotIn("-r", install_command)
        installed = subprocess.run(
            install_command, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, check=False,
        )
        self.assertEqual(installed.returncode, 0, installed.stdout)
        current = self._run(
            "show", "comfy-aimdo", "xpu-indirect-probe", check=False
        )
        self.assertEqual(current.returncode, 0, current.stdout)
        self.assertIn("Version: 0.6.3", current.stdout)
        self.assertIn("Version: 1.0", current.stdout)

        # Simulate a later update-stage failure and execute the planned
        # rollback: uninstall newly introduced packages, then restore the
        # exact previous comfy-aimdo wheel from the verified rollback cache.
        rollback_commands = build_rollback_commands(
            self.python, plan, rollback_file, rollback_dir
        )
        self.assertEqual(len(rollback_commands), 2)
        for rollback_command in rollback_commands:
            rolled_back = subprocess.run(
                rollback_command, text=True, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, check=False,
            )
            self.assertEqual(rolled_back.returncode, 0, rolled_back.stdout)

        restored = self._run(
            "show", "comfy-aimdo", check=False
        )
        self.assertEqual(restored.returncode, 0, restored.stdout)
        self.assertIn("Version: 0.6.2", restored.stdout)
        removed = self._run(
            "show", "xpu-indirect-probe", check=False
        )
        self.assertNotEqual(removed.returncode, 0, removed.stdout)

        # The protected XPU stack remains untouched across install/rollback.
        protected = self._run(
            "show", "torch", "comfy-kitchen",
            "comfy-kitchen-xpu-runtime", "omni-xpu-kernel",
            check=False,
        )
        self.assertEqual(protected.returncode, 0, protected.stdout)
        self.assertIn("Version: 2.14.1+xpu", protected.stdout)
        self.assertIn("Version: 0.2.41", protected.stdout)
        self.assertIn("Version: 0.2.0b4+torch214.bmg", protected.stdout)

    def test_stops_when_indirect_dependency_conflicts_with_xpu_pin(self):
        report_path = self.root / "conflict-report.json"
        result = self._dry_run("xpu-conflict-probe==1.0", report_path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ResolutionImpossible", result.stdout)


if __name__ == "__main__":
    unittest.main()

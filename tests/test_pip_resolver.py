from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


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
            "comfy-aimdo>=0.6.0\nxpu-indirect-probe==1.0",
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

    def test_stops_when_indirect_dependency_conflicts_with_xpu_pin(self):
        report_path = self.root / "conflict-report.json"
        result = self._dry_run("xpu-conflict-probe==1.0", report_path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ResolutionImpossible", result.stdout)


if __name__ == "__main__":
    unittest.main()

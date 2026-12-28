from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.update_transaction import (
    build_transaction_plan,
    load_transaction_journal,
    verify_install_artifacts,
    verify_rollback_artifacts,
    write_transaction_journal,
)


def report_entry(name, version, filename, data):
    return {
        "metadata": {"name": name, "version": version},
        "download_info": {
            "url": f"https://packages.example/{filename}",
            "archive_info": {
                "hashes": {"sha256": hashlib.sha256(data).hexdigest()}
            },
        },
    }


def make_wheel(path: Path, name: str, version: str):
    dist = name.replace("-", "_")
    info = f"{dist}-{version}.dist-info"
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            f"{info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n",
        )
        archive.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )


class TransactionPlanTests(unittest.TestCase):
    def test_records_replacements_and_new_packages(self):
        report = {
            "install": [
                report_entry("comfy-aimdo", "0.6.3", "comfy_aimdo-0.6.3.whl", b"aimdo"),
                report_entry("new-helper", "1.2.0", "new_helper-1.2.0.whl", b"helper"),
            ]
        }
        plan = build_transaction_plan(
            report,
            {"Comfy_Aimdo": "0.6.2", "torch": "2.14.1+xpu"},
        )
        self.assertEqual(plan["rollback_requirements"], ["comfy-aimdo==0.6.2"])
        self.assertEqual(plan["newly_introduced"], ["new-helper"])
        self.assertEqual(len(plan["install"]), 2)

    def test_rejects_report_without_sha256(self):
        report = {
            "install": [{
                "metadata": {"name": "demo", "version": "1.0"},
                "download_info": {
                    "url": "https://packages.example/demo-1.0.whl",
                    "archive_info": {"hashes": {}},
                },
            }]
        }
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            build_transaction_plan(report, {})

    def test_rejects_duplicate_normalized_names(self):
        report = {
            "install": [
                report_entry("demo-pkg", "1.0", "a.whl", b"wheel"),
                report_entry("demo_pkg", "1.1", "b.whl", b"wheel"),
            ]
        }
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            build_transaction_plan(report, {})

    def test_verifies_target_artifact_hash(self):
        data = b"target wheel bytes"
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", data)]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "demo-1.0.whl").write_bytes(data)
            self.assertEqual(len(verify_install_artifacts(plan, root)), 1)
            (root / "demo-1.0.whl").write_bytes(b"tampered")
            with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
                verify_install_artifacts(plan, root)

    def test_rejects_missing_target_artifact(self):
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", b"x")]},
            {},
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "missing"):
                verify_install_artifacts(plan, Path(temp))

    def test_verifies_exact_rollback_wheel_identity_and_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wheel = root / "comfy_aimdo-0.6.2-py3-none-any.whl"
            make_wheel(wheel, "comfy-aimdo", "0.6.2")
            records = verify_rollback_artifacts(["comfy-aimdo==0.6.2"], root)
            self.assertEqual(records[0][0], "comfy-aimdo")
            self.assertEqual(records[0][1], wheel.name)
            self.assertEqual(records[0][2], hashlib.sha256(wheel.read_bytes()).hexdigest())

    def test_rejects_missing_or_wrong_rollback_wheel(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_wheel(root / "comfy_aimdo-0.6.3-py3-none-any.whl", "comfy-aimdo", "0.6.3")
            with self.assertRaisesRegex(RuntimeError, "Missing verified rollback"):
                verify_rollback_artifacts(["comfy-aimdo==0.6.2"], root)

    def test_journal_round_trip_and_phase_validation(self):
        plan = build_transaction_plan(
            {"install": [report_entry("demo", "1.0", "demo-1.0.whl", b"x")]},
            {"demo": "0.9"},
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transaction.json"
            rollback = [("demo", "demo-0.9.whl", "a" * 64)]
            write_transaction_journal(path, plan, rollback_artifacts=rollback)
            loaded = load_transaction_journal(path)
            self.assertEqual(loaded["phase"], "prepared")
            self.assertEqual(loaded["rollback_requirements"], ["demo==0.9"])
            self.assertEqual(loaded["rollback_artifacts"][0]["name"], "demo")

            write_transaction_journal(path, plan, phase="rolling_back")
            self.assertEqual(load_transaction_journal(path)["phase"], "rolling_back")
            with self.assertRaisesRegex(RuntimeError, "Invalid transaction phase"):
                write_transaction_journal(path, plan, phase="finished")


if __name__ == "__main__":
    unittest.main()

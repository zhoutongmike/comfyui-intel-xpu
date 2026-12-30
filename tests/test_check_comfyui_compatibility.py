import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from scripts.check_comfyui_compatibility import (
    main,
    read_installed_comfyui_version,
)


class ReadInstalledVersionTests(unittest.TestCase):
    def make_portable(self, directory, source):
        root = Path(directory)
        comfyui = root / "ComfyUI"
        comfyui.mkdir(parents=True)
        (comfyui / "comfyui_version.py").write_text(source, encoding="utf-8")
        return root

    def test_reads_version_assignment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(
                directory,
                '__version__ = "0.50.0"\n',
            )
            self.assertEqual(read_installed_comfyui_version(root), "0.50.0")

    def test_does_not_execute_version_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(
                directory,
                '__version__ = "0.50.0"\n'
                'raise RuntimeError("must not execute")\n',
            )
            self.assertEqual(read_installed_comfyui_version(root), "0.50.0")

    def test_rejects_missing_version_file(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "Cannot find"):
                read_installed_comfyui_version(directory)

    def test_rejects_unparseable_version_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(directory, 'VERSION = "0.50.0"\n')
            with self.assertRaisesRegex(RuntimeError, "Cannot parse"):
                read_installed_comfyui_version(root)


class CompatibilityCliTests(unittest.TestCase):
    def make_portable(self, directory, version):
        root = Path(directory)
        comfyui = root / "ComfyUI"
        comfyui.mkdir(parents=True)
        (comfyui / "comfyui_version.py").write_text(
            f'__version__ = "{version}"\n',
            encoding="utf-8",
        )
        return root

    def run_cli(self, root):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--portable-root", str(root)])
        return code, output.getvalue()

    def test_reports_verified_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(directory, "0.49.0")
            code, output = self.run_cli(root)
            self.assertEqual(code, 0)
            self.assertIn("Result: VERIFIED", output)
            self.assertIn("XPU bundle:        v0.1.0", output)

    def test_reports_newer_unverified_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(directory, "0.50.0")
            code, output = self.run_cli(root)
            self.assertEqual(code, 0)
            self.assertIn("NEWER, NOT VERIFIED", output)
            self.assertIn("0.49.0", output)

    def test_reports_older_unverified_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(directory, "0.48.0")
            code, output = self.run_cli(root)
            self.assertEqual(code, 0)
            self.assertIn("OLDER, NOT VERIFIED", output)

    def test_invalid_version_returns_error_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_portable(directory, "main")
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                code = main(["--portable-root", str(root)])
            self.assertEqual(code, 2)
            self.assertIn("Compatibility check failed", error.getvalue())


if __name__ == "__main__":
    unittest.main()

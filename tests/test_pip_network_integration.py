from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.pip_network import PipNetworkConfig
from scripts.update_portable import _ensure_pip_connectivity


class PipConnectivityIntegrationTests(unittest.TestCase):
    def test_direct_connectivity_succeeds_without_prompt(self):
        network = PipNetworkConfig()
        with patch("scripts.update_portable._run_command") as run, patch(
            "builtins.input", side_effect=AssertionError("unexpected prompt")
        ):
            _ensure_pip_connectivity(Path("python.exe"), network)
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["label"], "Test PyPI connectivity")
        self.assertIsNone(network.proxy)
        self.assertIsNone(network.index_url)

    def test_existing_proxy_is_tested_and_retained(self):
        network = PipNetworkConfig(proxy="http://127.0.0.1:8080")
        with patch("scripts.update_portable._run_command") as run, patch(
            "builtins.input", side_effect=AssertionError("unexpected prompt")
        ):
            _ensure_pip_connectivity(Path("python.exe"), network)
        self.assertIn("--proxy", run.call_args.args[0])
        self.assertEqual(network.proxy, "http://127.0.0.1:8080")

    def test_failed_direct_probe_accepts_pypi_mirror(self):
        network = PipNetworkConfig()
        with patch(
            "scripts.update_portable._run_command",
            side_effect=[RuntimeError("direct connection failed"), None],
        ) as run, patch(
            "builtins.input", return_value="https://mirror.example/simple/"
        ):
            _ensure_pip_connectivity(Path("python.exe"), network)
        self.assertEqual(network.index_url, "https://mirror.example/simple/")
        self.assertEqual(run.call_count, 2)
        self.assertIn("--index-url", run.call_args.args[0])

    def test_failed_direct_probe_accepts_proxy_and_keeps_it_for_later_pip(self):
        network = PipNetworkConfig()
        proxy = "http://user:secret@127.0.0.1:8080"
        with patch(
            "scripts.update_portable._run_command",
            side_effect=[RuntimeError("direct connection failed"), None],
        ), patch("builtins.input", return_value=proxy):
            _ensure_pip_connectivity(Path("python.exe"), network)
        self.assertEqual(network.proxy, proxy)

    def test_probe_failure_output_redacts_proxy_credentials(self):
        network = PipNetworkConfig()
        proxy = "http://user:secret@127.0.0.1:8080"
        output = io.StringIO()
        with patch(
            "scripts.update_portable._run_command",
            side_effect=[
                RuntimeError("direct connection failed"),
                RuntimeError(f"failed to connect to {proxy}"),
            ],
        ), patch("builtins.input", side_effect=[proxy, ""]), redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                _ensure_pip_connectivity(Path("python.exe"), network)
        self.assertNotIn("secret", output.getvalue())
        self.assertNotIn("user@", output.getvalue())


if __name__ == "__main__":
    unittest.main()

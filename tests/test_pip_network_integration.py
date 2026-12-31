from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.pip_network import PipNetworkConfig
from scripts.update_comfyui import classify_pip_network_url, sanitize_artifact_url
from scripts.update_portable import _sanitize_pip_report, _sanitize_plan_artifact_urls, _write_sanitized_pip_report
from scripts.update_portable import _ensure_pip_connectivity, PipNetworkOperationError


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
            side_effect=[PipNetworkOperationError("direct connection failed"), None],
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
            side_effect=[PipNetworkOperationError("direct connection failed"), None],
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
                PipNetworkOperationError("direct connection failed"),
                PipNetworkOperationError(f"ProxyError: failed to connect to {proxy}"),
            ],
        ), patch("builtins.input", side_effect=[proxy, ""]), redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                _ensure_pip_connectivity(Path("python.exe"), network)
        self.assertNotIn("secret", output.getvalue())
        self.assertNotIn("user@", output.getvalue())

    def test_pip_url_classifier_does_not_treat_git_urls_as_indexes(self):
        self.assertEqual(classify_pip_network_url("https://proxy.example:8080"), "proxy")
        self.assertEqual(classify_pip_network_url("https://mirror.example/simple/"), "index")
        self.assertEqual(classify_pip_network_url("https://proxy.example/repo.git"), "proxy")

    def test_pip_report_sanitization_removes_url_secrets_without_changing_path(self):
        report = {
            "install": [{
                "download_info": {
                    "url": "https://user:password@packages.example/files/pkg.whl?token=secret#fragment",
                    "archive_info": {"hashes": {"sha256": "a" * 64}},
                }
            }]
        }
        safe = _sanitize_pip_report(report)
        url = safe["install"][0]["download_info"]["url"]
        self.assertEqual(url, "https://packages.example/files/pkg.whl")
        for secret in ("user", "password", "secret", "fragment"):
            self.assertNotIn(secret, url)
        self.assertEqual(report["install"][0]["download_info"]["url"].split("?")[0],
                         "https://user:password@packages.example/files/pkg.whl")

    def test_artifact_url_sanitizer_keeps_host_and_path_only(self):
        self.assertEqual(
            sanitize_artifact_url(
                "https://user:password@packages.example:8443/files/pkg.whl?token=secret#fragment"
            ),
            "https://packages.example:8443/files/pkg.whl",
        )

    def test_sanitized_report_is_written_as_valid_json(self):
        import json
        import tempfile

        report = {
            "install": [{
                "download_info": {
                    "url": "https://user:password@packages.example/pkg.whl?token=secret#fragment"
                }
            }]
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "pip-report.json"
            _write_sanitized_pip_report(path, report)
            raw = path.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))
            loaded = json.loads(raw)
        url = loaded["install"][0]["download_info"]["url"]
        self.assertEqual(url, "https://packages.example/pkg.whl")
        for secret in ("user", "password", "secret", "fragment"):
            self.assertNotIn(secret, raw)

    def test_transaction_plan_urls_are_sanitized_before_persistence(self):
        plan = {"install": [{
            "artifact_url": "https://user:password@packages.example/pkg.whl?token=secret#fragment"
        }]}
        _sanitize_plan_artifact_urls(plan)
        url = plan["install"][0]["artifact_url"]
        for secret in ("user", "password", "secret", "fragment"):
            self.assertNotIn(secret, url)
        self.assertEqual(url, "https://packages.example/pkg.whl")


if __name__ == "__main__":
    unittest.main()

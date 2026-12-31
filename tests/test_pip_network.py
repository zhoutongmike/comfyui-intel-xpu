from __future__ import annotations

import unittest
from pathlib import Path

from scripts.pip_network import PipNetworkConfig, pip_network_args
from scripts.transaction_preparation import (
    build_pip_connectivity_command,
    build_pip_download_command,
    build_pip_dry_run_command,
)


class PipNetworkTests(unittest.TestCase):
    def test_default_connectivity_probe_uses_pip_index_without_mutation(self):
        command = build_pip_connectivity_command(Path("python.exe"))
        self.assertEqual(command[:6], [
            "python.exe", "-m", "pip", "index", "versions", "pip"
        ])
        self.assertIn("--no-input", command)
        self.assertNotIn("install", command)
        self.assertNotIn("--proxy", command)
        self.assertNotIn("--index-url", command)

    def test_proxy_is_applied_to_connectivity_and_all_online_operations(self):
        network = PipNetworkConfig(proxy="http://user:secret@127.0.0.1:8080")
        commands = [
            build_pip_connectivity_command(Path("python.exe"), network),
            build_pip_dry_run_command(
                Path("python.exe"), Path("requirements.txt"),
                Path("constraints.txt"), Path("report.json"), network,
            ),
            build_pip_download_command(
                Path("python.exe"), Path("artifacts.txt"), Path("wheels"), network,
            ),
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertIn("--proxy", command)
                self.assertIn(network.proxy, command)
                self.assertNotIn("--index-url", command)

    def test_index_mirror_is_applied_to_pip_only(self):
        network = PipNetworkConfig(index_url="https://mirror.example/simple")
        for command in (
            build_pip_connectivity_command(Path("python.exe"), network),
            build_pip_dry_run_command(
                Path("python.exe"), Path("requirements.txt"),
                Path("constraints.txt"), Path("report.json"), network,
            ),
            build_pip_download_command(
                Path("python.exe"), Path("artifacts.txt"), Path("wheels"), network,
            ),
        ):
            with self.subTest(command=command):
                self.assertIn("--index-url", command)
                self.assertIn(network.index_url, command)
                self.assertNotIn("--proxy", command)

    def test_proxy_and_index_can_be_combined(self):
        network = PipNetworkConfig(
            proxy="http://127.0.0.1:8080",
            index_url="https://mirror.example/simple",
        )
        args = pip_network_args(network)
        self.assertEqual(args, [
            "--proxy", "http://127.0.0.1:8080",
            "--index-url", "https://mirror.example/simple",
        ])

    def test_no_network_config_preserves_default_commands(self):
        self.assertEqual(
            pip_network_args(None),
            [],
        )
        dry_run = build_pip_dry_run_command(
            Path("python.exe"), Path("requirements.txt"),
            Path("constraints.txt"), Path("report.json"),
        )
        download = build_pip_download_command(
            Path("python.exe"), Path("artifacts.txt"), Path("wheels"),
        )
        self.assertNotIn("--proxy", dry_run + download)
        self.assertNotIn("--index-url", dry_run + download)


if __name__ == "__main__":
    unittest.main()

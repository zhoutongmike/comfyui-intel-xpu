from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts import update_comfyui as updater


class NetworkOptionTests(unittest.TestCase):
    def test_url_classification_uses_only_url_path_suffix(self):
        cases = {
            "https://proxy.example": "proxy",
            "http://127.0.0.1:8080": "proxy",
            "https://mirror.example/github/ComfyUI/": "mirror",
            "https://mirror.example/ComfyUI.git": "mirror",
            "https://proxy.example/api?next=/": "proxy",
            "https://proxy.example/api?next=.git": "proxy",
            "https://mirror.example/ComfyUI.git?token=secret": "mirror",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(updater.classify_network_url(value), expected)

    def test_url_classification_rejects_non_http_urls(self):
        for value in ("", "ftp://mirror.example/repo.git", "https:///missing-host"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "valid HTTP"):
                    updater.classify_network_url(value)

    def test_explicit_network_options_are_mutually_exclusive(self):
        with self.assertRaisesRegex(RuntimeError, "either --proxy or --mirror"):
            updater.validate_network_options(
                "http://127.0.0.1:8080", "https://mirror.example/repo.git"
            )

    def test_explicit_proxy_and_mirror_suffix_validation(self):
        updater.validate_network_options(proxy="http://127.0.0.1:8080")
        updater.validate_network_options(mirror="https://mirror.example/repo.git")
        updater.validate_network_options(mirror="https://mirror.example/repo/")
        with self.assertRaisesRegex(RuntimeError, "--proxy URL"):
            updater.validate_network_options(proxy="https://mirror.example/repo/")
        with self.assertRaisesRegex(RuntimeError, "--mirror URL"):
            updater.validate_network_options(mirror="http://127.0.0.1:8080")

    def test_mirror_prefix_is_expanded_to_official_repository_url(self):
        self.assertEqual(
            updater.resolve_mirror_remote_url("https://gh-proxy.com/"),
            "https://gh-proxy.com/https://github.com/Comfy-Org/ComfyUI.git",
        )

    def test_complete_mirror_repository_url_is_used_unchanged(self):
        mirror = "https://mirror.example/ComfyUI.git"
        self.assertEqual(updater.resolve_mirror_remote_url(mirror), mirror)

    def test_explicit_proxy_is_used_first_without_direct_fallback(self):
        repo = MagicMock()
        remote = MagicMock(url="https://github.com/Comfy-Org/ComfyUI.git")
        expected = object()
        with patch.object(
            updater, "fetch_tag", return_value=expected
        ) as fetch, patch.object(
            updater, "resolve_release_tag", return_value=expected
        ), patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            result = updater.obtain_release_tag(
                repo, remote, "0.50.0", proxy="http://127.0.0.1:8080"
            )
        self.assertIs(result, expected)
        fetch.assert_called_once_with(
            repo, remote.url, "0.50.0",
            proxy="http://127.0.0.1:8080", mirror=None,
        )

    def test_explicit_mirror_is_used_first_without_direct_fallback(self):
        repo = MagicMock()
        remote = MagicMock(url="https://github.com/Comfy-Org/ComfyUI.git")
        expected = object()
        mirror = "https://gh-proxy.com/"
        with patch.object(
            updater, "fetch_tag", return_value=expected
        ) as fetch, patch.object(
            updater, "resolve_release_tag", return_value=expected
        ), patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            result = updater.obtain_release_tag(
                repo, remote, "0.50.0", mirror=mirror
            )
        self.assertIs(result, expected)
        fetch.assert_called_once_with(
            repo, remote.url, "0.50.0", proxy=None, mirror=mirror
        )

    def test_direct_failure_then_proxy_uses_isolated_fetch_retry(self):
        repo = MagicMock()
        remote = MagicMock(url="https://github.com/Comfy-Org/ComfyUI.git")
        expected = object()
        proxy = "http://127.0.0.1:8080"
        with patch.object(
            updater, "fetch_tag",
            side_effect=[RuntimeError("direct failed"), expected],
        ) as fetch, patch.object(
            updater, "resolve_release_tag", return_value=expected
        ), patch("builtins.input", return_value=proxy):
            result = updater.obtain_release_tag(repo, remote, "0.50.0")
        self.assertIs(result, expected)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[1].kwargs, {"proxy": proxy, "mirror": None})

    def test_explicit_retry_failure_redacts_secret(self):
        repo = MagicMock()
        remote = MagicMock(url="https://github.com/Comfy-Org/ComfyUI.git")
        proxy = "http://user:password@proxy.example"
        with patch.object(
            updater, "fetch_tag",
            side_effect=RuntimeError(
                "failed https://user:password@proxy.example/?token=secret"
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                updater.obtain_release_tag(repo, remote, "0.50.0", proxy=proxy)
        for secret in ("password", "secret", "user"):
            self.assertNotIn(secret, str(caught.exception))

    def test_empty_input_cancels_without_resolving_tag(self):
        repo = MagicMock()
        remote = MagicMock(url="https://github.com/Comfy-Org/ComfyUI.git")
        with patch.object(
            updater, "fetch_tag", side_effect=RuntimeError("direct failed")
        ), patch.object(updater, "resolve_release_tag") as resolve, patch(
            "builtins.input", return_value=""
        ):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                updater.obtain_release_tag(repo, remote, "0.50.0")
        resolve.assert_not_called()

    def test_url_redaction_removes_userinfo_query_and_fragment(self):
        message = (
            "failed https://user:password@mirror.example/repo.git"
            "?token=secret#private"
        )
        redacted = updater.redact_url_credentials(message)
        for secret in ("user", "password", "secret", "private"):
            self.assertNotIn(secret, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_proxy_selected_during_github_fallback_is_shared_with_pip(self):
        from scripts.pip_network import PipNetworkConfig
        repo = MagicMock()
        remote = MagicMock(url="https://github.com/Comfy-Org/ComfyUI.git")
        config = PipNetworkConfig()
        with patch.object(
            updater, "fetch_tag",
            side_effect=[RuntimeError("direct failed"), object()],
        ), patch.object(updater, "resolve_release_tag", return_value=object()), patch(
            "builtins.input", return_value="http://127.0.0.1:8080"
        ):
            updater.obtain_release_tag(
                repo, remote, "0.50.0", pip_network=config
            )
        self.assertEqual(config.proxy, "http://127.0.0.1:8080")


    def test_network_prompts_are_bilingual(self):
        source = Path(updater.__file__).read_text(encoding="utf-8")
        required = (
            "请输入有效的 HTTP(S) URL。",
            "The supplied network URL must be a valid HTTP(S) URL.",
            "请指定 --proxy 或 --mirror 中的一个。",
            "Specify either --proxy or --mirror, not both.",
            "正在通过隔离 Git fetch 测试提供的代理",
            "Testing the supplied proxy using an isolated Git fetch",
            "正在通过隔离 Git fetch 测试提供的 GitHub 镜像",
            "Testing the supplied GitHub mirror using an isolated Git fetch",
            "GitHub 直连失败。",
            "Direct GitHub fetch failed.",
            "GitHub 获取已取消，未修改任何源文件。",
            "GitHub fetch was cancelled. No source files were changed.",
            "请输入另一个网络 URL，或直接按 Enter 取消。",
            "Enter another network URL, or press Enter to cancel.",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, source)

if __name__ == "__main__":
    unittest.main()

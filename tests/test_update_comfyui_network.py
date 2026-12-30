from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from scripts import update_comfyui as updater


class NetworkFetchTests(unittest.TestCase):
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

    def test_direct_success_does_not_prompt(self):
        repo = MagicMock()
        remote = MagicMock()
        expected = object()
        with patch.object(updater, "fetch_tag") as fetch, \
             patch.object(updater, "resolve_release_tag", return_value=expected), \
             patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            result = updater.obtain_release_tag(repo, remote, "0.50.0")
        self.assertIs(result, expected)
        fetch.assert_called_once_with(remote, "0.50.0")

    def test_direct_failure_then_proxy_uses_only_proxy_retry(self):
        repo = MagicMock()
        remote = MagicMock()
        expected = object()
        proxy = "http://127.0.0.1:8080"
        with patch.object(
            updater, "fetch_tag",
            side_effect=[RuntimeError("direct failed"), None],
        ) as fetch, patch.object(
            updater, "resolve_release_tag", return_value=expected
        ), patch("builtins.input", return_value=proxy):
            result = updater.obtain_release_tag(repo, remote, "0.50.0")
        self.assertIs(result, expected)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[1].kwargs, {"proxy": proxy})
        repo.remotes.create_anonymous.assert_not_called()

    def test_direct_failure_then_mirror_uses_temporary_anonymous_remote(self):
        repo = MagicMock()
        remote = MagicMock()
        mirror_remote = MagicMock()
        repo.remotes.create_anonymous.return_value = mirror_remote
        expected = object()
        mirror = "https://mirror.example/ComfyUI.git"
        with patch.object(
            updater, "fetch_tag",
            side_effect=[RuntimeError("direct failed"), None],
        ) as fetch, patch.object(
            updater, "resolve_release_tag", return_value=expected
        ), patch("builtins.input", return_value=mirror):
            result = updater.obtain_release_tag(repo, remote, "0.50.0")
        self.assertIs(result, expected)
        repo.remotes.create_anonymous.assert_called_once_with(mirror)
        self.assertEqual(fetch.call_args_list[1].args, (mirror_remote, "0.50.0"))
        self.assertEqual(fetch.call_args_list[1].kwargs, {})
        remote.set_url.assert_not_called()

    def test_failed_retry_allows_replacement_url_without_changing_mode_implicitly(self):
        repo = MagicMock()
        remote = MagicMock()
        replacement_proxy = "http://127.0.0.1:9000"
        with patch.object(
            updater, "fetch_tag",
            side_effect=[RuntimeError("direct failed"), RuntimeError("proxy failed"), None],
        ) as fetch, patch.object(
            updater, "resolve_release_tag", return_value="resolved"
        ), patch(
            "builtins.input",
            side_effect=["http://127.0.0.1:8000", replacement_proxy],
        ):
            result = updater.obtain_release_tag(repo, remote, "0.50.0")
        self.assertEqual(result, "resolved")
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(fetch.call_args_list[1].kwargs, {"proxy": "http://127.0.0.1:8000"})
        self.assertEqual(fetch.call_args_list[2].kwargs, {"proxy": replacement_proxy})
        repo.remotes.create_anonymous.assert_not_called()

    def test_empty_input_cancels_without_resolving_or_mutating_repository(self):
        repo = MagicMock()
        remote = MagicMock()
        with patch.object(
            updater, "fetch_tag", side_effect=RuntimeError("direct failed")
        ), patch.object(
            updater, "resolve_release_tag"
        ) as resolve, patch("builtins.input", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                updater.obtain_release_tag(repo, remote, "0.50.0")
        resolve.assert_not_called()
        repo.remotes.create_anonymous.assert_not_called()

    def test_invalid_input_is_rejected_without_fallback_guessing(self):
        repo = MagicMock()
        remote = MagicMock()
        with patch.object(
            updater, "fetch_tag", side_effect=RuntimeError("direct failed")
        ), patch("builtins.input", return_value="not a URL"):
            with self.assertRaisesRegex(RuntimeError, "valid HTTP"):
                updater.obtain_release_tag(repo, remote, "0.50.0")
        repo.remotes.create_anonymous.assert_not_called()

    def test_url_redaction_removes_userinfo_query_and_fragment(self):
        message = (
            "failed https://user:password@mirror.example/repo.git"
            "?token=secret#private"
        )
        redacted = updater.redact_url_credentials(message)
        self.assertNotIn("user", redacted)
        self.assertNotIn("password", redacted)
        self.assertNotIn("secret", redacted)
        self.assertNotIn("private", redacted)
        self.assertIn("[REDACTED]", redacted)


if __name__ == "__main__":
    unittest.main()

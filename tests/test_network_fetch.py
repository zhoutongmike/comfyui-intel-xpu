from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts import network_fetch, update_comfyui as updater


class IsolatedFetchTests(unittest.TestCase):
    def test_worker_sets_libgit2_timeouts_and_fetches_exact_tag(self):
        fake_repo = MagicMock()
        fake_remote = MagicMock()
        fake_repo.remotes.create_anonymous.return_value = fake_remote
        fake_repo.revparse_single.return_value.peel.return_value.id = "commit-id"

        with patch.object(network_fetch.pygit2, "settings") as settings, \
             patch.object(network_fetch.pygit2, "init_repository", return_value=fake_repo), \
             patch.object(network_fetch, "print", create=True) as output:
            result = network_fetch._worker_main([
                "--worker", "--repository", "scratch.git",
                "--remote-url", "https://example.invalid/repo.git",
                "--version", "0.50.0",
            ])

        self.assertEqual(result, 0)
        self.assertEqual(settings.server_connect_timeout, network_fetch.CONNECT_TIMEOUT_MS)
        self.assertEqual(settings.server_timeout, network_fetch.SERVER_TIMEOUT_MS)
        fake_remote.fetch.assert_called_once_with(
            ["+refs/tags/v0.50.0:refs/tags/v0.50.0"], proxy=None
        )
        self.assertTrue(json.loads(output.call_args.args[0])["ok"])

    def test_worker_redacts_credentials_on_failure(self):
        fake_repo = MagicMock()
        fake_remote = MagicMock()
        fake_repo.remotes.create_anonymous.return_value = fake_remote
        fake_remote.fetch.side_effect = RuntimeError(
            "failed https://alice:secret@example.invalid/repo.git?token=private#fragment"
        )
        with patch.object(network_fetch.pygit2, "settings"), \
             patch.object(network_fetch.pygit2, "init_repository", return_value=fake_repo), \
             patch.object(network_fetch, "print") as output:
            result = network_fetch._worker_main([
                "--worker", "--repository", "scratch.git",
                "--remote-url", "https://example.invalid/repo.git",
                "--version", "0.50.0",
            ])
        self.assertEqual(result, 1)
        payload = json.loads(output.call_args.args[0])
        self.assertFalse(payload["ok"])
        for secret in ("alice", "secret", "private", "fragment"):
            self.assertNotIn(secret, payload["error"])

    def test_fetch_timeout_is_bounded_and_scratch_is_removed(self):
        repo = MagicMock()
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(network_fetch.subprocess, "run", side_effect=subprocess.TimeoutExpired("worker", 1)) as run:
            with self.assertRaisesRegex(RuntimeError, "total time limit"):
                network_fetch.fetch_release_tag(
                    repo, "0.50.0", timeout=1, scratch_parent=temp
                )
            run.assert_called_once()
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_failed_worker_does_not_import_objects_into_target_repo(self):
        repo = MagicMock()
        completed = subprocess.CompletedProcess(
            args=["worker"], returncode=1,
            stdout=json.dumps({"ok": False, "error": "remote unavailable"}),
            stderr="",
        )
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(network_fetch.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(RuntimeError, "remote unavailable"):
                network_fetch.fetch_release_tag(
                    repo, "0.50.0", timeout=5, scratch_parent=temp
                )
            # The assertion must run before TemporaryDirectory removes temp.
            self.assertEqual(list(Path(temp).iterdir()), [])
        repo.remotes.create_anonymous.assert_not_called()

    def test_success_imports_only_after_worker_success(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = MagicMock()
            repo.path = str(Path(temp) / "destination.git")
            Path(repo.path, "objects").mkdir(parents=True)
            local_oid = MagicMock()
            commit = MagicMock()
            repo.revparse_single.return_value.peel.return_value = commit
            completed = subprocess.CompletedProcess(
                args=["worker"], returncode=0,
                stdout=json.dumps({"ok": True, "commit": "a" * 40}),
                stderr="",
            )
            with patch.object(network_fetch.subprocess, "run", return_value=completed), \
                 patch.object(network_fetch.shutil, "copytree") as copytree, \
                 patch.object(network_fetch.pygit2, "Oid", return_value=local_oid) as oid:
                result = network_fetch.fetch_release_tag(
                    repo, "0.50.0", timeout=5, scratch_parent=temp
                )
            self.assertIs(result, commit)
            copytree.assert_called_once()
            oid.assert_called_once_with(hex="a" * 40)
            repo.references.create.assert_called_once_with(
                "refs/tags/v0.50.0", local_oid, force=True
            )
            self.assertEqual(
                [p for p in Path(temp).iterdir() if p.name != "destination.git"], []
            )

    def test_cleanup_retries_transient_windows_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = MagicMock()
            repo.path = str(Path(temp) / "destination.git")
            Path(repo.path, "objects").mkdir(parents=True)
            completed = subprocess.CompletedProcess(
                args=["worker"], returncode=0,
                stdout=json.dumps({"ok": True, "commit": "a" * 40}),
                stderr="",
            )
            real_rmtree = network_fetch.shutil.rmtree
            calls = {"count": 0}
            def flaky_rmtree(path):
                calls["count"] += 1
                if calls["count"] < 3:
                    raise PermissionError("sharing violation")
                return real_rmtree(path)
            with patch.object(network_fetch.subprocess, "run", return_value=completed), \
                 patch.object(network_fetch.shutil, "copytree"), \
                 patch.object(network_fetch.shutil, "rmtree", side_effect=flaky_rmtree), \
                 patch.object(network_fetch.pygit2, "Oid", return_value=MagicMock()):
                # The test focuses on cleanup retry; the repository mock supplies
                # the imported commit wrapper.
                repo.revparse_single.return_value.peel.return_value = MagicMock()
                network_fetch.fetch_release_tag(
                    repo, "0.50.0", timeout=5, scratch_parent=temp
                )
            self.assertEqual(calls["count"], 3)

    def test_stale_owned_scratch_directory_is_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            stale = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}stale"
            stale.mkdir()
            (stale / network_fetch.SCRATCH_MARKER).write_text(
                network_fetch._scratch_marker_content(), encoding="utf-8"
            )
            (stale / "leftover.txt").write_text("leftover", encoding="utf-8")

            with patch.object(network_fetch, "_process_is_alive", return_value=False):
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (1, 0))
            self.assertFalse(stale.exists())


    def test_stale_cleanup_rejects_unmarked_and_wrong_marker_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            unmarked = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}unmarked"
            unmarked.mkdir()
            wrong = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}wrong"
            wrong.mkdir()
            (wrong / network_fetch.SCRATCH_MARKER).write_text(
                "not owned by this updater", encoding="utf-8"
            )

            cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (0, 0))
            self.assertTrue(unmarked.is_dir())
            self.assertTrue(wrong.is_dir())

    def test_stale_cleanup_is_idempotent_when_directory_is_already_gone(self):
        with tempfile.TemporaryDirectory() as temp:
            cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)
            self.assertEqual((cleaned, retained), (0, 0))

    def test_stale_cleanup_retries_transient_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            stale = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}locked"
            stale.mkdir()
            (stale / network_fetch.SCRATCH_MARKER).write_text(
                network_fetch._scratch_marker_content(), encoding="utf-8"
            )
            real_rmtree = network_fetch.shutil.rmtree
            calls = {"count": 0}

            def flaky_rmtree(path):
                calls["count"] += 1
                if calls["count"] < 2:
                    raise PermissionError("sharing violation")
                return real_rmtree(path)

            with (
                patch.object(network_fetch.os, "kill", side_effect=ProcessLookupError),
                patch.object(network_fetch.shutil, "rmtree", side_effect=flaky_rmtree),
            ):
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (1, 0))
            self.assertEqual(calls["count"], 2)
            self.assertFalse(stale.exists())

    def test_unknown_process_state_preserves_scratch_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            uncertain = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}uncertain"
            uncertain.mkdir()
            (uncertain / network_fetch.SCRATCH_MARKER).write_text(
                network_fetch._scratch_marker_content(), encoding="utf-8"
            )

            with patch.object(network_fetch, "_process_is_alive", return_value=None):
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (0, 0))
            self.assertTrue(uncertain.is_dir())

    def test_stale_cleanup_preserves_directory_owned_by_live_process(self):
        with tempfile.TemporaryDirectory() as temp:
            active = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}active"
            active.mkdir()
            (active / network_fetch.SCRATCH_MARKER).write_text(
                network_fetch._scratch_marker_content(), encoding="utf-8"
            )

            with patch.object(network_fetch, "_process_is_alive", return_value=True):
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (0, 0))
            self.assertTrue(active.is_dir())

    def test_fetch_tag_delegates_to_isolated_worker(self):
        repo = MagicMock()
        remote_url = "https://github.com/Comfy-Org/ComfyUI.git"
        expected = object()
        with patch.object(network_fetch, "fetch_release_tag", return_value=expected) as fetch:
            result = updater.fetch_tag(
                repo, remote_url, "0.50.0", proxy="http://127.0.0.1:8080"
            )
        self.assertIs(result, expected)
        fetch.assert_called_once_with(
            repo, "0.50.0", remote_url=remote_url,
            proxy="http://127.0.0.1:8080",
        )

    def test_fetch_tag_expands_mirror_before_isolated_worker(self):
        repo = MagicMock()
        remote_url = "https://github.com/Comfy-Org/ComfyUI.git"
        mirror = "https://gh-proxy.example/"
        expected = object()
        with patch.object(network_fetch, "fetch_release_tag", return_value=expected) as fetch:
            result = updater.fetch_tag(
                repo, remote_url, "0.50.0", mirror=mirror
            )
        self.assertIs(result, expected)
        fetch.assert_called_once_with(
            repo, "0.50.0",
            remote_url="https://gh-proxy.example/https://github.com/Comfy-Org/ComfyUI.git",
            proxy=None,
        )


if __name__ == "__main__":
    unittest.main()

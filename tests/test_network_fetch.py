from __future__ import annotations

import json
import os
from pathlib import Path
import stat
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

    @unittest.skipUnless(os.name == "nt", "Windows read-only attribute behavior")
    def test_remove_scratch_directory_clears_readonly_pack_files(self):
        with tempfile.TemporaryDirectory() as temp:
            scratch = Path(temp) / "owned-scratch"
            pack_dir = scratch / "objects.git" / "objects" / "pack"
            pack_dir.mkdir(parents=True)

            pack = pack_dir / "pack-test.pack"
            index = pack_dir / "pack-test.idx"
            pack.write_bytes(b"pack")
            index.write_bytes(b"index")

            pack.chmod(stat.S_IREAD)
            index.chmod(stat.S_IREAD)

            self.assertTrue(pack.stat().st_mode & stat.S_IWRITE == 0)
            self.assertTrue(index.stat().st_mode & stat.S_IWRITE == 0)

            error = network_fetch._remove_scratch_directory(scratch)

            self.assertIsNone(error)
            self.assertFalse(scratch.exists())

    def test_fetch_timeout_is_bounded_and_scratch_is_removed(self):
        repo = MagicMock()
        worker = MagicMock()
        worker.pid = 12345
        worker.communicate.side_effect = [
            subprocess.TimeoutExpired("worker", 1),
            ("", ""),
        ]
        worker.poll.return_value = 0
        worker.returncode = -15

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(network_fetch.subprocess, "Popen", return_value=worker) as popen:
            with self.assertRaisesRegex(RuntimeError, "total time limit"):
                network_fetch.fetch_release_tag(
                    repo, "0.50.0", timeout=1, scratch_parent=temp
                )
            popen.assert_called_once()
            worker.terminate.assert_called_once()
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_fetch_timeout_preserves_scratch_if_kill_does_not_stop_worker(self):
        repo = MagicMock()
        worker = MagicMock()
        worker.pid = 12345
        worker.communicate.side_effect = [
            subprocess.TimeoutExpired("worker", 1),
            subprocess.TimeoutExpired("worker", 5),
            subprocess.TimeoutExpired("worker", 5),
        ]
        worker.poll.return_value = None

        with tempfile.TemporaryDirectory() as temp:
            with (
                patch.object(
                    network_fetch.subprocess, "Popen", return_value=worker
                ),
                patch.object(network_fetch, "print", create=True),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "exit could not be confirmed"
                ):
                    network_fetch.fetch_release_tag(
                        repo, "0.50.0", timeout=1, scratch_parent=temp
                    )

            worker.terminate.assert_called_once()
            worker.kill.assert_called_once()
            self.assertEqual(
                worker.communicate.call_args_list,
                [
                    unittest.mock.call(timeout=1),
                    unittest.mock.call(timeout=5),
                    unittest.mock.call(timeout=5),
                ],
            )

            scratch_dirs = list(
                Path(temp).glob(f"{network_fetch.SCRATCH_PREFIX}*")
            )
            self.assertEqual(len(scratch_dirs), 1)
            self.assertTrue(scratch_dirs[0].is_dir())


    def test_failed_worker_does_not_import_objects_into_target_repo(self):
        repo = MagicMock()
        worker = MagicMock()
        worker.pid = 12345
        worker.communicate.return_value = (
            json.dumps({"ok": False, "error": "remote unavailable"}),
            "",
        )
        worker.poll.return_value = 0
        worker.returncode = 1

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(network_fetch.subprocess, "Popen", return_value=worker):
            with self.assertRaisesRegex(RuntimeError, "remote unavailable"):
                network_fetch.fetch_release_tag(
                    repo, "0.50.0", timeout=5, scratch_parent=temp
                )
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

            worker = MagicMock()
            worker.pid = 12345
            worker.communicate.return_value = (
                json.dumps({"ok": True, "commit": "a" * 40}),
                "",
            )
            worker.poll.return_value = 0
            worker.returncode = 0

            with patch.object(network_fetch.subprocess, "Popen", return_value=worker), \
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

            worker = MagicMock()
            worker.pid = 12345
            worker.communicate.return_value = (
                json.dumps({"ok": True, "commit": "a" * 40}),
                "",
            )
            worker.poll.return_value = 0
            worker.returncode = 0

            real_rmtree = network_fetch.shutil.rmtree
            calls = {"count": 0}

            def flaky_rmtree(path, **kwargs):
                calls["count"] += 1
                if calls["count"] < 3:
                    raise PermissionError("sharing violation")
                return real_rmtree(path, **kwargs)

            with patch.object(network_fetch.subprocess, "Popen", return_value=worker), \
                 patch.object(network_fetch.shutil, "copytree"), \
                 patch.object(network_fetch.shutil, "rmtree", side_effect=flaky_rmtree), \
                 patch.object(network_fetch.pygit2, "Oid", return_value=MagicMock()):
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
                network_fetch._scratch_marker_content(
                    owner_pid=1234, worker_pid=5678
                ),
                encoding="utf-8",
            )
            (stale / "leftover.txt").write_text("leftover", encoding="utf-8")

            with patch.object(
                network_fetch, "_process_is_alive", side_effect=[False, False]
            ) as is_alive:
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (1, 0))
            self.assertFalse(stale.exists())
            self.assertEqual(is_alive.call_count, 2)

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
                network_fetch._scratch_marker_content(
                    owner_pid=1234, worker_pid=5678
                ),
                encoding="utf-8",
            )
            real_rmtree = network_fetch.shutil.rmtree
            calls = {"count": 0}

            def flaky_rmtree(path, **kwargs):
                calls["count"] += 1
                if calls["count"] < 2:
                    raise PermissionError("sharing violation")
                return real_rmtree(path, **kwargs)

            with (
                patch.object(
                    network_fetch, "_process_is_alive", side_effect=[False, False]
                ),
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
                network_fetch._scratch_marker_content(
                    owner_pid=1234, worker_pid=5678
                ),
                encoding="utf-8",
            )

            with patch.object(
                network_fetch, "_process_is_alive", side_effect=[None]
            ):
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (0, 0))
            self.assertTrue(uncertain.is_dir())

    def test_v2_stale_cleanup_requires_owner_and_worker_exit(self):
        cases = [
            ("owner_alive", True, False, False),
            ("worker_alive", False, True, False),
            ("both_exited", False, False, True),
        ]

        for name, owner_alive, worker_alive, should_clean in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                scratch = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}{name}"
                scratch.mkdir()
                (scratch / network_fetch.SCRATCH_MARKER).write_text(
                    json.dumps({
                        "version": 2,
                        "owner_pid": 1234,
                        "worker_pid": 5678,
                    }),
                    encoding="utf-8",
                )
                (scratch / "leftover.txt").write_text("test", encoding="utf-8")

                with patch.object(
                    network_fetch,
                    "_process_is_alive",
                    side_effect=[owner_alive, worker_alive],
                ) as is_alive:
                    cleaned, retained = (
                        network_fetch.cleanup_stale_scratch_directories(temp)
                    )

                self.assertEqual(
                    (cleaned, retained),
                    (1, 0) if should_clean else (0, 0),
                )
                self.assertEqual(scratch.exists(), not should_clean)

                if should_clean or not owner_alive:
                    is_alive.assert_any_call(1234)
                if not owner_alive:
                    is_alive.assert_any_call(5678)

    def test_v2_stale_cleanup_preserves_unknown_owner_or_worker(self):
        cases = [
            ("unknown_owner", None, False),
            ("unknown_worker", False, None),
        ]

        for name, owner_alive, worker_alive in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                scratch = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}{name}"
                scratch.mkdir()
                (scratch / network_fetch.SCRATCH_MARKER).write_text(
                    json.dumps({
                        "version": 2,
                        "owner_pid": 1234,
                        "worker_pid": 5678,
                    }),
                    encoding="utf-8",
                )

                with patch.object(
                    network_fetch,
                    "_process_is_alive",
                    side_effect=[owner_alive, worker_alive],
                ):
                    cleaned, retained = (
                        network_fetch.cleanup_stale_scratch_directories(temp)
                    )

                self.assertEqual((cleaned, retained), (0, 0))
                self.assertTrue(scratch.is_dir())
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


    def test_stale_cleanup_rejects_non_integer_marker_versions(self):
        with tempfile.TemporaryDirectory() as temp:
            for suffix, version in (("float", 2.0), ("boolean", True)):
                with self.subTest(version=version):
                    candidate = Path(temp) / f"{network_fetch.SCRATCH_PREFIX}{suffix}"
                    candidate.mkdir()
                    ownership = {
                        "version": version,
                        "owner_pid": 1234,
                        "worker_pid": 5678,
                    }
                    (candidate / network_fetch.SCRATCH_MARKER).write_text(
                        json.dumps(ownership), encoding="utf-8"
                    )

            with patch.object(network_fetch, "_process_is_alive") as is_alive:
                cleaned, retained = network_fetch.cleanup_stale_scratch_directories(temp)

            self.assertEqual((cleaned, retained), (0, 0))
            is_alive.assert_not_called()
            self.assertTrue(
                (Path(temp) / f"{network_fetch.SCRATCH_PREFIX}float").is_dir()
            )
            self.assertTrue(
                (Path(temp) / f"{network_fetch.SCRATCH_PREFIX}boolean").is_dir()
            )

    def test_initial_marker_failure_is_preserved_when_cleanup_raises(self):
        marker_error = OSError("original marker write failure")
        cleanup_error = RuntimeError("cleanup failure")
        real_mkdtemp = network_fetch.tempfile.mkdtemp

        with tempfile.TemporaryDirectory() as temp:
            with (
                patch.object(network_fetch, "cleanup_stale_scratch_directories"),
                patch.object(
                    network_fetch.tempfile,
                    "mkdtemp",
                    side_effect=lambda **kwargs: real_mkdtemp(**kwargs),
                ),
                patch.object(
                    network_fetch, "_write_scratch_marker", side_effect=marker_error
                ),
                patch.object(
                    network_fetch, "_remove_scratch_directory",
                    side_effect=cleanup_error,
                ),
                patch.object(network_fetch, "print", create=True),
            ):
                with self.assertRaises(OSError) as caught:
                    network_fetch.fetch_release_tag(
                        MagicMock(), "0.50.0", timeout=5, scratch_parent=temp
                    )

            self.assertIs(caught.exception, marker_error)
            scratch_dirs = list(Path(temp).glob(f"{network_fetch.SCRATCH_PREFIX}*"))
            self.assertEqual(len(scratch_dirs), 1)
            self.assertTrue(scratch_dirs[0].is_dir())

    def test_worker_marker_failure_preserves_original_error_and_scratch_if_state_unknown(self):
        marker_error = OSError("worker marker update failed")
        worker = MagicMock()
        worker.pid = 45678
        worker.kill.side_effect = RuntimeError("kill failed")
        worker.communicate.side_effect = RuntimeError("communicate failed")
        worker.poll.side_effect = RuntimeError("worker state unknown")
        real_mkdtemp = network_fetch.tempfile.mkdtemp

        with tempfile.TemporaryDirectory() as temp:
            with (
                patch.object(network_fetch, "cleanup_stale_scratch_directories"),
                patch.object(
                    network_fetch.tempfile,
                    "mkdtemp",
                    side_effect=lambda **kwargs: real_mkdtemp(**kwargs),
                ),
                patch.object(
                    network_fetch, "_write_scratch_marker",
                    side_effect=[None, marker_error],
                ),
                patch.object(
                    network_fetch.subprocess, "Popen", return_value=worker
                ),
                patch.object(network_fetch, "print", create=True),
            ):
                with self.assertRaises(OSError) as caught:
                    network_fetch.fetch_release_tag(
                        MagicMock(), "0.50.0", timeout=5, scratch_parent=temp
                    )

            self.assertIs(caught.exception, marker_error)
            worker.kill.assert_called_once()
            worker.communicate.assert_called_once_with(timeout=5)
            self.assertGreaterEqual(worker.poll.call_count, 1)

            scratch_dirs = list(Path(temp).glob(f"{network_fetch.SCRATCH_PREFIX}*"))
            self.assertEqual(len(scratch_dirs), 1)
            self.assertTrue(scratch_dirs[0].is_dir())


if __name__ == "__main__":
    unittest.main()

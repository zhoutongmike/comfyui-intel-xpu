from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import pygit2


def _index_snapshot(repo: pygit2.Repository) -> dict[str, object]:
    index = repo.index
    entries = [
        (entry.path, str(entry.id), entry.mode)
        for entry in index
    ]
    try:
        tree_id = str(index.write_tree())
    except Exception as exc:  # diagnostic: preserve the exact failure stage
        tree_id = f"<write_tree failed: {type(exc).__name__}: {exc}>"
    return {"tree": tree_id, "entries": entries}


class Pygit2IndexSyncDiagnosticTests(unittest.TestCase):
    """Report Index state at each boundary without changing production code."""

    def test_report_checkout_read_tree_write_and_reopen_states(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo_path = root / "ComfyUI"
            repo_path.mkdir()
            repo = pygit2.init_repository(str(repo_path), bare=False)
            signature = pygit2.Signature(
                "Index Diagnostic", "index-diagnostic@example.invalid"
            )

            (repo_path / ".gitignore").write_text(
                "/user_data/\n", encoding="utf-8"
            )
            (repo_path / "tracked.txt").write_text(
                "old source\n", encoding="utf-8"
            )
            user_data = repo_path / "user_data"
            user_data.mkdir()
            (user_data / "config.json").write_text(
                '{"source": "old"}\n', encoding="utf-8"
            )

            repo.index.add_all()
            repo.index.add("user_data/config.json")
            repo.index.write()
            old_tree = repo.index.write_tree()
            old_commit_id = repo.create_commit(
                "refs/heads/main",
                signature,
                signature,
                "old revision",
                old_tree,
                [],
            )

            (repo_path / "tracked.txt").write_text(
                "target source\n", encoding="utf-8"
            )
            (user_data / "config.json").unlink()
            repo.index.remove("user_data/config.json")
            repo.index.add("tracked.txt")
            repo.index.write()
            target_tree = repo.index.write_tree()
            target_commit_id = repo.create_commit(
                None,
                signature,
                signature,
                "target revision",
                target_tree,
                [old_commit_id],
            )

            old_commit = repo[old_commit_id]
            target_commit = repo[target_commit_id]
            repo.checkout_tree(old_commit, strategy=pygit2.GIT_CHECKOUT_FORCE)
            repo.index.read_tree(old_commit.tree)
            repo.index.write()
            repo.set_head(old_commit_id)

            def report(stage: str, active_repo: pygit2.Repository) -> None:
                print(
                    "PYGIT2_INDEX_DIAGNOSTIC "
                    f"version={pygit2.__version__} "
                    f"stage={stage} "
                    f"head={active_repo.head.target} "
                    f"expected_target={target_commit.id} "
                    f"expected_tree={target_commit.tree.id} "
                    f"snapshot={_index_snapshot(active_repo)!r}",
                    flush=True,
                )

            report("baseline_old", repo)

            repo.checkout_tree(
                target_commit, strategy=pygit2.GIT_CHECKOUT_SAFE
            )
            report("after_checkout_tree", repo)

            index = repo.index
            index.read_tree(target_commit.tree)
            report("after_read_tree_in_memory", repo)

            index.write()
            report("after_write_same_repository", repo)

            # A newly opened Repository forces observation through a fresh
            # repository/index handle instead of reusing the prior Index.
            reopened_repo = pygit2.Repository(str(repo_path))
            report("after_reopen_repository", reopened_repo)

            reopened_index = reopened_repo.index
            reopened_index.read(force=True)
            report("after_force_read_reopened_index", reopened_repo)


    def test_report_index_state_across_multiple_repository_handles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo_path = root / "ComfyUI"
            repo_path.mkdir()
            repo_a = pygit2.init_repository(str(repo_path), bare=False)
            signature = pygit2.Signature(
                "Multi Handle Diagnostic", "multi-handle@example.invalid"
            )

            (repo_path / ".gitignore").write_text(
                "/user_data/\n", encoding="utf-8"
            )
            (repo_path / "tracked.txt").write_text(
                "old source\n", encoding="utf-8"
            )
            user_data = repo_path / "user_data"
            user_data.mkdir()
            (user_data / "config.json").write_text(
                '{"source": "old"}\n', encoding="utf-8"
            )

            index_a = repo_a.index
            index_a.add_all()
            index_a.add("user_data/config.json")
            index_a.write()
            old_tree = index_a.write_tree()
            old_commit_id = repo_a.create_commit(
                "refs/heads/main",
                signature,
                signature,
                "old revision",
                old_tree,
                [],
            )

            (repo_path / "tracked.txt").write_text(
                "target source\n", encoding="utf-8"
            )
            (user_data / "config.json").unlink()
            index_a.remove("user_data/config.json")
            index_a.add("tracked.txt")
            index_a.write()
            target_tree = index_a.write_tree()
            target_commit_id = repo_a.create_commit(
                None,
                signature,
                signature,
                "target revision",
                target_tree,
                [old_commit_id],
            )

            old_commit = repo_a[old_commit_id]
            target_commit = repo_a[target_commit_id]
            repo_a.checkout_tree(
                old_commit, strategy=pygit2.GIT_CHECKOUT_FORCE
            )
            index_a.read_tree(old_commit.tree)
            index_a.write()
            repo_a.set_head(old_commit_id)

            # Prime and retain Repository A's Index before opening B. This
            # makes any per-handle cache behavior observable after B updates.
            index_a = repo_a.index
            before_a = _index_snapshot(repo_a)
            print(
                "PYGIT2_MULTI_HANDLE_DIAGNOSTIC "
                f"version={pygit2.__version__} stage=baseline "
                f"head={repo_a.head.target} snapshot={before_a!r}",
                flush=True,
            )

            repo_b = pygit2.Repository(str(repo_path))
            repo_b.checkout_tree(
                repo_b[target_commit_id],
                strategy=pygit2.GIT_CHECKOUT_SAFE,
            )

            def report(stage: str, active_repo: pygit2.Repository,
                       active_index=None) -> None:
                index = active_repo.index if active_index is None else active_index
                entries = [
                    (entry.path, str(entry.id), entry.mode)
                    for entry in index
                ]
                try:
                    tree_id = str(index.write_tree())
                except Exception as exc:
                    tree_id = (
                        f"<write_tree failed: {type(exc).__name__}: {exc}>"
                    )
                snapshot = {"tree": tree_id, "entries": entries}
                print(
                    "PYGIT2_MULTI_HANDLE_DIAGNOSTIC "
                    f"version={pygit2.__version__} stage={stage} "
                    f"head={active_repo.head.target} "
                    f"expected_tree={target_commit.tree.id} "
                    f"snapshot={snapshot!r}",
                    flush=True,
                )
                return snapshot

            held_a = report("repository_a_held_index", repo_a, index_a)
            current_a = report("repository_a_current_index", repo_a)
            current_b = report("repository_b_index", repo_b)

            repo_c = pygit2.Repository(str(repo_path))
            reopened_c = report("repository_c_reopened_index", repo_c)

            # B performed the checkout; B and a newly opened C must both
            # observe the target tree. A's held/current views are diagnostic
            # observations and are intentionally not assumed to be fresh.
            self.assertEqual(current_b["tree"], str(target_commit.tree.id))
            self.assertEqual(reopened_c["tree"], str(target_commit.tree.id))


if __name__ == "__main__":
    unittest.main()

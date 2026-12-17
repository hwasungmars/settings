"""Tests for git-pr's detached-worktree step. Run: python3 test_git_pr.py

Each test builds a throwaway repo with a bare `origin`, so git runs for real; the two GitHub lookups
(`prs_with_commit`, `pr_head_contains`) are stubbed.
"""

import importlib.machinery
import importlib.util
import logging
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_loader = importlib.machinery.SourceFileLoader("git_pr", str(HERE / "git-pr"))
_spec = importlib.util.spec_from_loader("git_pr", _loader)
assert _spec is not None
git_pr = importlib.util.module_from_spec(_spec)
_loader.exec_module(git_pr)
logging.disable(logging.CRITICAL)


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class DetachedWorktreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-git-pr-"))
        self.origin, self.main = self.tmp / "origin.git", self.tmp / "repo"
        git("init", "-q", "--bare", "-b", "master", str(self.origin), cwd=self.tmp)
        git("init", "-q", "-b", "master", str(self.main), cwd=self.tmp)
        for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
            git("config", k, v, cwd=self.main)
        self.commit("one")
        git("remote", "add", "origin", str(self.origin), cwd=self.main)
        git("push", "-q", "origin", "master", cwd=self.main)
        git("fetch", "-q", "origin", cwd=self.main)
        self.no_prs = mock.patch.object(git_pr, "prs_with_commit", return_value=[])
        self.no_prs.start()
        self.addCleanup(self.no_prs.stop)

    def commit(self, text: str) -> str:
        (self.main / "f.txt").write_text(text)
        git("add", "-A", cwd=self.main)
        git("commit", "-q", "-m", text, cwd=self.main)
        return git("rev-parse", "HEAD", cwd=self.main)

    def detached(self, name: str, ref: str) -> Path:
        path = self.tmp / name
        git("worktree", "add", "-q", "--detach", str(path), ref, cwd=self.main)
        return path

    def prune(self) -> int:
        return git_pr.prune_detached_worktrees(str(self.main), "o/r", "origin")

    def test_a_commit_on_a_remote_ref_is_removed(self) -> None:
        path = self.detached("repo-review", "origin/master")
        assert self.prune() == 1
        assert not path.exists()

    def test_a_unique_commit_is_kept(self) -> None:
        unique = self.commit("two")  # local only: on no remote ref
        git("checkout", "-q", "--detach", "HEAD", cwd=self.main)
        git("branch", "-q", "-f", "master", "origin/master", cwd=self.main)
        git("checkout", "-q", "master", cwd=self.main)
        path = self.detached("repo-scratch", unique)
        assert self.prune() == 0
        assert path.exists()

    def test_a_commit_inside_a_closed_prs_head_is_removed(self) -> None:
        unique = self.commit("two")
        git("reset", "-q", "--hard", "origin/master", cwd=self.main)
        path = self.detached("repo-pr123", unique)
        with mock.patch.object(
            git_pr, "pr_head_contains", return_value=("MERGED", True, None)
        ) as look:
            assert self.prune() == 1
        look.assert_called_once()
        assert look.call_args.args[1] == 123  # the PR named by the worktree
        assert not path.exists()

    def test_an_open_pr_keeps_it(self) -> None:
        unique = self.commit("two")
        git("reset", "-q", "--hard", "origin/master", cwd=self.main)
        path = self.detached("repo-pr7", unique)
        with mock.patch.object(git_pr, "pr_head_contains", return_value=("OPEN", True, None)):
            assert self.prune() == 0
        assert path.exists()

    def test_a_closed_pr_that_does_not_contain_it_keeps_it(self) -> None:
        unique = self.commit("two")
        git("reset", "-q", "--hard", "origin/master", cwd=self.main)
        path = self.detached("repo-pr8", unique)
        with mock.patch.object(git_pr, "pr_head_contains", return_value=("CLOSED", False, None)):
            assert self.prune() == 0
        assert path.exists()

    def test_the_pr_is_also_found_by_commit(self) -> None:
        unique = self.commit("two")
        git("reset", "-q", "--hard", "origin/master", cwd=self.main)
        path = self.detached("repo-scratch", unique)
        with (
            mock.patch.object(
                git_pr, "prs_with_commit", return_value=[{"number": 42, "state": "closed"}]
            ),
            mock.patch.object(
                git_pr, "pr_head_contains", return_value=("MERGED", True, None)
            ) as look,
        ):
            assert self.prune() == 1
        assert look.call_args.args[1] == 42
        assert not path.exists()

    def test_locked_dirty_and_keep_listed_are_kept(self) -> None:
        locked = self.detached("repo-locked", "origin/master")
        git("worktree", "lock", "--reason", "pinned", str(locked), cwd=self.main)
        dirty = self.detached("repo-dirty", "origin/master")
        (dirty / "f.txt").write_text("edited")
        keep = self.detached("repo-keep", "origin/master")
        git("config", "--add", git_pr.KEEP_WORKTREE_KEY, str(keep), cwd=self.main)
        assert self.prune() == 0
        assert locked.exists() and dirty.exists() and keep.exists()

    def test_a_worktree_on_a_branch_is_not_this_steps_business(self) -> None:
        path = self.tmp / "repo-branch"
        git("worktree", "add", "-q", "-b", "feature", str(path), "origin/master", cwd=self.main)
        assert self.prune() == 0
        assert path.exists()


class BranchVerdictTest(unittest.TestCase):
    """The rules `git pr` and tidy-repos share, on a throwaway repo; GitHub stubbed."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-git-pr-v-"))
        self.repo = self.tmp / "repo"
        git("init", "-q", "-b", "master", str(self.repo), cwd=self.tmp)
        for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
            git("config", k, v, cwd=self.repo)
        self.commit("base.txt", "base")

    def commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text)
        git("add", "-A", cwd=self.repo)
        git("commit", "-q", "-m", name, cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def verdict(
        self, tip: str, prs: list | None, by_commit: list | None = None, base: str | None = None
    ) -> tuple[bool | None, str]:
        with (
            mock.patch.object(git_pr, "_prs_for_branch", return_value=prs),
            mock.patch.object(git_pr, "prs_with_commit", return_value=by_commit or []),
        ):
            return git_pr.branch_verdict(
                "feature", tip, cwd=str(self.repo), repo="o/r", base_ref=base
            )

    def pr(self, head: str, state: str = "MERGED", number: int = 5) -> dict:
        return {
            "number": number,
            "state": state,
            "head": head,
            "base": "master",
            "closed_at": "2026-12-16",
            "merged": state == "MERGED",
        }

    def test_an_open_pr_keeps_it(self) -> None:
        tip = self.commit("a.txt", "a")
        assert self.verdict(tip, [self.pr(tip, "OPEN")]) == (None, "pull request still open")

    def test_unreachable_github_keeps_it(self) -> None:
        tip = self.commit("a.txt", "a")
        assert self.verdict(tip, None)[0] is None

    def test_a_tip_in_the_default_branch_is_done(self) -> None:
        tip = self.commit("a.txt", "a")
        assert self.verdict(tip, [], base="master") == (True, "already in master")

    def test_no_pr_but_a_closed_pr_has_the_commit(self) -> None:
        tip = self.commit("a.txt", "a")
        done, how = self.verdict(
            tip, [], by_commit=[{"number": 9, "state": "closed", "merged_at": "x"}]
        )
        assert (done, how) == (True, "#9 merged, same commit")

    def test_no_pr_at_all_keeps_it(self) -> None:
        tip = self.commit("a.txt", "a")
        assert self.verdict(tip, []) == (False, "no PR was ever opened from it")

    def test_a_tip_inside_a_closed_prs_head_is_done(self) -> None:
        tip = self.commit("a.txt", "a")
        head = self.commit("b.txt", "b")  # someone pushed after us
        assert self.verdict(tip, [self.pr(head)]) == (True, "#5 merged")

    def test_commits_the_pr_lacks_already_in_the_base_by_patch(self) -> None:
        git("checkout", "-q", "-b", "feature", cwd=self.repo)
        head = self.commit("a.txt", "a")  # the PR, squash-merged
        tip = self.commit("b.txt", "b")  # pushed after; the same patch reached master another way
        git("checkout", "-q", "master", cwd=self.repo)
        self.commit("other.txt", "o")  # master moved on, so its copies get other SHAs
        self.commit("a.txt", "a")
        self.commit("b.txt", "b")
        assert not git_pr.is_contained_in(tip, "master", str(self.repo))
        done, how = self.verdict(tip, [self.pr(head)], base="master")
        assert done
        assert "already in the base by patch" in how

    def test_unmerged_work_keeps_it(self) -> None:
        git("checkout", "-q", "-b", "feature", cwd=self.repo)
        head = self.commit("a.txt", "a")
        tip = self.commit("b.txt", "b")  # never landed anywhere
        git("checkout", "-q", "master", cwd=self.repo)
        assert self.verdict(tip, [self.pr(head)], base="master") == (
            False,
            "has commits #5 does not",
        )


class RemoteSlugTest(unittest.TestCase):
    def test_ssh_and_https_urls(self) -> None:
        for url in (
            "git@github.pie.apple.com:foundation-models/ajax.git",
            "https://github.pie.apple.com/foundation-models/ajax",
        ):
            with mock.patch.object(git_pr, "run_cmd", return_value=url):
                assert git_pr.remote_slug("upstream") == "foundation-models/ajax"


if __name__ == "__main__":
    unittest.main()

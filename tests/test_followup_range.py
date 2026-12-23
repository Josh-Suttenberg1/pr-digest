from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from watcher import followup


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"edit {name}")
    return git(repo, "rev-parse", "HEAD")


class CollectRangeTests(unittest.TestCase):
    """An origin with refs/pull/1/head, and a clone made before the head commit existed,
    so collect_range has to fetch it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        self.arm = commit(self.origin, "a.txt", "one\n")
        git(self.origin, "update-ref", "refs/pull/1/head", self.arm)
        self.clone = root / "clone"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def push_head(self) -> str:
        head = commit(self.origin, "a.txt", "two\n")
        git(self.origin, "update-ref", "refs/pull/1/head", head)
        return head

    def test_a_head_pushed_after_the_comment_is_fetched_and_diffed(self):
        head = self.push_head()
        rng = followup.collect_range(self.clone, 1, self.arm, head, "a.txt")
        self.assertFalse(rng["rebased"])
        self.assertIn("edit a.txt", rng["commits"])
        self.assertIn("+two", rng["file_diff"])
        self.assertIn("a.txt", rng["stat"])

    def test_a_head_that_cant_be_fetched_raises_instead_of_reading_as_rebased(self):
        missing = "0123456789abcdef0123456789abcdef01234567"
        with self.assertRaises(RuntimeError) as caught:
            followup.collect_range(self.clone, 1, self.arm, missing, None)
        self.assertIn("01234567", str(caught.exception))

    def test_a_force_push_reads_as_rebased(self):
        git(self.origin, "checkout", "-q", "--orphan", "other")
        head = commit(self.origin, "b.txt", "x\n")
        git(self.origin, "update-ref", "refs/pull/1/head", head)
        rng = followup.collect_range(self.clone, 1, self.arm, head, None)
        self.assertTrue(rng["rebased"])
        self.assertIn("b.txt", rng["stat"])


class FetchLockTest(unittest.TestCase):
    def test_a_fetch_holds_the_clones_lock(self):
        import fcntl
        import tempfile
        import gitfetch
        from pathlib import Path
        from unittest import mock
        from watcher import followup
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp)
            (clone / ".git").mkdir()
            seen = []

            def fake_run(*args, **kw):
                with open(clone / ".git" / "pr-digest-fetch.lock", "a") as other:
                    try:
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        seen.append("free")
                    except BlockingIOError:
                        seen.append("held")
                return mock.Mock(returncode=0)
            with mock.patch("gitfetch.subprocess.run", fake_run):
                followup._fetch(clone, "pull/1/head")
                gitfetch.fetch_branch(clone, "main")
            self.assertEqual(seen, ["held", "held"])

    def test_a_settle_check_refuses_to_compare_against_an_old_base(self):
        from pathlib import Path
        from unittest import mock
        from watcher import settle
        ok, bad = mock.Mock(returncode=0), mock.Mock(returncode=1, stderr="no such ref")
        with mock.patch("gitfetch.subprocess.run", side_effect=[ok, bad]):
            with self.assertRaisesRegex(RuntimeError, "couldn't fetch main"):
                settle.author_commits(Path("/no/clone"), 1, "main", "a", "b")


if __name__ == "__main__":
    unittest.main()

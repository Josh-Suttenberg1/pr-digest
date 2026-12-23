"""`git fetch` into a local clone that several jobs share, one at a time.

Follow-ups, settle checks, update reviews and the menu's own scan often fetch the same
clone in the same second. Two fetches at once can leave one without the commit it
needed, so each holds the clone's lock file (across processes and threads).
"""

from __future__ import annotations

import contextlib
import fcntl
import subprocess
from pathlib import Path

TIMEOUT = 300


@contextlib.contextmanager
def locked(clone: Path):
    """Hold the clone's fetch lock. With no .git folder (no clone) it holds nothing and
    lets git report the problem."""
    try:
        f = open(Path(clone) / ".git" / "pr-digest-fetch.lock", "a")
    except OSError:
        yield
        return
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def fetch(clone: Path, ref: str, timeout: int = TIMEOUT) -> subprocess.CompletedProcess:
    """Fetch one ref or commit from origin, leaving FETCH_HEAD alone. The caller checks
    the return code, or that the commit it wanted arrived."""
    with locked(clone):
        return subprocess.run(
            ["git", "-C", str(clone), "fetch", "-q", "--no-write-fetch-head", "origin", ref],
            capture_output=True, text=True, timeout=timeout)


def fetch_branch(clone: Path, branch: str, timeout: int = TIMEOUT) -> None:
    """Bring origin/<branch> up to date. Raises RuntimeError when it can't: comparing
    against an old one would count the branch's own commits as the PR author's."""
    got = fetch(clone, f"+refs/heads/{branch}:refs/remotes/origin/{branch}", timeout)
    if got.returncode != 0:
        raise RuntimeError(f"couldn't fetch {branch} into {clone}: {(got.stderr or '').strip()[:200]}")

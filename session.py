"""Open an interactive Claude session in a new iTerm tab.

Used by the menu bar's "Open in Claude" items and by notification clicks (through
the prdigest://respond link, see respond_url):

    .venv/bin/python session.py --prompt "Let's go over the draft review for ..."

The tab starts in the configured workspace, so the session loads the same
CLAUDE.md files and agents as one you start there by hand.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from urllib.parse import quote

import settings


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def iterm_script(command: str) -> str:
    return "\n".join(
        [
            'tell application "iTerm"',
            "  activate",
            "  if (count of windows) = 0 then",
            "    create window with default profile",
            "  else",
            "    tell current window to create tab with default profile",
            "  end if",
            f"  tell current session of current window to write text {_applescript_string(command)}",
            "end tell",
        ]
    )


def claude_command(prompt: str, cwd: str) -> str:
    return f"cd {shlex.quote(cwd)} && claude {shlex.quote(prompt)}"


def respond_prompt(pr_url: str) -> str:
    """The opening prompt for working through the review comments on one of your PRs.
    The status file holds each comment's full text, so the session starts from it, and
    Claude's take on each comment (watcher/followup.py answer jobs) when one is ready."""
    import status_report
    takes = answer_reports(pr_url)
    seen = (f" Claude has already read each comment and written its take and a suggested "
            f"reply in: {', '.join(takes)}." if takes else "")
    return (f"Let's go through the review comments waiting on me on my PR {pr_url}. "
            f"Every comment's full text, and who approved or requested changes, is in "
            f"{status_report.path_for(pr_url)}; if its 'Status as of' time predates the "
            f"newest comment, read the PR's comments from GitHub instead.{seen} Walk me "
            f"through each comment with your take on it. Don't change code or post anything "
            f"until I say; a reply goes out only together with the change it describes.")


def answer_reports(pr_url: str) -> list[str]:
    """Report paths of the ready answer jobs on the PR at `pr_url`; [] when the watcher
    can't be read."""
    try:
        from watcher import followup
        jobs = followup.all_jobs()
    except Exception:  # noqa: BLE001 — the session must open without the watcher
        return []
    return [j["report"] for j in jobs
            if j.get("trigger") == "answer" and j.get("status") == "ready" and j.get("report")
            and (j.get("pr") or {}).get("url") == pr_url]


def respond_url(pr_url: str) -> str:
    """A prdigest:// link that opens a respond_prompt session; notifications use it as
    their click target. review/view_draft.py --handle-url validates and launches it."""
    return f"prdigest://respond?pr={quote(pr_url, safe='')}"


def launch(prompt: str, cfg: dict | None = None, run=subprocess.run) -> int:
    cfg = cfg or settings.load()
    cwd = str(settings.workspace(cfg))
    script = iterm_script(claude_command(prompt, cwd))
    return run(["osascript", "-e", script], capture_output=True).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prompt", required=True)
    args = parser.parse_args(argv)
    return launch(args.prompt)


if __name__ == "__main__":
    sys.exit(main())

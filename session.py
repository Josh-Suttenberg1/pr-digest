"""Open an interactive Claude session in a new terminal tab.

Used by the menu bar's "Open in Claude" items and by notification clicks (through
the prdigest://respond link, see respond_url):

    .venv/bin/python session.py --prompt "Let's go over the draft review for ..." \\
        [--mine] [--tab "<ticket> (<repo>)"]

The tab starts in the configured workspace, so the session loads the same
CLAUDE.md files and agents as one you start there by hand. `[session] terminal`
picks where: "iterm" opens a new iTerm tab; "herdr" opens a tab in a Herdr space,
`mine_space` for a session about your own PR (`--mine`) and `review_space` for
anyone else's, making that space when no space has its name. When Herdr can't be
reached or refuses, the session opens in iTerm instead, so the click never does
nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import settings

HERDR_BUNDLE = "dev.herdr.app"
_PR_URL = re.compile(r"https://github\.com/[\w.-]+/([\w.-]+)/pull/(\d+)")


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


def tab_for(pr_url: str, title: str = "") -> str:
    """A tab name for a session about the PR at `pr_url`: "<ticket> (<repo>)" when its
    ticket key is known, from `title` or else from the PR's review record, otherwise
    "<repo>#<number>". "" when `pr_url` isn't a PR link."""
    m = _PR_URL.search(pr_url or "")
    if not m:
        return ""
    repo, number = m.group(1), m.group(2)
    from triage import priority
    key = priority.ticket(title, m.group(0)) if title else ""
    if not key or "#" in key:
        try:
            from review import record
            key = (record.load(repo, int(number)) or {}).get("key") or ""
        except Exception:  # noqa: BLE001 — a name is a nicety; the session opens without it
            key = ""
    return f"{key} ({repo})" if key and "#" not in key else f"{repo}#{number}"


def tab_in(prompt: str) -> str:
    """tab_for the first PR link in `prompt`; "" when it has none."""
    m = _PR_URL.search(prompt)
    return tab_for(m.group(0)) if m else ""


def _herdr(app: str, args: list[str], run, timeout: int = 20) -> dict | None:
    """`herdr-app <args>` parsed as JSON; None when it fails or reports an error."""
    try:
        proc = run([app, *args], capture_output=True, text=True, timeout=timeout)
        out = json.loads(proc.stdout or "null")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not isinstance(out, dict) or "error" in out:
        return None
    return out


def _herdr_spaces(app: str, run, sleep, wait: float = 15.0) -> list[dict] | None:
    """Herdr's spaces (`herdr-app ls`). When the window isn't up, start it and wait up
    to `wait` seconds for it to answer; None if it never does."""
    listing = _herdr(app, ["ls"], run)
    if listing is None:
        run(["/usr/bin/open", "-b", HERDR_BUNDLE], capture_output=True)
        deadline = time.monotonic() + wait
        while listing is None and time.monotonic() < deadline:
            sleep(1)
            listing = _herdr(app, ["ls"], run)
    return None if listing is None else listing.get("spaces") or []


def herdr_launch(prompt: str, cwd: str, space: str, tab: str, cfg: dict, run=subprocess.run,
                 sleep=time.sleep) -> bool:
    """Start Claude on `prompt` in a new tab of the Herdr space named `space` (case
    ignored, this computer's spaces only), or in a new space by that name when there is
    none, and bring Herdr to the front. False when Herdr can't be reached or refuses."""
    app = str(Path(cfg["session"]["herdr_app"]).expanduser())
    spaces = _herdr_spaces(app, run, sleep)
    if spaces is None:
        return False
    found = next((s for s in spaces if s.get("machine") is None
                  and (s.get("name") or "").casefold() == space.casefold()), None)
    args = {"folder": cwd, "argv": ["claude"], "task": prompt}
    if found:
        command = "tab.new"
        args["space"] = found["id"]
        if tab:
            args["name"] = tab
    else:
        command = "space.new"
        args["name"] = space
        if tab:
            args["tab"] = tab
    if _herdr(app, ["do", command, json.dumps(args)], run) is None:
        return False
    run(["/usr/bin/open", "-b", HERDR_BUNDLE], capture_output=True)
    return True


def launch(prompt: str, cfg: dict | None = None, run=subprocess.run, *, mine: bool = False,
           tab: str | None = None) -> int:
    """Open a Claude session on `prompt`: in Herdr's `mine_space` (`mine`: a session
    about your own PR) or `review_space`, or in iTerm (see the module docstring). `tab`
    names the Herdr tab; by default it's named for the first PR link in `prompt`."""
    cfg = cfg or settings.load()
    cwd = str(settings.workspace(cfg))
    sess = cfg["session"]
    if sess.get("terminal") == "herdr":
        space = sess["mine_space"] if mine else sess["review_space"]
        if herdr_launch(prompt, cwd, space, tab_in(prompt) if tab is None else tab, cfg, run):
            return 0
    script = iterm_script(claude_command(prompt, cwd))
    return run(["osascript", "-e", script], capture_output=True).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--mine", action="store_true",
                        help="the session is about your own PR (Herdr's mine_space)")
    parser.add_argument("--tab", help="the Herdr tab's name (default: from the prompt's PR)")
    args = parser.parse_args(argv)
    return launch(args.prompt, mine=args.mine, tab=args.tab)


if __name__ == "__main__":
    sys.exit(main())

"""Open an interactive Claude session in a new terminal tab.

Used by the menu bar's "Open in Claude" items and by notification clicks (through
the prdigest://respond link, see respond_url):

    .venv/bin/python session.py --prompt "Let's go over the draft review for ..." \\
        [--mine] [--tab "<ticket> (<repo>)"] [--view <draft.md>]
    .venv/bin/python session.py --show-beside <draft.md>     (bin/show-draft)

The tab starts in the configured workspace, so the session loads the same
CLAUDE.md files and agents as one you start there by hand. `[session] terminal`
picks where: "iterm" opens a new iTerm tab; "herdr" opens a tab in a Herdr space,
`mine_space` for a session about your own PR (`--mine`) and `review_space` for
anyone else's, making that space when no space has its name. When Herdr can't be
reached or refuses, the session opens in iTerm instead, so the click never does
nothing.

A review session reads its draft in Herdr, not in a browser: `--view` opens the draft in
a file-viewer pane to the right of the new session, and `--show-beside` (bin/show-draft)
opens one beside a session already running, found by its $HC_TERMINAL_ID.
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
                 sleep=time.sleep, view: str | None = None) -> bool:
    """Start Claude on `prompt` in a new tab of the Herdr space named `space` (case
    ignored, this computer's spaces only), or in a new space by that name when there is
    none, and bring Herdr to the front. With `view`, that file opens in a viewer pane to
    the right of Claude (`split_viewer`); a failed split leaves the session open without
    it. False when Herdr can't be reached or refuses."""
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
    made = _herdr(app, ["do", command, json.dumps(args)], run)
    if made is None:
        return False
    if view:
        try:
            show_beside(view, made.get("terminal"), cfg, run, sleep, tries=40)
        except RuntimeError as e:
            print(f"session: no viewer pane for {view}: {e}", file=sys.stderr)
    run(["/usr/bin/open", "-b", HERDR_BUNDLE], capture_output=True)
    return True


VIEWER_MOD = "file-viewer"
VIEWER_NOTE = " The draft is open in the viewer to the right of this pane."
VIEWERS_DIR = Path("~/.cache/pr-digest/viewers").expanduser()


def pane_of(app: str, terminal: str, run, sleep, tries: int = 40) -> tuple[str, str] | None:
    """(pane id, tab id) showing `terminal` in this computer's spaces, waiting up to
    `tries` × 0.1 s for a new tab's pane to appear; None when it never does."""
    for i in range(tries):
        for space in (_herdr(app, ["ls"], run) or {}).get("spaces") or []:
            if space.get("machine") is not None:
                continue
            for tab in space.get("tabs") or []:
                for term in tab.get("terminals") or []:
                    if term.get("terminal") == terminal and term.get("pane"):
                        return term["pane"], tab["id"]
        if i + 1 < tries:
            sleep(0.1)
    return None


def split_viewer(app: str, pane: str, tab: str, path: str, run) -> str | None:
    """Open `path` in a file-viewer pane to the right of `pane` (in tab `tab`); the new
    pane's id, or None when Herdr refuses. The viewer renders Markdown and reloads the
    file when it changes."""
    args = {"pane": pane, "direction": "right", "mod": VIEWER_MOD,
            "props": {"file": path, "line": None, "tab": tab}}
    out = _herdr(app, ["do", "pane.split", json.dumps(args)], run)
    return (out or {}).get("pane") or None


def show_beside(path: str, terminal: str | None, cfg: dict | None = None, run=subprocess.run,
                sleep=time.sleep, state_dir: Path | None = None, tries: int = 1) -> str:
    """Show `path` in a viewer pane beside the Herdr terminal `terminal` (a session's
    $HC_TERMINAL_ID, or the terminal of a tab just made). The viewer's pane id is kept in
    VIEWERS_DIR/<terminal>.json, and a viewer opened for the same terminal before is
    closed first, so a session has one viewer at most. Returns what happened, as one line
    for the session to relay; raises RuntimeError when it can't be done."""
    cfg = cfg or settings.load()
    if not terminal:
        raise RuntimeError("not running in Herdr ($HC_TERMINAL_ID is unset)")
    if not Path(path).is_file():
        raise RuntimeError(f"no such file: {path}")
    # A person reads a review draft's brief (review/brief.py), not the full draft.
    from review import brief
    path = str(brief.for_viewing(Path(path), cfg))
    app = str(Path(cfg["session"]["herdr_app"]).expanduser())
    found = pane_of(app, terminal, run, sleep, tries=tries)
    if found is None:
        raise RuntimeError(f"Herdr shows no pane for terminal {terminal}")
    state = (state_dir or VIEWERS_DIR) / f"{terminal}.json"
    try:
        old = json.loads(state.read_text()).get("pane")
    except (OSError, ValueError):
        old = None
    if old:
        _herdr(app, ["do", "pane.close", json.dumps({"pane": old})], run)
    new = split_viewer(app, found[0], found[1], str(Path(path).resolve()), run)
    if not new:
        raise RuntimeError("Herdr refused to open the viewer pane")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"pane": new, "file": str(path)}) + "\n")
    return f"{'Replaced the viewer' if old else 'Opened a viewer'} beside this session: {path}"


def launch(prompt: str, cfg: dict | None = None, run=subprocess.run, *, mine: bool = False,
           tab: str | None = None, view: str | None = None) -> int:
    """Open a Claude session on `prompt`: in Herdr's `mine_space` (`mine`: a session
    about your own PR) or `review_space`, or in iTerm (see the module docstring). `tab`
    names the Herdr tab; by default it's named for the first PR link in `prompt`. `view`
    (a review draft) opens in a viewer pane beside Claude in Herdr, and the prompt then
    says so (VIEWER_NOTE); iTerm has no viewer."""
    cfg = cfg or settings.load()
    cwd = str(settings.workspace(cfg))
    sess = cfg["session"]
    if sess.get("terminal") == "herdr":
        space = sess["mine_space"] if mine else sess["review_space"]
        if herdr_launch(prompt + (VIEWER_NOTE if view else ""), cwd, space,
                        tab_in(prompt) if tab is None else tab, cfg, run, view=view):
            return 0
    script = iterm_script(claude_command(prompt, cwd))
    return run(["osascript", "-e", script], capture_output=True).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prompt")
    parser.add_argument("--mine", action="store_true",
                        help="the session is about your own PR (Herdr's mine_space)")
    parser.add_argument("--tab", help="the Herdr tab's name (default: from the prompt's PR)")
    parser.add_argument("--view", help="a file to open in a viewer pane beside the session")
    parser.add_argument("--show-beside", metavar="FILE",
                        help="show FILE in a viewer pane beside a Herdr terminal instead of "
                             "starting a session")
    parser.add_argument("--terminal", help="with --show-beside: the Herdr terminal id "
                                           "(default: $HC_TERMINAL_ID, the caller's own)")
    parser.add_argument("--wait", action="store_true",
                        help="with --show-beside: wait up to 4 s for a new tab's pane")
    args = parser.parse_args(argv)
    if args.show_beside:
        import os
        try:
            print(show_beside(args.show_beside, args.terminal or os.environ.get("HC_TERMINAL_ID"),
                              tries=40 if args.wait else 1))
            return 0
        except RuntimeError as e:
            print(f"show-draft: {e}", file=sys.stderr)
            return 1
    if not args.prompt:
        parser.error("--prompt is required")
    return launch(args.prompt, mine=args.mine, tab=args.tab, view=args.view)


if __name__ == "__main__":
    sys.exit(main())

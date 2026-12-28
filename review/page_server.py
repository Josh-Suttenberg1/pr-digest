"""What a draft page's Approve and Ask buttons call, so a click works without opening an app.

    .venv/bin/python review/page_server.py install     register it with launchd
    .venv/bin/python review/page_server.py uninstall   remove it

A page opened from a file can't run a command, and a prdigest:// link makes the browser
ask before it opens the handler app. So the button sends its signed link here instead:
`POST http://127.0.0.1:<PORT>/` with the link as the body, answered with
{"ok", "url", "error"}. The page's questions for Claude (review/ask.py) come the same way,
as a JSON body. launchd owns the port and starts this script once per connection
(inetd style), so nothing runs between clicks and each click runs the current code.

Any web page can send a request to a local port. As with prdigest:// links, what makes a
request count is the link's signature (view_draft.sign), which only a page rendered on
this machine carries; everything else is refused before anything runs.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PORT = 47615
URL = f"http://127.0.0.1:{PORT}/"
LABEL = "com.josh.pr-digest-pages"
PLIST = Path("~/Library/LaunchAgents").expanduser() / f"{LABEL}.plist"
LOG = Path("~/.cache/pr-digest/pages.log").expanduser()
REPO_DIR = Path(__file__).resolve().parent.parent
ACTIONS = ("approve-draft", "post-review")
MAX_BODY = 65536


def act(link: str) -> dict:
    """Run one signed link, or send the page's signed questions, and say how it went."""
    from review import ask, post_review, story_approve, view_draft
    if link.startswith("{"):
        try:
            return ask.act(link)
        except ValueError as exc:
            return {"ok": False, "url": "", "error": str(exc)}
    try:
        action, _, _ = view_draft.validated_review_link(link)
        if action not in ACTIONS:
            raise ValueError(f"{action} isn't posted from here")
    except ValueError as exc:
        return {"ok": False, "url": "", "error": str(exc)}
    post_review.last_error = ""
    rc, path = view_draft.run_review_link(link)
    if rc != 0:
        return {"ok": False, "url": "", "error": post_review.last_error or "it didn't post"}
    try:
        view_draft.render(path)      # so a refresh of the page shows it's done
        story_approve.refresh(path)
    except Exception as exc:  # noqa: BLE001 — the review is out either way
        print(f"page not re-rendered: {exc}", file=sys.stderr)
    data = post_review.load_comments(path) or {}
    return {"ok": True, "url": data.get("posted_url") or "", "error": ""}


def answer(rfile, act_=act) -> bytes:
    """The HTTP response to the one request on `rfile`."""
    def reply(status: str, body: dict) -> bytes:
        text = json.dumps(body).encode()
        # A page opened from a file has the origin "null".
        return (f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(text)}\r\nAccess-Control-Allow-Origin: null\r\n"
                "Connection: close\r\n\r\n").encode() + text

    first = rfile.readline(MAX_BODY).decode("latin-1").split()
    headers = {}
    for _ in range(100):
        line = rfile.readline(MAX_BODY).decode("latin-1").strip()
        if not line:
            break
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    if len(first) != 3 or first[0] != "POST":
        return reply("405 Method Not Allowed", {"ok": False, "url": "", "error": "POST only"})
    size = headers.get("content-length", "")
    if not size.isdigit() or int(size) > MAX_BODY:
        return reply("400 Bad Request", {"ok": False, "url": "", "error": "bad length"})
    try:
        result = act_(rfile.read(int(size)).decode())
    except Exception as exc:  # noqa: BLE001 — the page must hear about every failure
        result = {"ok": False, "url": "", "error": str(exc)[:200]}
    return reply("200 OK", result)


def serve() -> None:
    """Answer the connection launchd passed as stdin/stdout/stderr."""
    sock = os.dup(0)
    # Anything printed here or by gh goes to the log, never into the response.
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(log, 1)
    os.dup2(log, 2)
    with os.fdopen(os.dup(sock), "rb") as rfile:
        out = answer(rfile)
    try:
        with os.fdopen(sock, "wb") as wfile:
            wfile.write(out)
    except OSError:      # the tab was closed; what was asked for has still been done
        pass


def plist() -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(REPO_DIR / ".venv/bin/python"),
                             str(Path(__file__).resolve()), "serve"],
        "WorkingDirectory": str(REPO_DIR),
        "EnvironmentVariables": {"PATH": ":".join((
            str(Path("~/.local/bin").expanduser()), "/opt/homebrew/bin", "/usr/local/bin",
            "/usr/bin", "/bin"))},
        "Sockets": {"Listeners": {"SockNodeName": "127.0.0.1", "SockServiceName": str(PORT),
                                  "SockFamily": "IPv4"}},
        "inetdCompatibility": {"Wait": False},
    }


def install() -> int:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps(plist()))
    return subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)]).returncode


def uninstall() -> int:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    commands = {"serve": serve, "install": install, "uninstall": uninstall}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(commands[sys.argv[1]]())

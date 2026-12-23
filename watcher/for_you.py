"""The top of a follow-up page: what to do on the PR, then each of your comments beside
the author's answer to it, then what else changed and who asked for it.

`build` is pure. It joins the settle check's standing (watcher/standing.py) to the PR's
saved events (watcher/history.py): an answer is what the author wrote in your comment's
thread after it. The standing decides what is settled; this module only words it.
"""

from __future__ import annotations

import html
import re

from triage import comment_kind
from watcher import history, standing

_WAITING = ("pending", "unanswered")
# state -> what the author did, as the end of "Comment 2 (title) …"
_DID = {"wrong": "has a fix that looks wrong", "pushback": "got pushback",
        "declined": "was declined as a follow-up", "question": "got a question back",
        "unlinked": "was put off with no ticket linked", "partial": "is only partly done",
        "different": "was done another way", "blocking_deferred": "is blocking, and was moved to a ticket"}


def _n(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _choice(row: dict) -> str:
    """The choice a comment leaves you, after Claude's analysis (a paragraph of its own) when
    it judged the answer."""
    judged = standing.analysis_text(row)
    return (f"\n\n{judged}\n\n" if judged else "") + standing.DECIDE.get(row["state"], "") + (
        "." if row["state"] in standing.DECIDE else "")


def _answers(item: dict, events: list[dict], author: str) -> list[dict]:
    """The author's replies in the item's thread, after your comment."""
    ask = next((e for e in events if e["url"] == item["url"]), None)
    if not ask or not ask.get("thread"):
        return []
    return [e for e in events if e.get("thread") == ask["thread"] and e["actor"] == author
            and e["text"] and history._ts(e["at"]) > history._ts(ask["at"])]


def _replies(events: list[dict], author: str, me: str, bots) -> list[dict]:
    """The author's replies in other reviewers' threads, for standing.askers."""
    return [{"to": e["to"], "text": e["text"], "url": e.get("thread") or e["url"]} for e in events
            if e["actor"] == author and e["kind"] == "reply" and e.get("to")
            and e["to"] != me and e["to"] not in bots]


def build(st: dict, events: list[dict], me: str, head: str = "", bots=()) -> dict:
    """{"todo", "points": [(text, url)], "rows": [{**item, n, answers}], "changes":
    [{**change, by}], "author"}. Logins stay logins. Pure."""
    author = next((e["actor"] for e in events if e["kind"] == "opened"), "")
    rows = [{**i, "n": n, "answers": _answers(i, events, author)}
            for n, i in enumerate(st.get("items") or [], 1)]
    replies = _replies(events, author, me, bots)
    changes = [{**c, "by": c.get("by") or standing.askers(c, replies)} for c in st.get("new") or []]
    decide = [r for r in rows if not r["clear"] and r["state"] not in _WAITING]
    waiting = [r for r in rows if not r["clear"] and r["state"] in _WAITING]
    unasked = [c for c in changes if not c["by"]]
    mine = next((e for e in reversed(events) if e["actor"] == me
                 and e["kind"] in ("approved", "changes_requested")), None)

    points = []
    if mine and mine["kind"] == "approved" and head and mine.get("head") == head:
        todo = "Nothing to do: you approved this version"
    elif decide:
        todo = f"Decide {_n(len(decide), 'thing')}, then approve or reply"
        points += [(f"Comment {r['n']} ({r['title']}) {_DID.get(r['state'], 'needs a look')}. "
                    f"{r['note']} {_choice(r)}".strip(), r["url"]) for r in decide]
    elif st.get("label") == "call" and not changes:
        todo = "Your call: " + (" + ".join(st.get("reasons") or []) or st.get("line") or "")
        points.append((st.get("line") or "", ""))
    elif waiting:
        todo = f"Nothing yet: waiting on @{author} for {_n(len(waiting), 'comment')}"
    elif unasked:
        todo = f"Look over {_n(len(unasked), 'change')} nobody asked for, then approve"
    else:
        todo = "Approve: everything you asked for is done"
    if waiting and decide:
        points.append((f"Still waiting on @{author} for {_n(len(waiting), 'comment')}.", ""))
    done = len([r for r in rows if r["clear"]])
    if done:
        points.append((f"{'All' if done == len(rows) else 'The other'} "
                       f"{_n(done, 'comment')} {'is' if done == 1 else 'are'} settled.", ""))
    if changes:
        who = list(dict.fromkeys("@" + x["login"] for c in changes for x in c["by"]))
        points.append((f"{_n(len(changes), 'other change')}: " + ", ".join(
            ([f"{len(changes) - len(unasked) if unasked else 'all'} asked for by {' and '.join(who)}"] if who else [])
            + ([f"{len(unasked)} nobody asked for"] if unasked else [])) + ".", ""))
    if mine and mine["kind"] == "changes_requested":
        points.append(("Your change request blocks this PR until you approve.", mine["url"]))
    return {"todo": todo, "since": st.get("line") or "", "points": points, "rows": rows, "changes": changes, "author": author}


CSS = """
.todo { border:2px solid var(--accent); border-radius:8px; padding:12px 18px; margin:0 0 28px; }
.todo h2 { margin:0 0 6px; border:0; padding:0; } .todo > p { margin:.2em 0 .6em; } .todo ul { margin:0; padding-left:1.2em; }
.mine { list-style:none; margin:0 0 28px; padding:0; }
.mine > li { display:grid; grid-template-columns:9.5em minmax(0,1fr); gap:0 20px; padding:12px 0;
             border-top:1px solid var(--border); }
.mine > li:first-child { border-top:0; }
.mine .links { font-size:14px; } .mine .links a { display:block; }
.mine p { margin:.2em 0; } .mine .note { color:var(--muted); font-size:14px; }
.todo .analysis { border-left:3px solid var(--accent); padding-left:12px; margin:.6em 0; }
.mine .state { font-weight:600; } .mine .held .state { color:#cf222e; }
.said { font-size:14px; overflow-wrap:anywhere; }
.said > * { margin:.35em 0; } .said pre { white-space:pre-wrap; }
details.said { border:0; padding:0; margin:.35em 0; }
details.said > summary { font-weight:400; margin:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
details.said[open] > summary > .short, details.said:not([open]) > summary > .less { display:none; }
@media (max-width:600px) { .mine > li { grid-template-columns:minmax(0,1fr); } }
"""


def _link(url: str, words: str) -> str:
    return (f'<a href="{html.escape(url)}">{html.escape(words)}</a>'
            if url.startswith("https://") else html.escape(words))


def section_html(b: dict, names) -> str:
    def name(login: str) -> str:
        return names.get(login, login)

    def say(text: str) -> str:
        text = html.escape(re.sub(r"@([\w-]+)", lambda m: name(m[1]), text), quote=False)
        return re.sub(r"`([^`]+)`", r"<code>\1</code>", text)

    def paras(text: str) -> str:
        first, *rest = text.split("\n\n")
        return say(first) + "".join(f'<p class="{"analysis" if len(rest) > 1 and not i else ""}">{say(x)}</p>'
                                    for i, x in enumerate(rest))

    author = name(b["author"]) or "the author"
    out = [f'<section class="todo" aria-label="What to do"><h2>{say(b["todo"])}</h2>'
           + (f'<p>Since your last review: {say(b["since"])}</p>' if b["since"] else "") + "<ul>"
           + "".join(f"<li>{paras(t)}" + (f" {_link(u, 'Open it')}" if u else "") + "</li>"
                     for t, u in b["points"] if t) + "</ul></section>"]
    if b["rows"]:
        # What needs you comes first; the numbers keep each comment's own place.
        rows = []
        for r in sorted(b["rows"], key=lambda r: r["clear"]):
            icon, words, _ = standing.STATES[r["state"]]
            if r["state"] == "linked" and r.get("ticket"):
                words = f"moved to {r['ticket']}"
            links = [_link(r["url"], "Your comment ↗")] if r["url"] else []
            links += [_link(a["url"], f"{author}'s reply ↗") for a in r["answers"]]
            said = "".join(history._said_html(a["text"]) for a in r["answers"])
            if not said and r.get("replied") is False:
                said = f'<p class="note">{html.escape(author)} didn’t reply.</p>'
            note = f'<p class="note">Claude: {say(r["note"])}</p>' if r["note"] else ""
            rows.append(
                f'<li{"" if r["clear"] else " class=held"}><div class="links">{"".join(links)}</div><div>'
                f'<p>{r["n"]}. {comment_kind.SQUARES.get(r["kind"], "")} <strong>{say(r["title"])}</strong>'
                f' · <span class="state">{icon} {html.escape(words)}</span></p>{said}{note}</div></li>')
        out.append(f'<section><h2>Your comments and {html.escape(author)}’s answers</h2>'
                   f'<ol class="mine">{"".join(rows)}</ol></section>')
    if b["changes"]:
        rows = []
        for c in b["changes"]:
            links = "".join(_link(x["url"], f"{name(x['login'])}'s comment ↗") for x in c["by"])
            by = " and ".join(name(x["login"]) for x in c["by"])
            why = f"Asked for by {by}." if by else c["why"]
            rows.append(f'<li><div class="links">{links or "Nobody asked"}</div>'
                        f'<div><p>{say(c["what"])}</p><p class="note">{say(why)}</p></div></li>')
        out.append(f'<section><h2>What else changed</h2><ol class="mine">{"".join(rows)}</ol></section>')
    return "".join(out)


def page_html(pr_url: str, st: dict, head: str = "", folder=None) -> str:
    """The section for a PR's page; '' when nothing is saved for the PR."""
    import names
    import settings
    m = re.fullmatch(r"https://github\.com/[\w.-]+/([\w.-]+)/pull/(\d+)", pr_url)
    events = history.load(m[1], int(m[2]), folder) if m else []
    if not events:
        return ""
    cfg = settings.load()
    return section_html(build(st, events, cfg["me"], head, cfg["watcher"]["bots"]), names.book())

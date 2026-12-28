"""The short, human version of a review draft: what the PR does, what to do, what to post.

    .venv/bin/python review/brief.py <draft.md>     write the brief, print its path

A draft (code_reviews/<KEY>-<repo>.md) carries everything the review process needs:
issues with evidence, pre-merge gates, acceptance criteria, what the reviewer read. The
brief keeps four things from it, in its own words:

  - the heading, links to the PR and its Jira ticket, and the TL;DR
  - "The ticket": what the ticket asks for, in a few sentences, right under the heading so
    the goal is read before anything else (left out when the draft has none)
  - "What I propose": the draft's "Decisions for you" section, which holds the proposed
    action (approve, comment, request changes) and the exact text of each comment
    proposed for posting. The verdict has no number; the comments count from 1
  - the Summary

A draft that an update review has since extended (the `<!-- update:start -->` block,
review/record.py) has decisions written for an older head. Its brief shows the update's
one-line summary and the action and comments it proposes; an update without a proposal
shows the findings still open at the current head, and the decisions that
still hold when the update proposed nothing itself (`standing_decisions`): a comment while every finding it covers is unresolved,
the verdict and its review body only while nothing was resolved and nothing new came up.
Which findings are open comes from the PR's record; their text comes from the draft,
because the record keeps only the first 240 characters.

Briefs are written to output/briefs/<draft stem>.md, a plain Markdown file that Herdr's
file-viewer renders; nothing reads them back.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402
from review import record as review_record  # noqa: E402

OUT_DIR = settings.REPO_DIR / "output" / "briefs"

# The update section's heading for what to post at its head (review/update_review.py).
PROPOSED = "Proposed action and comments"

# The draft's section on what the Jira ticket asks for (the pr-reviewer agent writes it).
TICKET = "The ticket"

_UPDATE = re.compile(re.escape(review_record.UPDATE_START) + r"(.*?)"
                     + re.escape(review_record.UPDATE_END), re.S)
_HEADING = re.compile(r"^## (.+?)(?: · head [0-9a-f]{7,40})?\s*$", re.M)
_TLDR = re.compile(r"^\*\*TL;DR:\*\*.*$", re.M)
_PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_UPDATE_HEAD = re.compile(r"^## Update since .*?head `([0-9a-f]+)`.*$", re.M)


_TICKET_KEY = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")


def ticket_urls(heading: str, cfg: dict | None = None) -> list[str]:
    """Jira links for the ticket keys a heading leads with. A key inside the title (after
    the first "(" or "·") names some other ticket and gets none. Empty when
    `[jira] browse_url` isn't set."""
    base = (cfg or settings.load()).get("jira", {}).get("browse_url") or ""
    keys = _TICKET_KEY.findall(re.split(r"[(·]", heading, maxsplit=1)[0])
    return [f"{base}{key}" for key in dict.fromkeys(keys)] if base else []


def sections(body: str) -> dict[str, str]:
    """`### Name` -> its text, for the draft body's level-3 sections."""
    out: dict[str, str] = {}
    parts = re.split(r"^### (.+?)\s*$", body, flags=re.M)
    for name, text in zip(parts[1::2], parts[2::2]):
        out[name.strip()] = text.strip()
    return out


def _separate_rules(text: str) -> str:
    """Put a blank line before every `---`, so a line of comment text above one stays text
    instead of turning into a Markdown heading."""
    return re.sub(r"(?<=\S)\n---\s*$", "\n\n---", text, flags=re.M)


def full_texts(secs: dict[str, str]) -> dict[tuple, str]:
    """(number, path, line) -> a finding's whole text, continuation lines included, from
    the draft's issues section."""
    text = secs.get("Issues") or secs.get("Actions required") or ""
    found = list(review_record.FINDING_LINE_RE.finditer(text))
    ends = [m.start() for m in found[1:]] + [len(text)]
    out = {}
    for m, end in zip(found, ends):
        path, line = review_record._where(m["where"])
        out[int(m["n"]), path, line] = text[m.start("text"):end].strip()
    return out


def full_by_id(text: str) -> dict[str, str]:
    """Finding id -> its whole text, for every finding in a draft: "f<n>" from the first
    review, "u<sha7>-<n>" from the "New issues" of each update block."""
    first = full_texts(sections(_UPDATE.sub("", text)))
    out = {f"f{n}": t for (n, _, _), t in first.items()}
    for block in _UPDATE.findall(text):
        head = _UPDATE_HEAD.search(block)
        new = (sections(block).get("New issues") or "").split("**What changed:**")[0]
        if head:
            out.update({f"u{head[1][:7]}-{n}": t
                        for (n, _, _), t in full_texts({"Issues": new}).items()})
    return out


def _finding(f: dict, full: dict[tuple, str]) -> str:
    mark = review_record.MARKS.get(f.get("severity") or "", "•")
    where = f.get("path") or ""
    if where and f.get("line"):
        where = f"{where}:{f['line']}"
    lead = f"`{where}`: " if where else ""
    text = full.get((f.get("n"), f.get("path"), f.get("line")))
    if not text:
        text = (f.get("summary") or "").strip()
        if len(text) >= review_record.SUMMARY_LIMIT - 1:   # cut; strip() can drop a space
            text += "…"
    return f"- {mark} {lead}{text}"


_ITEM = re.compile(r"^\d+\. ", re.M)
_ORDER = {"blocking": 0, "suggestion": 1, "decision": 2, "nit": 3}


_LEAD = re.compile(r"^[\s*-]*(?:\d+\.\s*)?" + review_record.SEVERITY_LEAD, re.I)


def _rank(line: str) -> int:
    """A bullet's place by the severity it leads with: mark, word, or both."""
    m = _LEAD.match(line)
    return _ORDER[review_record.severity_of_mark(m)] if m and (m["mark"] or m["word"]) else 9


def new_issues(block: str) -> list[str]:
    """The update block's "New issues", one Markdown bullet each, in full."""
    text = sections(block).get("New issues") or ""
    text = text.split("**What changed:**")[0]
    starts = [m.start() for m in _ITEM.finditer(text)]
    items = [text[a:b].strip() for a, b in zip(starts, starts[1:] + [len(text)])]
    return ["- " + _ITEM.sub("", item, count=1) for item in items if item]


_REF = re.compile(r"\b(?:issue|item|nit|finding|suggestion)s? (\d+(?:(?:, | and |, and )\d+)*)", re.I)


def split_decisions(text: str) -> list[str]:
    """The unnumbered verdict, when the text opens with one, then the numbered decisions,
    each with its proposed text. A numbered line between two `---` rules belongs to the
    comment text there and starts no decision."""
    items: list[list[str]] = []
    quoted = False
    for ln in text.splitlines():
        if ln.strip() == "---":
            quoted = not quoted
        if not quoted and (_ITEM.match(ln)
                           or (not items and review_record.VERDICT_RE.match(ln))):
            items.append([])
        if items:
            items[-1].append(ln)
    return ["\n".join(item).strip() for item in items]


def _covers(decision: str, findings: list[dict]) -> list[dict]:
    """The findings a decision names, by number or by `path:line`, outside its proposed text."""
    prose = "".join(re.split(r"^\s*---\s*$", decision, flags=re.M)[::2])
    numbers = {int(n) for m in _REF.finditer(prose) for n in re.findall(r"\d+", m[1])}
    places = {review_record._where(w) for w in re.findall(r"`([^`\s]+:\d+)`", prose)}
    return [f for f in findings
            if f.get("n") in numbers or (f.get("path"), f.get("line")) in places]


def standing_decisions(text: str, rec: dict | None, has_new: bool) -> tuple[list[str], bool]:
    """(the decisions that still hold at the current head, whether all of them do)."""
    findings = [f for f in (rec or {}).get("findings") or []
                if str(f.get("id", "")).startswith("f")]
    unresolved = [f for f in findings if f.get("status", "open") in ("open", "not")]
    unchanged = bool(findings) and len(unresolved) == len(findings) and not has_new
    decisions = split_decisions(text)
    kept = []
    for d in decisions:
        named = [] if review_record.VERDICT_RE.match(d) else _covers(d, findings)
        if all(f in unresolved for f in named) if named else unchanged:
            kept.append(d)
    return kept, len(kept) == len(decisions)


def still_open(block: str, rec: dict | None, full: dict[tuple, str]) -> list[str]:
    first = [_finding(f, full) for f in ((rec or {}).get("findings") or [])
             if str(f.get("id", "")).startswith("f")
             and f.get("status", "open") in review_record.OPEN]
    return sorted(first + new_issues(block), key=_rank)


def build(text: str, rec: dict | None = None, cfg: dict | None = None) -> str:
    """The brief's Markdown for a draft's text; `rec` is the PR's record, used only when
    the draft carries an update block."""
    text = review_record.unnumber_verdict(text)
    update = _UPDATE.search(text)
    body = _UPDATE.sub("", text)
    heading = _HEADING.search(body)
    pr = _PR_LINK.search(body)
    tldr = _TLDR.search(body)
    secs = sections(body)

    out: list[str] = []
    if heading:
        out.append(f"# {heading.group(1).strip()}")
    if secs.get(TICKET):   # one paragraph: view_draft.render lifts it above the post panel
        out += ["", f"**{TICKET}:** {' '.join(secs[TICKET].split())}", ""]
    if pr:
        out.append(f"🔗 {pr.group(0)}")
    for url in ticket_urls(heading.group(1), cfg) if heading else []:
        out += ["", f"🔗 {url}"]   # the blank line keeps each link on its own line
    out.append("")

    if update:
        block = update.group(1)
        head = _UPDATE_HEAD.search(block)
        line = next((ln.strip() for ln in block.splitlines()
                     if ln.strip() and not ln.startswith("#")), "")
        out.append(f"**Updated{' at ' + head.group(1) if head else ''}:** {line}")
        out.append("")
    elif tldr:
        out.append(tldr.group(0))
        out.append("")

    out += ["## What I propose", ""]
    if update:
        proposed = sections(update.group(1)).get(PROPOSED)
        rec = review_record.synced(rec) if rec else None
        still = still_open(update.group(1), rec, full_texts(secs))
        if proposed:
            out.append(_separate_rules(proposed))
        elif still:
            out.append("Still open at the current head:")
            out.append("")
            out += still
        else:
            out.append("Nothing is still open at the current head.")
        # Findings an earlier update raised count as new too: no decision covers them.
        has_new = bool(new_issues(update.group(1))) or any(
            not str(f.get("id", "")).startswith("f") and f.get("status", "open") in review_record.OPEN
            for f in (rec or {}).get("findings") or [])
        kept, every = standing_decisions(secs.get("Decisions for you") or "", rec, has_new)
        if proposed:
            pass   # written for this head, so no earlier decision is needed
        elif kept:
            note = ("_Written at the first review; every issue is still open, so all of it stands._"
                    if every else "_Written at the first review; only the parts whose issues are "
                    "still open are shown. The rest needs new text for this head._")
            out += ["", "### Proposed action and comments", "", note, "",
                    _separate_rules("\n\n".join(kept))]
        else:
            out += ["", "_No action or comment text is drafted for this head yet. Any earlier "
                    "proposal was for an older commit, so it's left out here._"]
    else:
        out.append(_separate_rules(secs.get("Decisions for you") or "No decisions in the draft."))
    if secs.get("Summary"):
        out += ["", "## Summary", ""]
        if update:
            out += ["_Written at the first review; the Updated line above says what changed "
                    "since._", ""]
        out += [secs["Summary"], ""]
    return review_record.restamp("\n".join(out).rstrip() + "\n")


def write(draft: Path, rec: dict | None = None) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{draft.stem}.md"
    out.write_text(build(draft.read_text(errors="replace"), rec), encoding="utf-8")
    return out


def _draft_sections(path: Path, cfg: dict | None = None) -> dict[str, str]:
    """The first review's sections of a .md directly in review.drafts_dir (not its notes/
    folder); {} for any other file."""
    if path.name.endswith("-rollup.md"):   # a story rollup (review/story_rollup.py)
        return {}
    try:
        drafts = settings.path_of((cfg or settings.load())["review"]["drafts_dir"]).resolve()
        if path.suffix != ".md" or path.resolve().parent != drafts:
            return {}
        return sections(_UPDATE.sub("", path.read_text(errors="replace")))
    except (OSError, KeyError):
        return {}


def is_review_draft(path: Path, cfg: dict | None = None) -> bool:
    """A coworker or self review draft with a Summary or Decisions section to brief."""
    secs = _draft_sections(path, cfg)
    return "Summary" in secs or "Decisions for you" in secs


def ticket_first(text: str, ticket: str) -> str:
    """A whole draft with its heading and what the ticket asks for moved to the top."""
    heading = _HEADING.search(_UPDATE.sub("", text))
    rest = re.sub(rf"^### {TICKET}\s*?\n.*?(?=^#{{1,3}} |\Z)", "", text, count=1, flags=re.S | re.M)
    lead = f"# {heading.group(1).strip()}\n\n" if heading else ""
    return f"{lead}**{TICKET}:** {' '.join(ticket.split())}\n\n{rest}"


def record_for(draft: Path) -> dict | None:
    """The PR's record, from the draft's .json sidecar (review/record.py keeps both)."""
    try:
        rec = json.loads(draft.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return None
    loaded = review_record.load(rec.get("repo") or "", rec.get("number") or 0)
    return loaded or review_record.synced(rec)


def for_viewing(path: Path, cfg: dict | None = None) -> Path:
    """What to show a person for `path`: the brief of a review draft (written fresh); a
    draft with nothing to brief in full, led by what its ticket asks for; else `path`
    itself."""
    try:
        if is_review_draft(path, cfg):
            return write(path, record_for(path))
        ticket = _draft_sections(path, cfg).get(TICKET)
        if not ticket:
            return path
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f"{path.stem}.md"
        out.write_text(ticket_first(path.read_text(errors="replace"), ticket), encoding="utf-8")
        return out
    except OSError:
        return path


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: brief.py <draft.md>", file=sys.stderr)
        return 2
    print(write(Path(argv[0])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

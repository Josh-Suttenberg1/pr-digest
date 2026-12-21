"""The short, human version of a review draft: what the PR does, what to do, what to post.

    .venv/bin/python review/brief.py <draft.md>     write the brief, print its path

A draft (code_reviews/<KEY>-<repo>.md) carries everything the review process needs:
issues with evidence, pre-merge gates, acceptance criteria, what the reviewer read. The
brief keeps three things from it, in its own words:

  - the heading (ticket, PR, link) and the TL;DR
  - the Summary
  - "What I propose": the draft's "Decisions for you" section, which holds the proposed
    action (approve, comment, request changes) and the exact text of each comment
    proposed for posting

A draft that an update review has since extended (the `<!-- update:start -->` block,
review/record.py) has decisions written for an older head. Its brief shows the update's
one-line summary and the findings still open at the current head (from the PR's record)
in place of those decisions, and says that no comment text is drafted for this head yet.
Findings the first review raised read from the record; findings the update raised read
from the update block's "New issues", whose text the record keeps only cut short.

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

_UPDATE = re.compile(re.escape(review_record.UPDATE_START) + r"(.*?)"
                     + re.escape(review_record.UPDATE_END), re.S)
_HEADING = re.compile(r"^## (.+?)(?: · head [0-9a-f]{7,40})?\s*$", re.M)
_TLDR = re.compile(r"^\*\*TL;DR:\*\*.*$", re.M)
_PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_UPDATE_HEAD = re.compile(r"^## Update since .*?head `([0-9a-f]+)`.*$", re.M)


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


def _finding(f: dict) -> str:
    mark = review_record.MARKS.get(f.get("severity") or "", "•")
    where = f.get("path") or ""
    if where and f.get("line"):
        where = f"{where}:{f['line']}"
    lead = f"`{where}`: " if where else ""
    return f"- {mark} {lead}{(f.get('summary') or '').strip()}"


_ITEM = re.compile(r"^\d+\. ", re.M)
_ORDER = {"blocking": 0, "suggestion": 1, "decision": 2, "nit": 3}


_LEAD = re.compile(r"^[\s*-]*(?:\d+\.\s*)?" + review_record.SEVERITY_LEAD, re.I)


def _rank(line: str) -> int:
    """A bullet's place by the severity it leads with: circle, word, or both."""
    m = _LEAD.match(line)
    return _ORDER[review_record.severity_of_mark(m)] if m and (m["mark"] or m["word"]) else 9


def new_issues(block: str) -> list[str]:
    """The update block's "New issues", one Markdown bullet each, in full."""
    text = sections(block).get("New issues") or ""
    text = text.split("**What changed:**")[0]
    starts = [m.start() for m in _ITEM.finditer(text)]
    items = [text[a:b].strip() for a, b in zip(starts, starts[1:] + [len(text)])]
    return ["- " + _ITEM.sub("", item, count=1) for item in items if item]


def still_open(block: str, rec: dict | None) -> list[str]:
    first = [_finding(f) for f in (review_record.synced(rec).get("findings") or [] if rec else [])
             if str(f.get("id", "")).startswith("f")
             and f.get("status", "open") in review_record.OPEN]
    return sorted(first + new_issues(block), key=_rank)


def build(text: str, rec: dict | None = None) -> str:
    """The brief's Markdown for a draft's text; `rec` is the PR's record, used only when
    the draft carries an update block."""
    update = _UPDATE.search(text)
    body = _UPDATE.sub("", text)
    heading = _HEADING.search(body)
    pr = _PR_LINK.search(body)
    tldr = _TLDR.search(body)
    secs = sections(body)

    out: list[str] = []
    if heading:
        out.append(f"# {heading.group(1).strip()}")
    if pr:
        out.append(f"🔗 {pr.group(0)}")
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

    if secs.get("Summary"):
        out += ["## Summary", ""]
        if update:
            out += ["_Written at the first review; the Updated line above says what changed "
                    "since._", ""]
        out += [secs["Summary"], ""]

    out += ["## What I propose", ""]
    if update:
        still = still_open(update.group(1), rec)
        if still:
            out.append("Still open at the current head:")
            out.append("")
            out += still
        else:
            out.append("Nothing is still open at the current head.")
        out += ["", "_No action or comment text is drafted for this head yet. The earlier "
                "proposal was for an older commit, so it's left out here._"]
    else:
        out.append(_separate_rules(secs.get("Decisions for you") or "No decisions in the draft."))
    return "\n".join(out).rstrip() + "\n"


def write(draft: Path, rec: dict | None = None) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{draft.stem}.md"
    out.write_text(build(draft.read_text(errors="replace"), rec), encoding="utf-8")
    return out


def is_review_draft(path: Path, cfg: dict | None = None) -> bool:
    """A coworker or self review draft: a .md directly in review.drafts_dir (not its
    notes/ folder) with a Summary or Decisions section to brief."""
    if path.name.endswith("-rollup.md"):   # a story rollup (review/story_rollup.py)
        return False
    try:
        drafts = settings.path_of((cfg or settings.load())["review"]["drafts_dir"]).resolve()
        if path.suffix != ".md" or path.resolve().parent != drafts:
            return False
        secs = sections(_UPDATE.sub("", path.read_text(errors="replace")))
    except (OSError, KeyError):
        return False
    return "Summary" in secs or "Decisions for you" in secs


def record_for(draft: Path) -> dict | None:
    """The PR's record, from the draft's .json sidecar (review/record.py keeps both)."""
    try:
        rec = json.loads(draft.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return None
    loaded = review_record.load(rec.get("repo") or "", rec.get("number") or 0)
    return loaded or review_record.synced(rec)


def for_viewing(path: Path, cfg: dict | None = None) -> Path:
    """What to show a person for `path`: the brief of a review draft (written fresh),
    else `path` itself."""
    if not is_review_draft(path, cfg):
        return path
    try:
        return write(path, record_for(path))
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

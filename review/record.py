"""The one record per PR of what was reviewed: state/reviews/<repo>#<n>.json.

bin/review-pr writes it with every draft (review_pr.write_drafts), next to the draft's
`.json` sidecar, which holds the same record. An update review (review/update_review.py)
and a carried-forward draft (review/auto_draft.py, when new commits change nothing in
the PR's own diff) rewrite it. The menu reads it for the draft's state and cost.

Fields beyond the draft's metadata (key, repo, number, draft, story, severity, counts,
cost_usd, generated_at, run_dir, ...):

  head      the head commit the draft is current for: the reviewed head, or a later
            head whose changes an update review covered or that changed nothing in the
            PR's own diff.
  findings  every finding the draft has raised, in the draft's numbering:
            {id ("f<n>", or "u<sha7>-<n>" for one an update review raised), n,
             severity (blocking | suggestion | nit | decision), path, line (int or
             None), summary, status, status_note, status_head}
            status is "open" until an update review judges it: "addressed",
            "partly", "not" or "no_longer_relevant". status_head is the head it was
            judged at.
  pr_diff   the PR's own diff at `head`: {head, merge_base, fingerprint (sha), files
            ({path: sha} over each file's added and removed lines)}, from
            review/interdiff.py. Absent until the scheduler has computed it.
  history   [{kind: full | update | carried, from, to, at, cost_usd, duration_s,
              summary}], oldest first.
  comment_verdicts
            the latest verdict on each review comment an update review judged:
            {id (the thread's first comment), author, path, line, url, head, verdict
             (addressed | partly | not_addressed), mechanical, evidence, note}, in
            watcher/followup.py's verdict shape.

The follow-up jobs and the automatic re-approval (watcher/followup.py) keep their own
per-comment verdicts today; they can read `findings` and `head` here to agree with the
draft about what is still open.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402
from triage import comment_kind  # noqa: E402

INDEX_DIR = settings.STATE_DIR / "reviews"

# A finding's line leads with its severity: `1. 🟥 **Blocking** · \`path:line\` — …`.
# The square is comment_kind.SQUARES'; a "decision" is a question put to someone.
# Reading is forgiving: the mark, the word, or both; the word bold or plain, any case; and
# the mark a square or one of OLD_MARKS, which drafts on disk still carry. Writers don't
# have to add the square: `restamp` does.
SEVERITY_KINDS = {"blocking": "blocking", "suggestion": "suggestion", "nit": "nit",
                  "decision": "question"}
SQUARES = {s: comment_kind.SQUARES[k] for s, k in SEVERITY_KINDS.items()}
WORDS = {s: comment_kind.WORDS[k] for s, k in SEVERITY_KINDS.items()}
OLD_MARKS = {"🔴": "blocking", "🟡": "suggestion", "🔵": "nit", "⚠": "decision"}
_MARK_SEVERITY = {**OLD_MARKS, **{sq: s for s, sq in SQUARES.items()}}
SEVERITIES = {"blocking": "blocking", "suggestion": "suggestion", "nit": "nit",
              "question": "decision", "decision": "decision",
              "product question": "decision", "code question": "decision"}
# What writers put at the head of a finding: PLAIN for terminal output and HTML, MARKS
# (word in bold) for a draft or brief.
PLAIN = {k: f"{SQUARES[k]} {w}" for k, w in WORDS.items()}
MARKS = {k: f"{SQUARES[k]} **{w}**" for k, w in WORDS.items()}
SUMMARY_LIMIT = 240   # characters of a finding's text the record keeps
OPEN = ("open", "partly", "not")
STATUSES = ("addressed", "partly", "not", "no_longer_relevant")

_MARK = "(?:" + "|".join(_MARK_SEVERITY) + ")\ufe0f?"
_WORD = r"blocking|suggestion|nit|question|decision|product question|code question"
_WORD_SEP = r"\*{0,2}(?:" + _WORD + r"):?\*{0,2}(?=\s*(?:[·—:–`-]|$))"
# The severity lead: an optional mark, then an optional word that a separator follows;
# the lookahead insists on at least one of the two.
SEVERITY_LEAD = (
    r"(?=" + _MARK + r"|" + _WORD_SEP + r")"
    r"(?:(?P<mark>" + _MARK + r")\s*)?"
    r"(?:\*{0,2}(?P<word>" + _WORD + r"):?\*{0,2}(?=\s*(?:[·—:–`-]|$)))?")

FINDING_LINE_RE = re.compile(
    r"^\s*(?P<n>\d+)\.\s*" + SEVERITY_LEAD +
    r"\s*·?\s*(?:`(?P<where>[^`]+)`)?\s*[—:–-]?\s*(?P<text>.*)$",
    re.M | re.I)


def severity_of_mark(m: re.Match) -> str:
    """The severity a SEVERITY_LEAD match carries: its word when it has one, else its mark."""
    if m["word"]:
        return SEVERITIES[m["word"].lower()]
    return _MARK_SEVERITY[m["mark"].replace("\ufe0f", "")]


_ISSUES_HEADING = re.compile(r"^#{2,4} (?:Issues|Actions required|New issues)\b", re.I)
_LEAD_LINE = re.compile(r"^(?P<lead>\s*(?:[-*]\s+)?(?P<num>\d+\.\s+)?)" + SEVERITY_LEAD, re.I)
_TLDR_START = "**TL;DR:**"


def marked(text: str) -> set[str]:
    """The severities whose mark (a square, or an old one) appears anywhere in `text`."""
    return {s for m, s in _MARK_SEVERITY.items() if m in text}


def restamp(text: str) -> str:
    """`text` (a draft, brief or update section) with every severity shown as its square:
    each finding's lead becomes "🟥 **Blocking**", and marks in the TL;DR line become
    squares. A lead that is only a word gets its square inside an issues section, and is
    left alone elsewhere: it may be comment text bound for GitHub, where labels carry no
    emoji."""
    out, issues = [], False
    for line in text.split("\n"):
        if line.startswith("#"):
            issues = bool(_ISSUES_HEADING.match(line))
        if line.startswith(_TLDR_START):
            for old, severity in OLD_MARKS.items():
                line = re.sub(old + "\ufe0f?", SQUARES[severity], line)
            line = re.sub(r"^(\*\*TL;DR:\*\*) (?=\d+ blocking\b)", rf"\1 {SQUARES['blocking']} ", line)
            line = re.sub(r"^(\*\*TL;DR:\*\*) (?=needs decision\b)", rf"\1 {SQUARES['decision']} ", line)
        else:
            m = _LEAD_LINE.match(line)
            if m and m["lead"].strip() and (m["mark"] or (issues and m["num"])):
                severity = severity_of_mark(m)
                word = m["word"].capitalize() if m["word"] else WORDS[severity]
                if word == "Decision":
                    word = WORDS["decision"]
                rest = line[m.end():].strip()
                # The word reads as a severity only when a separator (or a path) follows it.
                after = "·—:–-" + ("`" if m["word"] else "")
                gap = "" if not rest else " " if rest[0] in after else " · "
                line = f"{m['lead']}{SQUARES[severity]} **{word}**{gap}{rest}"
        out.append(line)
    return "\n".join(out)


# What a decision opens with when it is the review's verdict, numbered or not.
VERDICT_RE = re.compile(r"^(?:\d+\. )?\**(?:verdict|review type|approve|comment|request changes)\b",
                        re.I)
_DECISIONS_HEADING = re.compile(r"^#{2,4} (?:Decisions for you|Proposed action and comments)\b", re.I)
_DECISION_REF = re.compile(r"\bdecision (\d+)\b", re.I)


def unnumber_verdict(text: str) -> str:
    """`text` (a draft or an update section) with the verdict that opens a decisions section
    unnumbered, and the decisions after it counting from 1. Text between `---` rules is a
    comment to post and stays as written. A section that already opens with an unnumbered
    verdict, or with anything else, is left alone, so running this twice changes nothing."""
    def ref(m: re.Match) -> str:
        n = int(m[1])
        return f"{m[0][:-len(m[1])]}{n - 1}" if n > 1 else "the verdict"

    out, opening, shifting, quoted = [], False, False, False
    for line in text.split("\n"):
        if line.strip() == "---":
            quoted = not quoted
        elif not quoted or _DECISIONS_HEADING.match(line):
            if re.match(r"#{1,4} ", line):
                opening, shifting, quoted = bool(_DECISIONS_HEADING.match(line)), False, False
            elif opening and line.strip():
                opening = False
                if line.startswith("1. ") and VERDICT_RE.match(line):
                    shifting, line = True, _DECISION_REF.sub(ref, line[3:])
            elif shifting:
                line = _DECISION_REF.sub(ref, line)
                item = re.match(r"(\d+)(\. .*)", line)
                if item:
                    line = f"{max(int(item[1]) - 1, 1)}{item[2]}"
                    if out[-1].strip():
                        out.append("")   # Markdown starts no list right under a paragraph
        out.append(line)
    return "\n".join(out)


UPDATE_START, UPDATE_END = "<!-- update:start -->", "<!-- update:end -->"
UPDATE_BLOCK_RE = re.compile(re.escape(UPDATE_START) + r".*?" + re.escape(UPDATE_END) + r"\n*",
                             re.S)


def key_of(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def path_of(repo: str, number: int, index_dir: Path | None = None) -> Path:
    return (index_dir or INDEX_DIR) / f"{key_of(repo, number)}.json"


def load(repo: str, number: int, index_dir: Path | None = None) -> dict | None:
    """The PR's record, its findings in step with the draft's text (`synced`)."""
    try:
        return synced(renamed(json.loads(path_of(repo, number, index_dir).read_text())))
    except (OSError, ValueError):
        return None


# Severity names a record may carry that SEVERITIES no longer uses, and their names now.
RENAMED = {"advisory": "suggestion"}


def renamed(rec: dict) -> dict:
    """`rec` with any severity name from RENAMED, in its findings and its counts,
    replaced by the current one."""
    if not isinstance(rec, dict):
        return rec
    for f in rec.get("findings") or []:
        if f.get("severity") in RENAMED:
            f["severity"] = RENAMED[f["severity"]]
    c = rec.get("counts")
    if isinstance(c, dict):
        for old, new in RENAMED.items():
            if old in c:
                c[new] = c.get(new, 0) + c.pop(old)
    return rec


def _shape(f: dict) -> tuple:
    return f["n"], f.get("path"), f.get("line"), f.get("severity")


def synced(rec: dict) -> dict:
    """`rec` with its draft findings ("f<n>") re-read from the draft file when the draft
    was edited after the record was written (a session folding corrections in can renumber,
    re-grade or drop findings). A finding still at the same file and line keeps its
    status; findings an update review raised are kept as they are."""
    draft = rec.get("draft")
    if not draft or not Path(draft).is_file():
        return rec
    fresh = parse_findings(Path(draft).read_text(errors="replace"))
    old = [f for f in rec.get("findings") or [] if str(f.get("id", "")).startswith("f")]
    if not fresh or [_shape(f) for f in fresh] == [_shape(f) for f in old]:
        return rec
    # Carry a status only by a place exactly one old finding had (a file and line, or a
    # file alone), so two findings on one file can't swap statuses.
    places = [(f.get("path"), f.get("line")) for f in old if f.get("path")]
    by_where = {(f.get("path"), f.get("line")): f for f in old
                if f.get("path") and places.count((f.get("path"), f.get("line"))) == 1}
    for f in fresh:
        prev = by_where.get((f["path"], f["line"])) if f["path"] else None
        if prev:
            f.update({k: prev[k] for k in ("status", "status_note", "status_head") if k in prev})
    rest = [f for f in rec.get("findings") or [] if not str(f.get("id", "")).startswith("f")]
    return {**rec, "findings": fresh + rest, "counts": counts(fresh + rest)}


def save(rec: dict, index_dir: Path | None = None) -> None:
    """Write the record to the index and to the draft's sidecar."""
    text = json.dumps(rec, indent=2) + "\n"
    target = path_of(rec["repo"], rec["number"], index_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(text)
    os.replace(tmp, target)
    if rec.get("draft"):
        Path(rec["draft"]).with_suffix(".json").write_text(text)


def without_updates(text: str) -> str:
    """A draft's text without the update sections at its top."""
    return UPDATE_BLOCK_RE.sub("", text)


def _where(where: str | None) -> tuple[str | None, int | None]:
    if not where:
        return None, None
    m = re.match(r"^(?P<path>[^\s:]+?)(?::(?P<line>\d+)(?:[-–]\d+)?)?$", where.strip())
    if not m:
        return None, None
    path = m["path"]
    if "/" not in path and "." not in path:
        return None, None
    return path, int(m["line"]) if m["line"] else None


def parse_findings(text: str, prefix: str = "f") -> list[dict]:
    """The numbered findings in a pr-reviewer report: `1. 🟥 **Blocking** · \\`path:line\\` — claim`."""
    out = []
    for m in FINDING_LINE_RE.finditer(without_updates(text)):
        path, line = _where(m["where"])
        summary = re.sub(r"\s+", " ", m["text"]).strip()
        out.append({"id": f"{prefix}{m['n']}", "n": int(m["n"]),
                    "severity": severity_of_mark(m), "path": path, "line": line,
                    "summary": summary[:SUMMARY_LIMIT], "status": "open", "status_note": "",
                    "status_head": None})
    return out


def counts(findings: list[dict]) -> dict[str, int]:
    """Open findings by severity, in the draft sidecar's `counts` shape."""
    out = {name: 0 for name in WORDS}
    for f in findings:
        if f.get("status", "open") in OPEN:
            out[f["severity"]] += 1
    return out


def severity(c: dict[str, int]) -> str:
    if c["blocking"] or c["suggestion"] or c["decision"]:
        return "substantive"
    return "nits-only" if c["nit"] else "clean"


def covers(rec: dict | None, head: str) -> bool:
    """True when the record's draft is current for `head` (a prefix of either counts)."""
    reviewed, live = ((rec or {}).get("head") or "").lower(), (head or "").lower()
    return bool(reviewed and live) and (live.startswith(reviewed) or reviewed.startswith(live))

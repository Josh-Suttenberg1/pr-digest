"""Sort a pasted batch of PRs by what each review draft says to do.

    bin/review-batch < pasted.txt          read the PR links from stdin
    bin/review-batch <url | repo#n> ...    or from the arguments
    bin/review-batch --no-start ...        report only; start no review

For a list of PRs someone asks you to review, all at once. It finds every GitHub PR
link (or `repo#n`) in the text, checks each PR's draft against the PR's live head, and
prints the PRs in groups:

  ✅ No findings        the current draft has no open finding at all
  🟦 Nits only          open nits and nothing bigger
  💬 Discuss            an open suggestion or decision
  🟥 Changes needed     an open blocking finding
  ⏳ Reviewing          no draft for the current head: one is already running, or this
                        run started one (review-drafter/menubar.sh --review, the menu's
                        own path, so the menu shows its progress)
  👍 You approved       your latest decision on the PR is an approval
  ⚫ Closed             merged or closed

Every open finding of a drafted PR is listed under it, one line each in the reviewer's
own words (its first sentence), nits included. Each drafted PR links its draft page (review/view_draft.py, re-rendered here so it is
current), which shows the draft's brief (review/brief.py: summary, proposed action,
proposed comments) with the PR link, the Post review panel, Discuss with Claude and a
Full draft link. In Herdr, the review-page mod shows the brief itself. Nothing
here calls a model or posts anything; the only side effect is starting reviews for PRs
whose draft is missing or out of date.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402
from review import auto_draft  # noqa: E402
from review import record as review_record  # noqa: E402
from triage import priority  # noqa: E402

MENUBAR = settings.REPO_DIR / "review-drafter" / "menubar.sh"
DEFAULT_OWNER = "avetta"

_URL = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
_SHORT = re.compile(r"(?<![\w/.-])([a-z][\w.-]*)#(\d+)\b")
_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
_KIND = re.compile(r"^\*\*([^*]+)\*\*\s*·\s*")

GROUPS = [
    ("clean", "✅ No findings"),
    ("nits", f"{review_record.SQUARES['nit']} Nits only"),
    ("discuss", "💬 Discuss"),
    ("changes", f"{review_record.SQUARES['blocking']} Changes needed"),
    ("reviewing", "⏳ Reviewing"),
    ("approved", "👍 You approved"),
    ("closed", "⚫ Closed"),
]

DRAFTED = ("clean", "nits", "discuss", "changes")
ORDER = {"blocking": 0, "suggestion": 1, "decision": 2, "nit": 3}


def parse_targets(text: str) -> list[tuple[str, str, int]]:
    """(owner, repo, number) for every PR the text names, first mention first."""
    found: list[tuple[int, tuple[str, str, int]]] = []
    for m in _URL.finditer(text):
        found.append((m.start(), (m.group(1), m.group(2), int(m.group(3)))))
    stripped = _URL.sub(" ", text)
    for m in _SHORT.finditer(stripped):
        found.append((10**9 + m.start(), (DEFAULT_OWNER, m.group(1), int(m.group(2)))))
    out: list[tuple[str, str, int]] = []
    for _, t in sorted(found, key=lambda x: x[0]):
        if t not in out:
            out.append(t)
    return out


def open_findings(rec: dict) -> list[dict]:
    return [f for f in rec.get("findings") or []
            if f.get("status", "open") in review_record.OPEN]


def classify(pr: dict, rec: dict | None, me: str) -> str:
    """The group for one PR. `pr` holds the live state (head, state, my_decision)."""
    if pr["state"] != "open":
        return "closed"
    if pr.get("my_decision") == "APPROVED":
        return "approved"
    if not review_record.covers(rec, pr["head"]):
        return "reviewing"
    c = review_record.counts(open_findings(rec)) if rec.get("findings") is not None else rec["counts"]
    if c["blocking"]:
        return "changes"
    if c["suggestion"] or c["decision"]:
        return "discuss"
    return "nits" if c["nit"] else "clean"


def count_words(c: dict) -> str:
    parts = [f"{c[k]} {k}{'s' if k != 'blocking' and c[k] != 1 else ''}"
             for k in ("blocking", "suggestion", "decision") if c.get(k)]
    if c.get("nit"):
        parts.append(f"{c['nit']} nit{'s' if c['nit'] != 1 else ''}")
    return ", ".join(parts) or "clean"


def _short_path(path: str | None, line) -> str:
    if not path:
        return ""
    parts = path.split("/")
    short = "/".join(parts[-3:]) if len(parts) > 3 else path
    return f"{short}:{line}" if line else short


def finding_line(f: dict, limit: int = 220) -> str:
    """One finding as the reviewer wrote it: mark, place, kind, first sentence."""
    summary = (f.get("summary") or "").strip()
    kind = ""
    m = _KIND.match(summary)
    if m:
        kind, summary = m.group(1), summary[m.end():]
    first = re.split(r"(?<=[.!?])\s", summary, maxsplit=1)[0]
    if len(first) > limit:
        first = first[: limit - 1].rstrip() + "…"
    mark = review_record.PLAIN.get(f.get("severity") or "", "•")
    bits = [b for b in (_short_path(f.get("path"), f.get("line")), kind, first) if b]
    return f"  {mark} " + " · ".join(bits)


def ticket_of(pr: dict, rec: dict | None) -> str:
    if rec and rec.get("key"):
        return rec["key"]
    m = _KEY.search(pr.get("title") or "")
    return m.group(1) if m else ""


def clean_title(title: str) -> str:
    """The PR title without its ticket keys, or whole when there's nothing else in it."""
    return priority.title_without_keys(title) or title


def format_report(rows: list[dict]) -> str:
    """rows: {group, pr, rec, page, note}. Plain text that reads the same raw or as
    markdown: a link sits on its own line under 🔗."""
    out: list[str] = []
    for group, heading in GROUPS:
        members = [r for r in rows if r["group"] == group]
        if not members:
            continue
        out.append(f"{heading} ({len(members)})")
        out.append("")
        for r in members:
            pr, rec = r["pr"], r["rec"]
            head = " · ".join(b for b in (ticket_of(pr, rec), f"{pr['repo']}#{pr['number']}",
                                          clean_title(pr.get("title") or "")) if b)
            if r.get("note"):
                head += f" · {r['note']}"
            out.append(head)
            if group in DRAFTED:
                out.extend(finding_line(f) for f in sorted(
                    open_findings(rec), key=lambda f: ORDER.get(f.get("severity"), 9)))
            link = r.get("page") or pr["url"]
            out.append("🔗")
            out.append(link)
            out.append("")
    return "\n".join(out).rstrip() + "\n"


# --- I/O ---------------------------------------------------------------------

def _gh_json(path: str, *flags: str) -> object:
    out = subprocess.run(["gh", "api", path, *flags], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def my_decision(reviews: list[dict], me: str) -> str | None:
    """Your latest APPROVED / CHANGES_REQUESTED / DISMISSED review, as GitHub states it."""
    last = None
    for r in reviews:
        if (r.get("user") or {}).get("login", "").lower() == me.lower() and \
                r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            last = r["state"]
    return last


def fetch_pr(owner: str, repo: str, number: int, me: str) -> dict:
    p = _gh_json(f"repos/{owner}/{repo}/pulls/{number}")
    reviews = _gh_json(f"repos/{owner}/{repo}/pulls/{number}/reviews?per_page=100", "--paginate") if me else []
    state = "merged" if p.get("merged") else p["state"]
    return {"owner": owner, "repo": repo, "number": number, "url": p["html_url"],
            "title": p.get("title") or "", "head": p["head"]["sha"], "state": state,
            "author": (p.get("user") or {}).get("login", ""),
            "my_decision": my_decision(reviews, me)}


def is_running(repo: str, number: int) -> bool:
    key = review_record.key_of(repo, number)
    return auto_draft.manual_running(key) or auto_draft.running(auto_draft.load_job(key))


def start_review(repo: str, number: int) -> None:
    subprocess.run([str(MENUBAR), "--review", review_record.key_of(repo, number)], check=True)


def draft_page(rec: dict) -> str | None:
    path = rec.get("story") or rec.get("draft")
    if not path or not Path(path).is_file():
        return None
    try:
        from review import view_draft
        return view_draft.render(Path(path)).as_uri()
    except Exception:  # noqa: BLE001 — the raw markdown still links somewhere useful
        return Path(path).as_uri()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sort a pasted batch of PRs by their review drafts.")
    ap.add_argument("targets", nargs="*", help="PR URLs or repo#n; read from stdin when none")
    ap.add_argument("--no-start", action="store_true",
                    help="start no review for a missing or out-of-date draft")
    args = ap.parse_args(argv)

    text = " ".join(args.targets) if args.targets else sys.stdin.read()
    targets = parse_targets(text)
    if not targets:
        print("No GitHub PR links found.", file=sys.stderr)
        return 2

    cfg = settings.load()
    me = cfg.get("me") or ""
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [(t, pool.submit(fetch_pr, *t, me)) for t in targets]
    rows: list[dict] = []
    for (owner, repo, number), fut in futures:
        try:
            pr = fut.result()
        except Exception as e:  # noqa: BLE001 — one bad link mustn't sink the batch
            print(f"{owner}/{repo}#{number}: could not read the PR ({e})", file=sys.stderr)
            continue
        rec = review_record.load(repo, number)
        group = classify(pr, rec, me)
        note = ""
        if group in DRAFTED:
            note = count_words(review_record.counts(open_findings(rec)))
        elif group == "reviewing":
            stale = bool(rec and rec.get("head"))
            if is_running(repo, number):
                note = "review already running"
            elif args.no_start:
                note = "draft out of date, not started" if stale else "no draft, not started"
            else:
                start_review(repo, number)
                note = ("draft was out of date: review started" if stale
                        else "no draft: review started") + " (15–25 min)"
        elif group == "approved":
            note = "your approval stands"
        elif group == "closed":
            note = pr["state"]
        if pr.get("my_decision") == "CHANGES_REQUESTED" and group != "closed":
            note += (" · " if note else "") + "you requested changes"
        page = draft_page(rec) if rec and group not in ("reviewing", "closed") else None
        rows.append({"group": group, "pr": pr, "rec": rec, "page": page, "note": note})

    sys.stdout.write(format_report(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())

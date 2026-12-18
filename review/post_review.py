"""Post a coworker review from its draft page: the findings you tick, as inline comments.

A review draft (JoshWorkspace/code_reviews/<KEY>-<repo>.md) is written for you, not for
the author: evidence, "Fix:" lines, notes on what was checked. Posting it takes two steps,
both started from the draft's page (review/view_draft.py):

  prepare   one headless Claude run (`[models] followup`) rewrites every finding as the
            inline comment the author would read, following ~/avetta/.claude/review/
            after-review.md (address the author, no meta, a leading label word per finding,
            a concrete fix). Saved beside the draft as <draft>.comments.json, tied to the
            draft's hash and the head it reviewed. Nothing posts.
  post      the page shows each prepared comment's exact text with a checkbox and a
            verdict (Comment / Request changes / Approve). "Post review" posts one batched
            review of exactly the ticked comments on the head the draft reviewed, and
            refuses when the comments file changed since the page was rendered (`sha`),
            the PR moved on, or it isn't open. A comment whose line GitHub can't anchor
            (outside the diff) goes into the review body under its `file:line`.

A self-review (your own PR) never gets either step.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import notify  # noqa: E402
import settings  # noqa: E402
from review import record as rec_mod  # noqa: E402

FOOTER = "Drafted with Claude 🤖"
EVENTS = ("COMMENT", "REQUEST_CHANGES", "APPROVE")
_HEADER = re.compile(r"·\s*(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)#(?P<number>\d+)\s*·.*?head\s+(?P<head>[0-9a-f]{7,40})")


class PostError(Exception):
    pass


def comments_path(draft: Path) -> Path:
    return draft.with_name(draft.stem + ".comments.json")


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def pr_of(draft: Path) -> dict | None:
    """{owner, repo, number, head} from the draft's `## …` header line, or None."""
    for line in draft.read_text(errors="replace").splitlines():
        if line.startswith("## "):
            m = _HEADER.search(line)
            if m:
                return {"owner": m["owner"], "repo": m["repo"], "number": int(m["number"]),
                        "head": m["head"]}
    return None


def load_comments(draft: Path) -> dict | None:
    path = comments_path(draft)
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def read_current(draft: Path) -> tuple[str, dict | None]:
    """(the comments file's text, its data) when it was prepared from this exact draft
    text; ("", None) otherwise. One read, so what a page shows and the hash it signs
    are of the same bytes."""
    try:
        raw = comments_path(draft).read_text()
        data = json.loads(raw)
    except (OSError, ValueError):
        return "", None
    if data.get("draft_sha") == text_sha(draft.read_text(errors="replace")):
        return raw, data
    return "", None


def current(draft: Path) -> dict | None:
    """The prepared comments when they were made from this exact draft text."""
    return read_current(draft)[1]


def self_review(draft: Path, cfg: dict) -> bool:
    """True unless the draft's PR is known to be someone else's: a missing record or
    an empty author counts as yours, so nothing posts on a guess."""
    pr = pr_of(draft)
    rec = rec_mod.load(pr["repo"], pr["number"]) if pr else None
    author = (rec or {}).get("author") or ""
    return not author or author == cfg.get("me")


def refusal(draft: Path, cfg: dict) -> str:
    """Why this draft can't be posted from its page at all; "" when it can."""
    pr = pr_of(draft)
    if not pr:
        return "the draft has no `## … owner/repo#n · … head <sha>` line"
    heads = [ln for ln in draft.read_text(errors="replace").splitlines()
             if ln.startswith("## ") and _HEADER.search(ln)]
    if len(heads) > 1:
        return "a story draft covers several PRs; post from each PR's own draft"
    if cfg.get("org") and pr["owner"] != cfg["org"]:
        return f"the draft names {pr['owner']}, not {cfg['org']}"
    if self_review(draft, cfg):
        return "this is your own PR (or its author is unknown): a self-review is never posted"
    return ""


PROMPT = """You turn a code-review draft into the inline comments the PR's author will read.

The draft below was written for the reviewer (@{me}), not for the author (@{author}). Write
one comment for EACH finding in this list, using its number as "n". The comment is posted on
the file and line shown, so it must be about that finding and no other:
{listing}

Rules:
- Address the author directly, plain English, at most 5 sentences. Lead with what's wrong,
  then the concrete fix. Keep code spans and file:line references accurate.
- Strip reviewer-facing meta: no "I verified", "as you asked", evidence logs, cost or verifier
  notes, mentions of the draft or of Claude, and no "**Bug** ·"-style type label at the start
  of a finding.
- Every comment starts with the label word for its finding's severity, no emoji:
  "Blocking: " (blocking), "Suggestion: " (suggestion), "Nit: " (nit). A decision
  starts with "Product question: " when it asks how the feature should behave, or
  "Code question: " when it asks why the author wrote the code this way; say what needs
  deciding and the options.
- A finding about a problem the PR didn't introduce (the draft says "pre-existing") puts
  "(pre-existing)" after the label word ("Suggestion (pre-existing): "), then one clause on
  why it's raised on this PR. A blocking one says how the PR makes it worse; any other says
  a follow-up ticket is fine.
- Never ask the author to confirm something; state the finding.
- Never a bare acceptance-criteria label: write "AC-02 (what it says)".
- When the draft's "Decisions for you" already proposes a finding's comment text, use that
  text, without its footer.
- Don't relay other reviewers' points or approval counts.
- Don't add a signature or footer.

Also write "summary": one or two sentences for the review body, addressed to the author,
saying what the review found overall (no counts of severities, no meta). When the draft
proposes a review body, use it, without its footer. Leave out any sentence about merge or
deploy order (what has to land or deploy first) or about the PR description: neither is ever
posted. A finding about order in the draft's Issues is a real finding and stays.

Output ONLY a JSON object, no prose, no code fences:
{{"summary": "...", "comments": [{{"n": 1, "body": "..."}}, ...]}}

The draft ({repo}#{number}):
---
{draft}
---
"""


def _claude(prompt: str, cfg: dict, timeout: int = 600) -> str:
    from review import review_pr
    model = (cfg.get("models") or {}).get("followup") or "sonnet"
    argv = ["claude", "-p", "--model", model, "--output-format", "json",
            "--permission-mode", "dontAsk", "--disallowedTools", "Bash", "Write", "Edit",
            "NotebookEdit", "WebFetch", "WebSearch", "Agent"]
    try:
        proc = subprocess.run(argv, input=prompt, capture_output=True, text=True,
                              cwd=settings.workspace(cfg), env=review_pr._env(), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PostError(f"preparing the comments timed out after {timeout // 60} min")
    try:
        envelope = json.loads(proc.stdout or "{}")
    except ValueError:
        raise PostError(f"Claude returned no JSON (exit {proc.returncode})")
    if envelope.get("is_error") or not envelope.get("result"):
        raise PostError(f"Claude failed: {str(envelope.get('result') or proc.stderr)[:200]}")
    return envelope["result"]


def parse_comments(text: str, findings: list[dict]) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise PostError("no JSON object in Claude's answer")
    data = json.loads(text[start:end + 1])
    by_n = {int(c["n"]): str(c.get("body") or "").strip() for c in data.get("comments") or []
            if isinstance(c, dict) and str(c.get("n", "")).isdigit()}
    out = []
    for f in findings:
        body = by_n.get(int(f["n"]))
        if body:
            out.append({"n": f["n"], "severity": f.get("severity") or "", "path": f.get("path"),
                        "line": f.get("line"), "body": body})
    if not out:
        raise PostError("Claude wrote no comments for the draft's findings")
    return {"summary": str(data.get("summary") or "").strip(), "comments": out}


def prepare(draft: Path, cfg: dict | None = None, claude=None) -> dict:
    """Write <draft>.comments.json for this draft's text and return it."""
    cfg = cfg or settings.load()
    why = refusal(draft, cfg)
    if why:
        raise PostError(why)
    pr = pr_of(draft)
    old = load_comments(draft) or {}
    if old.get("posted_url") and old.get("head") == pr["head"]:
        raise PostError(f"a review from this draft already went out: {old['posted_url']}")
    text = draft.read_text(errors="replace")
    rec = rec_mod.load(pr["repo"], pr["number"]) or {}
    # The draft's own numbering: the record's findings can be numbered from another
    # version of the draft, and a comment must land on the line its text is about.
    findings = rec_mod.parse_findings(text)
    if not findings:
        raise PostError("the draft has no numbered findings to post")
    listing = "\n".join(
        f"{f['n']}. {f['severity']} · {f['path'] or 'no file'}"
        + (f":{f['line']}" if f.get("line") else "") + f" · {f['summary'][:120]}"
        for f in findings)
    prompt = PROMPT.format(me=cfg.get("me") or "me", author=rec.get("author") or "the author",
                           repo=pr["repo"], number=pr["number"], draft=text[:60000],
                           listing=listing)
    parsed = parse_comments((claude or _claude)(prompt, cfg), findings)
    data = {"draft_sha": text_sha(text), **pr, "generated_at": int(time.time()), **parsed}
    path = comments_path(draft)
    path.write_text(json.dumps(data, indent=2) + "\n")
    return data


def with_footer(body: str) -> str:
    body = body.strip()
    return body if body.endswith(FOOTER) else f"{body}\n\n{FOOTER}"


def anchorable(patches: dict[str, str]) -> dict[str, set[int]]:
    """Path -> the new-side line numbers a review comment can sit on, from each file's
    unified-diff patch (added and context lines inside a hunk)."""
    out: dict[str, set[int]] = {}
    for path, patch in patches.items():
        lines, n = set(), None
        for row in (patch or "").splitlines():
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
            if m:
                n = int(m.group(1))
                continue
            if n is None:
                continue
            if row.startswith("+") or row.startswith(" "):
                lines.add(n)
                n += 1
            elif row.startswith("-") or row.startswith("\\"):
                continue
        out[path] = lines
    return out


def _gh_json(args: list[str], lines: bool = False):
    """gh's JSON output; with `lines`, one JSON value per output line (what `--paginate`
    with a per-item `--jq` prints), as a list."""
    from review import review_pr
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, env=review_pr._env())
    if proc.returncode != 0:
        raise PostError(f"gh {' '.join(args[:2])} failed: {proc.stderr.strip()[:200]}")
    if lines:
        return [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(proc.stdout or "null")


def resolve_path(path: str | None, lines: dict[str, set[int]]) -> str | None:
    """`path` as the PR's diff names it: as given, or the one changed file it's the bare
    name or tail of (drafts sometimes cite `Foo.scala` for `src/.../Foo.scala`)."""
    if not path or path in lines:
        return path
    tails = [k for k in lines if k.endswith("/" + path.lstrip("/"))]
    return tails[0] if len(tails) == 1 else path


def payload(data: dict, picks: list[int], event: str, lines: dict[str, set[int]]) -> dict:
    """The review's JSON for GitHub: ticked comments inline where their line is in the
    diff, the rest in the body under their `file:line`."""
    chosen = [c for c in data["comments"] if c["n"] in picks]
    inline, loose = [], []
    for c in chosen:
        path = resolve_path(c.get("path"), lines)
        if path and c.get("line") and int(c["line"]) in lines.get(path, set()):
            inline.append({"path": path, "line": int(c["line"]), "side": "RIGHT",
                           "body": with_footer(c["body"])})
        else:
            where = f"`{c['path']}:{c['line']}`" if c.get("path") and c.get("line") else (
                f"`{c['path']}`" if c.get("path") else "")
            loose.append(f"**{where}**: {c['body']}" if where else c["body"])
    parts = [data.get("summary") or ""] + loose
    body = with_footer("\n\n".join(p for p in parts if p)) if any(parts) else FOOTER
    return {"commit_id": data["head"], "event": event, "body": body, "comments": inline}


def post(draft: Path, picks: list[int], event: str, expect_sha: str, cfg: dict | None = None,
         gh=None, run=subprocess.run) -> int:
    """Post the ticked comments as one review. Every check runs before anything posts,
    under the draft's post lock, so a double click posts once."""
    from watcher import followup
    with followup.post_lock(f"review-{draft.stem}"):
        try:
            return _post(draft, picks, event, expect_sha, cfg or settings.load(),
                         gh or _gh_json, run)
        except Exception as exc:  # noqa: BLE001 — every failure gets a banner
            notify.banner("⚠️ Review not posted", draft.stem, str(exc)[:200], run=run)
            return 1


def _post(draft: Path, picks: list[int], event: str, expect_sha: str, cfg: dict, gh,
          run) -> int:
    title = "⚠️ Review not posted"
    try:
        if event not in EVENTS:
            raise PostError(f"unknown verdict {event}")
        path = comments_path(draft)
        raw = path.read_text() if path.exists() else ""
        if not raw or text_sha(raw) != expect_sha:
            raise PostError("the prepared comments changed after the page opened; reopen it")
        data = json.loads(raw)
        if data.get("posted_url"):
            raise PostError(f"already posted: {data['posted_url']}")
        why = refusal(draft, cfg)
        if why:
            raise PostError(why)
        if not picks and event != "APPROVE":
            raise PostError("no comments ticked")
        unknown = set(picks) - {c["n"] for c in data["comments"]}
        if unknown:
            raise PostError(f"no prepared comment {sorted(unknown)}")
        repo = f"{data['owner']}/{data['repo']}"
        live = gh(["pr", "view", str(data["number"]), "--repo", repo, "--json",
                   "state,headRefOid,author"])
        if not (live.get("author") or {}).get("login") or \
                live["author"]["login"] == cfg.get("me"):
            raise PostError("this is your own PR (or GitHub didn't say whose): never posted")
        if live.get("state") != "OPEN":
            raise PostError(f"the PR is {live.get('state', 'unreadable').lower()}")
        if not live.get("headRefOid", "").startswith(data["head"]) and \
                not data["head"].startswith(live.get("headRefOid", "") or "-"):
            raise PostError(f"the PR moved to {live.get('headRefOid', '')[:7]} after the draft's "
                            f"findings were written at {data['head'][:7]} (an update review "
                            "doesn't change that); prepare again from a fresh full review")
        data["head"] = live["headRefOid"]
        files = gh(["api", "--paginate", f"repos/{repo}/pulls/{data['number']}/files",
                    "--jq", ".[] | {filename, patch}"], lines=True)
        lines = anchorable({f["filename"]: f.get("patch") or "" for f in files or []})
        body = payload(data, picks, event, lines)
    except PostError as exc:
        notify.banner(title, draft.stem, str(exc)[:200], run=run)
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    out = path.with_name(path.stem + ".payload.json")
    out.write_text(json.dumps(body, indent=2))
    from review import review_pr
    proc = run(["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{data['number']}/reviews",
                "--input", str(out), "--jq", ".html_url"], capture_output=True, text=True,
               env=review_pr._env())
    if proc.returncode != 0:
        notify.banner(title, draft.stem, proc.stderr.strip()[:200], run=run)
        return 1
    url = proc.stdout.strip()
    data.update(posted_url=url, posted_at=int(time.time()), posted_picks=picks,
                posted_event=event)
    path.write_text(json.dumps(data, indent=2) + "\n")
    notify.banner("✅ Review posted", draft.stem, url, href=url, run=run)
    return 0

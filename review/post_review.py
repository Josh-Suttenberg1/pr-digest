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

A draft with nothing open to post (`plain_head`) skips both steps: its page's Approve
button posts a plain approval, with no body and no comments (`approve_plain`), on the head
the PR's record says the draft is current for.

Numbering and links. Each posted comment leads with "Comment N · <label>:", N counting on
from the highest number already on your earlier comments on the PR, so a reviewer can say
"comment 3" across rounds. A prepared comment refers to another finding with a
`{{comment:<draft n>}}` placeholder; posting turns it into "comment N", then edits the
posted comments once GitHub has given them URLs so every reference links to its comment.
A plain "comment N" that names one of your earlier comments is linked the same way.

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
# A prepared comment's reference to another finding, by the draft's finding number.
REF = re.compile(r"\{\{\s*comment\s*:\s*(\d+)\s*\}\}", re.I)
# A comment's own number, at the start of a line of one of your comments.
_OWN_NUMBER = re.compile(r"(?im)^[\s*_\[(]*comment\s*#?(\d+)\b")
# A plain "comment 3" in running text that isn't already a link.
_PLAIN_REF = re.compile(r"(?<![\[\w])([Cc]omment\s+#?(\d+))\b(?!\]\()")
# The label a prepared comment leads with, and any "(pre-existing)" qualifier.
_LEAD_LABEL = re.compile(
    r"^\s*\**\s*(blocking|suggestion|nit|product question|code question)"
    r"((?:\s*\([^)\n]{1,40}\))?)\s*:\s*\**\s*", re.I)
EVENTS = ("COMMENT", "REQUEST_CHANGES", "APPROVE")
_HEADER = re.compile(r"·\s*(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)#(?P<number>\d+)\s*·.*?head\s+(?P<head>[0-9a-f]{7,40})")


class PostError(Exception):
    pass


# Why the latest post in this process failed, for the page's Approve button
# (review/page_server.py) to show.
last_error = ""


def _failed(title: str, draft: Path, why, run) -> None:
    global last_error
    last_error = str(why)[:200]
    notify.banner(title, draft.stem, last_error, run=run)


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


def plain_head(draft: Path, cfg: dict) -> str:
    """The head a plain approval of this draft's PR goes on: the one its record says the
    draft is current for. "" when the draft can't be posted from its page, a finding is
    still open, or its decisions propose more than the verdict (a comment that isn't a
    numbered finding would be dropped without a word)."""
    if refusal(draft, cfg):
        return ""
    pr = pr_of(draft)
    rec = rec_mod.load(pr["repo"], pr["number"]) or {}
    if any(f.get("status", "open") in rec_mod.OPEN for f in rec.get("findings") or []):
        return ""
    text = draft.read_text(errors="replace")
    if rec_mod.UPDATE_START not in text:
        from review import brief
        if rec_mod.parse_findings(text):
            return ""
        decisions = brief.sections(text).get("Decisions for you") or ""
        if len(re.findall(r"(?m)^(?:\d+\.|[-*]) ", re.sub(r"(?ms)^---$.*?^---$", "", decisions))) > 1:
            return ""
    head = rec.get("head") or ""
    return head if re.fullmatch(r"[0-9a-f]{40}", head) else ""


def approve_plain(draft: Path, head: str, expect_sha: str, cfg: dict | None = None,
                  gh=None, run=subprocess.run) -> int:
    """Post an approval with no body and no comments on `head`, under the draft's post
    lock. Refuses when the draft changed since the page showed it (`expect_sha`, the hash
    of its text), when it no longer qualifies (`plain_head`), and for everything `_post`
    refuses."""
    from watcher import followup
    cfg = cfg or settings.load()
    with followup.post_lock(f"review-{draft.stem}"):
        try:
            text = draft.read_text(errors="replace")
            if text_sha(text) != expect_sha or plain_head(draft, cfg) != head:
                raise PostError("the draft changed after the page opened; reopen it")
            old = load_comments(draft) or {}
            if old.get("posted_url") and old.get("head") == head:
                raise PostError(f"already posted: {old['posted_url']}")
            data = {"draft_sha": expect_sha, **pr_of(draft), "head": head,
                    "generated_at": int(time.time()), "summary": "", "comments": []}
            raw = json.dumps(data, indent=2) + "\n"
            path = comments_path(draft)
            before = path.read_text() if path.exists() else None
            path.write_text(raw)
            rc = 1
            try:
                rc = _post(draft, [], "APPROVE", text_sha(raw), cfg, gh or _gh_json, run)
            finally:
                if rc != 0 and before is None:
                    path.unlink()
                elif rc != 0:
                    path.write_text(before)
            return rc
        except Exception as exc:  # noqa: BLE001 — every failure gets a banner
            _failed("⚠️ Not approved", draft, exc, run)
            return 1


def approve_with_comments(draft: Path, expect_sha: str, cfg: dict | None = None,
                          claude=None, gh=None, run=subprocess.run) -> int:
    """One click: write the draft's comments if they aren't written yet, then approve with
    all of them. Refuses when the draft changed since the page showed it (`expect_sha`,
    the hash of its text) and for everything `prepare` and `post` refuse."""
    from watcher import followup
    cfg = cfg or settings.load()
    # Its own lock: `post` takes the review lock, and a second click has to wait out the
    # writing too, or it would write and post a second set.
    with followup.post_lock(f"approve-{draft.stem}"):
        try:
            if text_sha(draft.read_text(errors="replace")) != expect_sha:
                raise PostError("the draft changed after the page opened; reopen it")
            if not current(draft):
                notify.banner("✍️ Approving", draft.stem,
                              "Writing the comments first, about a minute.", run=run)
                prepare(draft, cfg, claude)
            raw, data = read_current(draft)
            if not data:
                raise PostError("the draft changed while its comments were being written")
        except Exception as exc:  # noqa: BLE001 — every failure gets a banner
            _failed("⚠️ Not approved", draft, exc, run)
            return 1
        return post(draft, [c["n"] for c in data["comments"]], "APPROVE", text_sha(raw), cfg,
                    gh, run)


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
- When a comment refers to another finding in the list, write {{{{comment:N}}}} with that
  finding's number, e.g. "the same fix as {{{{comment:2}}}}". Never write "comment N", "see
  above" or "as I said" without the placeholder: posting numbers the comments and turns
  each placeholder into a link. Don't number the comments yourself.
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


def earlier(mine: list[dict]) -> dict[int, str]:
    """Comment number -> URL, from your comments already on the PR (`{body, html_url}`
    for inline comments and review bodies). An inline comment's number is the one it
    leads with; a review body can hold several, one per line."""
    out: dict[int, str] = {}
    for c in mine:
        body, url = c.get("body") or "", c.get("html_url") or ""
        found = _OWN_NUMBER.findall(body)
        if "#discussion_r" in url:
            found = found[:1] if _OWN_NUMBER.match(body) else []
        for k in found:
            out.setdefault(int(k), url)
    return out


def numbering(chosen: list[int], start: int) -> dict[int, int]:
    """Draft finding number -> posted comment number, in draft order from `start`."""
    return {n: start + i for i, n in enumerate(sorted(chosen))}


def render(body: str, num: dict[int, int], urls: dict[int, str]) -> str:
    """`body` with its references resolved: a placeholder becomes "comment N", linked
    when N's URL is known; a plain "comment N" naming a known comment is linked."""
    def plain(m):
        url = urls.get(int(m.group(2)))
        return f"[{m.group(1)}]({url})" if url else m.group(0)

    def placeholder(m):
        k = num.get(int(m.group(1)))
        if k is None:
            return "a related point"
        return f"[comment {k}]({urls[k]})" if k in urls else f"comment {k}"
    return REF.sub(placeholder, _PLAIN_REF.sub(plain, body))


def headed(body: str, k: int, where: str = "") -> str:
    """`body` led by "**Comment k · <label>:**", and its `where` after that when the
    comment goes in the review body."""
    m = _LEAD_LABEL.match(body)
    label = ""
    if m:
        word = " ".join(w.capitalize() if i == 0 else w.lower()
                        for i, w in enumerate(m.group(1).split()))
        label = f" · {word}{m.group(2)}"
        body = body[m.end():]
    head = f"**Comment {k}{label}:**"
    return f"{head} {where} {body}" if where else f"{head} {body}"


def shown(body: str) -> str:
    """A prepared comment as the draft page shows it: placeholders by draft number."""
    return REF.sub(lambda m: f"comment [#{m.group(1)}]", body)


def payload(data: dict, picks: list[int], event: str, lines: dict[str, set[int]],
            start: int = 1, urls: dict[int, str] | None = None) -> dict:
    """The review's JSON for GitHub: ticked comments inline where their line is in the
    diff, the rest in the body under their `file:line`, each numbered from `start`
    with its references resolved against `urls`."""
    urls = urls or {}
    chosen = sorted((c for c in data["comments"] if c["n"] in picks), key=lambda c: c["n"])
    num = numbering([c["n"] for c in chosen], start)
    inline, loose = [], []
    for c in chosen:
        text = render(c["body"], num, urls)
        path = resolve_path(c.get("path"), lines)
        if path and c.get("line") and int(c["line"]) in lines.get(path, set()):
            inline.append({"path": path, "line": int(c["line"]), "side": "RIGHT",
                           "body": with_footer(headed(text, num[c["n"]]))})
        else:
            where = f"`{c['path']}:{c['line']}`" if c.get("path") and c.get("line") else (
                f"`{c['path']}`" if c.get("path") else "")
            loose.append(headed(text, num[c["n"]], f"({where})" if where else ""))
    parts = [render(data.get("summary") or "", num, urls)] + loose
    body = with_footer("\n\n".join(p for p in parts if p)) if any(parts) else ""
    if not body and (chosen or event != "APPROVE"):   # only a plain approval has no body
        body = FOOTER
    return {"commit_id": data["head"], "event": event, "body": body, "comments": inline}


def link_posted(repo: str, number: int, review_url: str, data: dict, picks: list[int],
                event: str, lines: dict[str, set[int]], start: int, old: dict[int, str],
                sent: dict, gh, run) -> list[str]:
    """Edit the review just posted so each reference to one of its own comments links
    to it. Returns what failed, for a banner; the review itself already went out."""
    m = re.search(r"pullrequestreview-(\d+)", review_url)
    if not m:
        return ["the review's id isn't in its URL"]
    rid = m.group(1)
    posted = gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews/{rid}/comments",
                 "--jq", ".[] | {id, body, html_url}"], lines=True) or []
    urls = dict(old)
    by_k = {}
    for c in posted:
        hit = _OWN_NUMBER.match(c.get("body") or "")
        if hit:
            urls[int(hit.group(1))] = c["html_url"]
            by_k[int(hit.group(1))] = c
    for k in _OWN_NUMBER.findall(sent["body"]):
        urls.setdefault(int(k), review_url)
    again = payload(data, picks, event, lines, start, urls)
    from review import review_pr
    env = review_pr._env()
    failed = []
    for c in again["comments"]:
        hit = _OWN_NUMBER.match(c["body"])
        live = by_k.get(int(hit.group(1))) if hit else None
        if live and live.get("body") != c["body"]:
            proc = run(["gh", "api", "-X", "PATCH", f"repos/{repo}/pulls/comments/{live['id']}",
                        "-f", f"body={c['body']}"], capture_output=True, text=True, env=env)
            if proc.returncode != 0:
                failed.append(f"comment {hit.group(1)}")
    if again["body"] != sent["body"]:
        proc = run(["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{number}/reviews/{rid}",
                    "-f", f"body={again['body']}"], capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            failed.append("the review body")
    return failed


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
            _failed("⚠️ Review not posted", draft, exc, run)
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
        me = cfg.get("me") or ""
        mine = []
        for what in ("comments", "reviews"):
            mine += gh(["api", "--paginate", f"repos/{repo}/pulls/{data['number']}/{what}",
                        "--jq", f'.[] | select(.user.login == "{me}") | {{body, html_url}}'],
                       lines=True) or []
        old = earlier(mine)
        start = max(old, default=0) + 1
        body = payload(data, picks, event, lines, start, old)
    except PostError as exc:
        _failed(title, draft, exc, run)
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    out = path.with_name(path.stem + ".payload.json")
    out.write_text(json.dumps(body, indent=2))
    from review import review_pr
    proc = run(["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{data['number']}/reviews",
                "--input", str(out), "--jq", ".html_url"], capture_output=True, text=True,
               env=review_pr._env())
    if proc.returncode != 0:
        _failed(title, draft, proc.stderr.strip(), run)
        return 1
    url = proc.stdout.strip()
    data.update(posted_url=url, posted_at=int(time.time()), posted_picks=picks,
                posted_event=event, posted_numbers=numbering(picks, start))
    path.write_text(json.dumps(data, indent=2) + "\n")
    linked = [c for c in data["comments"] if c["n"] in picks
              and (REF.search(c["body"]) or _PLAIN_REF.search(c["body"]))]
    if linked or REF.search(data.get("summary") or ""):
        try:
            failed = link_posted(repo, data["number"], url, data, picks, event, lines, start,
                                 old, body, gh, run)
        except Exception as exc:  # noqa: BLE001 — the review is out; say what's missing
            failed = [str(exc)[:120]]
        if failed:
            notify.banner("⚠️ Review posted, links missing", draft.stem,
                          "Not linked: " + ", ".join(failed), href=url, run=run)
            return 0
    notify.banner("✅ Approved" if event == "APPROVE" else "✅ Review posted", draft.stem, url, href=url, run=run)
    return 0

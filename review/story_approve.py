"""One button on a story rollup's page that approves every PR in the story.

The rollup (review/story_rollup.py) shows each PR's proposed review. `parts` adds a panel
with the exact text each PR would get, a checkbox per comment, and one "Approve" button.
The button sends each PR's own signed link (view_draft: `post-review`, or `approve-draft`
for a plain approval) to review/page_server.py, one PR after another, so every approval
goes through the same checks as one from the PR's own page and one PR's refusal doesn't
stop the others. A click after a partial failure sends only what's left.

The text comes from the draft itself: the review body and the comments under "Decisions
for you" (`proposed`), saved as the draft's prepared comments (review/post_review.py) with
no Claude run. A draft whose proposed text can't be matched to its findings one to one has
to have its comments prepared on its own page first.

The button is offered only when every PR can be approved: each draft's verdict is approve,
none has an open blocking finding, none is still being drafted, and the contract check
didn't find that the PRs disagree. Otherwise the panel says what's in the way.
"""

from __future__ import annotations

import html
import json
import re
import time
from pathlib import Path

import settings
from review import brief, post_review, story_rollup
from review import record as rec_mod

_RULE = re.compile(r"^\s*---\s*$", re.M)
# "**Comment 2 · Nit (docs):** …": posting numbers the comments itself.
_NUMBERED = re.compile(r"^\**comment\s+#?\d+\s*(?:·\s*([^:*\n]+?))?\s*:\s*\**\s*", re.I)
# A verdict that names approval without proposing it.
_HOLDS = re.compile(r"request changes|(?:n't|\b(?:not|hold(?:ing)?(?: off)?(?: on)?|before|until|instead of))"
                    r" (?:yet )?approv")
_ANCHOR = re.compile(r"\b(?:goes on|anchor(?:ed)?(?: it)? (?:on|at)) line (\d+)", re.I)


def _blocks(decision: str) -> tuple[str, list[str]]:
    """(a decision's own words, the texts it proposes between `---` rules, no footer)."""
    pieces = _RULE.split(decision)
    texts = [t.strip().removesuffix(post_review.FOOTER).strip() for t in pieces[1::2]]
    return "\n".join(pieces[::2]), [t for t in texts if t]


def _verdict(text: str) -> tuple[str, list[str], list[str]]:
    """(the verdict's words, the review bodies it proposes, the decisions after it)."""
    secs = brief.sections(rec_mod.unnumber_verdict(rec_mod.without_updates(text)))
    decisions = brief.split_decisions(secs.get("Decisions for you") or "")
    if not decisions or not rec_mod.VERDICT_RE.match(decisions[0]):
        return "", [], decisions
    return (*_blocks(decisions[0]), decisions[1:])


def approves(text: str) -> bool:
    words = _verdict(text)[0].lower()
    return "approv" in words and not _HOLDS.search(words)


def proposed(text: str) -> dict | None:
    """{summary, comments} exactly as the draft proposes them, or None when a proposed
    text can't be tied to one finding, or names another comment by a number that posting
    would change."""
    _, bodies, decisions = _verdict(text)
    if len(bodies) > 1:
        return None
    findings = rec_mod.parse_findings(text)
    found = [(prose, texts) for prose, texts in map(_blocks, decisions) if texts]
    comments = []
    for (prose, texts), decision in zip(found, [d for d in decisions if _blocks(d)[1]]):
        about = brief._covers(decision, findings)
        if not about and len(findings) == len(found) == 1:
            about = findings
        if len(texts) != 1 or len(about) != 1:
            return None
        f = about[0]
        body = _NUMBERED.sub(lambda m: f"{m[1]}: " if m[1] else "", texts[0], count=1)
        if post_review._PLAIN_REF.search(body):
            return None
        anchor = _ANCHOR.search(prose)
        comments.append({"n": f["n"], "severity": f["severity"], "path": f["path"],
                         "line": int(anchor[1]) if anchor else f["line"], "body": body})
    if len({c["n"] for c in comments}) != len(comments):
        return None
    return {"summary": bodies[0] if bodies else "",
            "comments": sorted(comments, key=lambda c: c["n"])}


def plan(draft: Path, cfg: dict) -> dict:
    """What approving one PR from the rollup posts: {why} when it can't be, {posted} when
    it already is, else {link, summary, comments}. Saves the draft's proposed text as its
    prepared comments when it has none."""
    from review import view_draft
    try:
        text = draft.read_text(errors="replace")
    except OSError:
        return {"why": "its draft can't be read"}
    why = post_review.refusal(draft, cfg)
    if why:
        return {"why": why}
    pr = post_review.pr_of(draft)
    rec = rec_mod.load(pr["repo"], pr["number"])
    old = post_review.load_comments(draft) or {}
    if old.get("posted_url") and rec_mod.covers(rec, old.get("head") or ""):
        if old.get("posted_event") == "APPROVE":
            return {"posted": old["posted_url"]}
        return {"why": "you already posted a review from this draft that isn't an approval"}
    if any(f["severity"] == "blocking" and f.get("status", "open") in rec_mod.OPEN
           for f in (rec or {}).get("findings") or []):
        return {"why": "it has an open blocking finding"}
    if rec_mod.UPDATE_START in text:
        head = post_review.plain_head(draft, cfg)
        if not head:
            return {"why": "its draft was updated after the first review and something is still open"}
        return {"link": view_draft.approve_draft_url(draft, head, post_review.text_sha(text)),
                "summary": "", "comments": []}
    if not approves(text):
        return {"why": "its draft doesn't propose approving"}
    if not rec_mod.covers(rec, pr["head"]):
        return {"why": "its draft is for an older commit"}
    raw, data = post_review.read_current(draft)
    if not data:
        found = proposed(text)
        if not found:
            return {"why": "its comments have to be prepared on its own page first"}
        data = {"draft_sha": post_review.text_sha(text), **pr,
                "generated_at": int(time.time()), **found}
        raw = json.dumps(data, indent=2) + "\n"
        post_review.comments_path(draft).write_text(raw)
    return {"link": view_draft.post_review_url(draft, post_review.text_sha(raw)) + "&event=APPROVE",
            "summary": data.get("summary") or "", "comments": data["comments"]}


def _count(n: int) -> str:
    return "both PRs" if n == 2 else f"all {n} PRs" if n > 2 else "the PR"


def _section(m: dict, p: dict) -> str:
    name = html.escape(f"{m['pr']} at {m['head'][:7]}")
    if p.get("posted"):
        return (f'<h4>{name}</h4><p><a href="{html.escape(p["posted"])}">✓ Approved</a></p>')
    if p.get("why"):
        return f'<h4>{name}</h4><p class="note">Can\'t be approved from here: {html.escape(p["why"])}.</p>'
    body = (f"<pre>{html.escape(post_review.with_footer(p['summary']))}</pre>" if p["summary"]
            else '<p class="hint">No review body.</p>')
    rows = "".join(
        f'<label class="pick"><input type="checkbox" value="{c["n"]}" checked><div>'
        f'<span class="where">{html.escape(c.get("path") or "")}'
        f'{":" + str(c["line"]) if c.get("line") else ""}</span>'
        f'<pre>{html.escape(post_review.with_footer(post_review.shown(c["body"])))}</pre></div></label>'
        for c in p["comments"])
    return (f'<div class="story-pr" data-link="{html.escape(p["link"])}"><h4>{name}</h4>'
            f'{body}{rows}<p class="note" role="status"></p></div>')


SCRIPT = """<script>
(function () {
  var b = document.getElementById('approve-story'), busy = false, label = b.textContent;
  b.addEventListener('click', async function (e) {
    e.preventDefault();
    if (busy) return;
    busy = true;
    var left = Array.from(document.querySelectorAll('.story-pr:not(.done)')), failed = 0;
    for (var i = 0; i < left.length; i++) {
      var pr = left[i], note = pr.querySelector('.note'), link = pr.dataset.link;
      var boxes = Array.from(pr.querySelectorAll('input'));
      b.textContent = '⏳ Approving ' + (i + 1) + ' of ' + left.length + '…';
      note.textContent = '';
      if (link.indexOf('prdigest://post-review?') === 0) {
        link += '&pick=' + boxes.filter(function (x) { return x.checked; }).map(function (x) { return x.value; }).join(',');
      }
      boxes.forEach(function (x) { x.disabled = true; });
      try {
        var r = await (await fetch('%s', {method: 'POST', body: link})).json();
        if (!r.ok) throw new Error(r.error);
        var done = document.createElement('a');
        done.className = 'btn done';
        done.href = r.url;
        done.target = '_blank';
        done.rel = 'noopener';
        done.textContent = '✓ Approved';
        note.replaceWith(done);
        pr.classList.add('done');
      } catch (err) {
        failed++;
        boxes.forEach(function (x) { x.disabled = false; });
        note.textContent = 'Not approved: ' + (err instanceof TypeError ?
          'no answer from the local helper (review/page_server.py install). Check the PR before retrying.' : err.message);
      }
    }
    if (failed) {
      busy = false;
      b.textContent = '✅ Retry the ' + failed + ' not approved';
      return;
    }
    b.className = 'btn done';
    b.textContent = label.replace('✅ Approve', '✓ Approved');
  });
})();
</script>"""


def parts(path: Path, cfg: dict | None = None, state_dir: Path | None = None) -> tuple[str, str]:
    """(Approve button for the bar, panel) for a rollup page; ("", "") for any other page
    or a story with fewer than two drafted PRs."""
    from review import page_server
    if not story_rollup.is_rollup(path):
        return "", ""
    cfg = cfg or settings.load()
    st = story_rollup.load(path.name[:-len(story_rollup.SUFFIX)], state_dir) or {}
    members = st.get("members") or []
    if len(members) < 2:
        return "", ""
    plans = [plan(Path(m["draft"]), cfg) for m in members]
    left = [p for p in plans if not p.get("posted")]
    res = st.get("result") or {}
    current = story_rollup._covers(st)
    stop = ""
    if res.get("verdict") == story_rollup.DISAGREE and current:
        stop = "The contract check says these PRs disagree, so approve each from its own page."
    elif st.get("drafting"):
        stop = "A PR in this story is still being drafted."
    elif any(p.get("why") for p in left):
        stop = "Not every PR can be approved from here; the reasons are below."
    elif left and not page_server.PLIST.exists():
        stop = "The local helper isn't installed (review/page_server.py install)."
    sections = "".join(_section(m, p) for m, p in zip(members, plans))
    if not left:
        return (f'<span class="btn done">✓ Approved {_count(len(members))}</span>',
                f'<div class="send-box done"><h3>✓ Approved {_count(len(members))}</h3>{sections}</div>')
    if stop:
        return "", (f'<div class="send-box done"><h3>Approve the story</h3>'
                    f'<p class="note">{html.escape(stop)}</p>{sections}</div>')
    what = _count(len(members)) if len(left) == len(members) else f"the {len(left)} left"
    warn = "" if res.get("verdict") == story_rollup.AGREE and current else (
        '<p class="note">No contract check has said these PRs agree at their current commits.</p>')
    if st.get("left_out"):
        names = ", ".join(m["pr"] for m in st["left_out"])
        warn += f'<p class="note">Not included, no draft: {html.escape(names)}.</p>'
    button = (f'<a class="btn send" id="approve-story" href="#" title="Posts the reviews shown '
              f'on this page, one per PR">✅ Approve {what}</a>')
    return button, (
        f'<div class="send-box"><h3>Approve {what} posts exactly this</h3>{warn}'
        '<p class="hint">Untick a comment to leave it out. Posting numbers the comments, and one '
        "whose line isn't in the diff goes in the review body.</p>"
        f'{sections}</div>{SCRIPT % page_server.URL}')


def refresh(draft: Path, cfg: dict | None = None, state_dir: Path | None = None) -> None:
    """Re-render the rollup page of each story `draft` belongs to, so a reload shows what
    has been approved."""
    from review import view_draft
    cfg = cfg or settings.load()
    for key, st in story_rollup.all_states(state_dir).items():
        if any(Path(m.get("draft") or "") == draft for m in st.get("members") or []) \
                and story_rollup.page_path(key, cfg).exists():
            view_draft.render(story_rollup.assemble(key, cfg, state_dir=state_dir))

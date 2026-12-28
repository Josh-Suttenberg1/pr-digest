"""Read a review draft or follow-up report as a web page, and discuss it with Claude.

    .venv/bin/python review/view_draft.py <draft.md>         render + open in the browser
    .venv/bin/python review/view_draft.py --handle-url <url> what the prdigest:// handler runs
    .venv/bin/python review/view_draft.py --approve-draft <draft.md> <head> <sha256>
                                                             the menu's Approve on a clean draft

The draft is rendered locally (Python-Markdown: tables, fenced code, `<details>`
sections, bare links made clickable) into output/drafts-html/<name>.html and opened in
the default browser. Nothing leaves the machine.

The page's "Discuss with Claude" button is a `prdigest://discuss?file=<path>` link.
url-handler/install.sh registers a tiny app for that scheme, and the app runs this
script with --handle-url. Because any web page can open a prdigest:// link, the
handler trusts nothing in the URL except the file path: the path must resolve to an
existing .md file inside one of the draft folders (review.drafts_dir,
watcher.reports_dir), and the prompt the Claude session starts with is built here, not
taken from the URL.

Each drafted reply on a follow-up page (one report, or the combined
`<repo>-<n>-responses.md` a notification opens) gets a box with its exact text and
"Send this reply", a `prdigest://send?job=<id>&sha=<sha256>` link. The page shows the exact text that posts,
and `sha` is that text's hash: the handler posts only a ready job whose reply still
hashes to it (watcher/followup.py `post`), so a link built anywhere else, or a reply
changed after the page was rendered, posts nothing. A reply on your own PR that agrees to
a change gets no Send (`followup.unsendable`): it goes out from a Claude session with the
change.

A follow-up opened from a PR that's ready to approve (`--approve <pr id> <head> <verb>
<repo>`, passed by the menu) gets "Approve" or "Re-approve" and the exact text it posts.
Its link is `prdigest://approve?pr=<id>&head=<sha>&verb=<verb>&sig=<signature>`.

Every link that posts or spends (send, approve, prepare, post-review) carries `sig`, an
HMAC (`sign`) over its action and the exact thing it acts on, keyed by a random secret
in state/page_token. A link copied off one page works only for that page's target;
deleting the secret voids every rendered link. Pages escape all raw HTML a draft holds
except bare <details>/<summary>/<br> (`_escape_html`), since drafts quote coworkers'
comments verbatim, and carry a Content-Security-Policy that allows no network and only
this module's own inline script, pinned by hash (`csp`).

A coworker review draft gets a "Post review" panel (review/post_review.py). Until its
comments are prepared, the panel offers "Prepare comments to post"
(`prdigest://prepare?file=<draft>&sig=`), which has Claude rewrite each finding as the
comment the author reads and reopens the page. Then each comment shows its exact text
with a checkbox, a verdict picker, and "Post review"
(`prdigest://post-review?file=&sha=&sig=&pick=&event=`, built by the page's script),
which posts only the ticked comments, and only if the prepared file still hashes to
`sha` and the PR hasn't moved. Your own PR's draft gets no panel.

The bar at the top carries an Approve button for the same drafts (`review_parts`):
  nothing open     a plain approval, no body and no comments
                   (`prdigest://approve-draft?file=&head=&sha=&sig=`, `sha` being the
                   hash of the draft's text)
  not prepared     no Approve button: "Prepare comments to post" in the panel comes first,
                   so an approval never carries text the page hasn't shown
  prepared         approves with the ticked comments, or with all of them when none is
                   ticked; its label says how many
A click sends the button's link to review/page_server.py on this machine and shows the
result in the button (`APPROVE_SCRIPT`), so no app opens and the page stays put. Until
that helper is installed, the click opens the handler app like the other links.
A draft with a blocking finding gets no Approve button; the panel's verdict picker can
still approve it. Neither does one with comments written for an older head than the
draft's record is at, since those can't post.

A story rollup's page gets one Approve button for all its PRs (review/story_approve.py).

Every page lets you write questions on its comments, or on any selected text, and send
them all to one Claude session (review/ask.py), once that same helper is installed.

A notification can click through `prdigest://open?pr=<PR url>&page=<file>` instead of
straight to its page: the handler reads the PR's state first and, when it has merged or
closed since the notification went out, says so in a banner rather than opening a page
about work that's moot. `page` must be a rendered page under output/drafts-html or a
draft/report in the draft folders; the PR must be in the configured org.

Notifications about your own PRs click through to `prdigest://respond?pr=<PR url>`,
which opens a session on that PR's review comments (session.respond_prompt). The
handler accepts only a pull request URL in the configured org, and again builds the
prompt itself.
"""

from __future__ import annotations

import html
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import markdown  # noqa: E402

import claude_run  # noqa: E402
import session  # noqa: E402
import settings  # noqa: E402

REPO_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_DIR / "output" / "drafts-html"
SCHEME = "prdigest"

_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
# A bare URL not already inside a markdown link, autolink, or HTML attribute.
_BARE_URL = re.compile(r'(?<![(<"\'=])\bhttps?://[^\s<>)\]]+')


def allowed_dirs(cfg: dict | None = None) -> list[Path]:
    cfg = cfg or settings.load()
    return [settings.path_of(cfg["review"]["drafts_dir"]).resolve(),
            settings.path_of(cfg["watcher"]["reports_dir"]).resolve()]


def kind_of(path: Path, cfg: dict | None = None) -> str:
    """"review" for a code-review draft, "followup" for a follow-up report."""
    reports = settings.path_of((cfg or settings.load())["watcher"]["reports_dir"]).resolve()
    return "followup" if reports in path.resolve().parents else "review"


def discuss_url(path: Path) -> str:
    return f"{SCHEME}://discuss?file={quote(str(path.resolve()), safe='')}"


# Raw HTML a draft may keep: the bare <details>/<summary> tags review drafts fold
# evidence into, <br>, and the <https://…> autolinks `_prepare` writes. Every other "<"
# outside code is escaped. Drafts quote coworkers' comments word for word and these
# pages carry posting links, so markup from a comment must never reach the page.
_ALLOWED_TAG = re.compile(r"<(?:/?details|/?summary|details open|br ?/?|https?://[^\s<>]+)>",
                          re.IGNORECASE)


def _escape_html(text: str) -> str:
    out, i = [], 0
    for m in _ALLOWED_TAG.finditer(text):
        out.append(text[i:m.start()].replace("<", "&lt;"))
        out.append(m.group(0))
        i = m.end()
    out.append(text[i:].replace("<", "&lt;"))
    return "".join(out)


def _prepare(md: str) -> str:
    # Make bare links clickable and escape raw HTML, outside fenced and inline code.
    out, in_fence = [], False
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence:
            parts = re.split(r"(`[^`]*`)", line)
            line = "".join(p if p.startswith("`") else
                           _escape_html(_BARE_URL.sub(r"<\g<0>>", p)) for p in parts)
        out.append(line)
    # Let markdown inside <details> render (md_in_html reads markdown="1").
    return re.sub(r"<details(?: open)?>", '<details markdown="1">', "\n".join(out))


def message_html(text: str) -> str:
    """A GitHub comment as HTML, its raw HTML escaped and its line breaks kept."""
    return markdown.markdown(_prepare(text), extensions=[
        "tables", "fenced_code", "md_in_html", "sane_lists", "nl2br"])


_LEAVES_PAGE = re.compile(r'<a (?=[^<>]*\bhref="(?:https?|file):)(?![^<>]*\btarget=)')


def open_in_new_tabs(page: str) -> str:
    """Make every link to a website or a file open a new tab, so the draft stays open.
    prdigest:// links are left alone: they start the handler app, and a new tab would
    stay behind blank."""
    return _LEAVES_PAGE.sub('<a target="_blank" rel="noopener" ', page)


CSS = """
:root { --bg:#ffffff; --fg:#1f2328; --muted:#59636e; --border:#d1d9e0; --code:#f6f8fa;
        --accent:#0969da; --bar:#f6f8fa; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0d1117; --fg:#e6edf3; --muted:#9198a1; --border:#3d444d; --code:#151b23;
          --accent:#4493f8; --bar:#151b23; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font:16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }
.bar { position:sticky; top:0; display:flex; gap:12px; align-items:center; flex-wrap:wrap;
       padding:10px 24px; background:var(--bar); border-bottom:1px solid var(--border); z-index:1; }
.bar .name { font-weight:600; margin-right:auto; overflow-wrap:anywhere; }
.btn { display:inline-block; padding:6px 14px; border-radius:6px; text-decoration:none;
       border:1px solid var(--border); color:var(--fg); background:var(--bg); font-size:14px; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
main { max-width:1000px; margin:0 auto; padding:24px; }
a { color:var(--accent); }
h1,h2,h3 { line-height:1.3; margin-top:1.6em; }
h2 { border-bottom:1px solid var(--border); padding-bottom:.3em; }
code { background:var(--code); padding:.15em .35em; border-radius:4px; font-size:85%;
       font-family:ui-monospace, SFMono-Regular, Menlo, monospace; overflow-wrap:anywhere; }
pre { background:var(--code); padding:14px; border-radius:6px; overflow:auto; }
pre code { padding:0; background:none; font-size:85%; }
table { border-collapse:collapse; display:block; overflow:auto; margin:1em 0; }
th,td { border:1px solid var(--border); padding:6px 12px; vertical-align:top; }
th { background:var(--code); }
details { border:1px solid var(--border); border-radius:6px; padding:8px 14px; margin:1em 0; }
summary { cursor:pointer; font-weight:600; }
blockquote { margin:0; padding:0 1em; color:var(--muted); border-left:4px solid var(--border); }
.hint { color:var(--muted); font-size:13px; }
.btn.send { background:#1a7f37; border-color:#1a7f37; color:#fff; }
.send-box { border:2px solid #1a7f37; border-radius:8px; padding:4px 18px 12px; margin:0 0 24px; }
.send-box pre { white-space:pre-wrap; }
.note { color:#cf222e; font-size:14px; }
.note:empty { display:none; }
.btn.done { border-color:#1a7f37; color:#1a7f37; font-weight:600; }
.send-box.done { border-color:var(--border); }
.nosend { color:var(--muted); font-size:14px; }
.pick { display:flex; gap:10px; align-items:flex-start; border-top:1px solid var(--border);
        padding:10px 0; }
.pick input { margin-top:6px; transform:scale(1.3); }
.pick pre { margin:6px 0 0; white-space:pre-wrap; }
.pick .where { font-weight:600; }
.post-row { display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin-top:12px; }
select { font-size:14px; padding:4px 8px; }
"""


TOKEN_FILE = REPO_DIR / "state" / "page_token"


def _secret() -> bytes:
    """The key page links are signed with, created on first use (mode 600). Deleting
    the file voids every link on every page rendered so far."""
    try:
        token = TOKEN_FILE.read_text().strip()
        if re.fullmatch(r"[0-9a-f]{64}", token):
            return token.encode()
    except OSError:
        pass
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    return token.encode()


def sign(action: str, *parts: str) -> str:
    """The signature a posting link carries: an HMAC of the action and the exact thing
    it acts on, so a link copied off one page can't be pointed at anything else."""
    return hmac.new(_secret(), "|".join((action, *parts)).encode(), "sha256").hexdigest()


def _signed(q: dict, action: str, *parts: str) -> bool:
    sigs = q.get("sig") or []
    return len(sigs) == 1 and hmac.compare_digest(sigs[0], sign(action, *parts))


def approve_url(pr_id: str, head: str, verb: str) -> str:
    return (f"{SCHEME}://approve?pr={quote(pr_id, safe='')}&head={head}&verb={verb}"
            f"&sig={sign('approve', pr_id, head, verb)}")


def approve_parts(approve: dict | None) -> tuple[str, str]:
    """(bar button, box above the report) for a PR ready to approve; ("", "") otherwise."""
    if not approve:
        return "", ""
    from watcher import approval
    org = settings.load().get("org") or "avetta"
    text = approval.body(approve["repo"], approve["head"], approve["verb"], org)
    label = "Re-approve" if approve["verb"] == "reapprove" else "Approve"
    url = approve_url(approve["pr_id"], approve["head"], approve["verb"])
    button = (f'<a class="btn send" href="{html.escape(url)}"'
              f' title="Posts the approval below on the PR">✅ {label}</a>')
    box = (f'<div class="send-box"><h3>{label} posts exactly this</h3>'
           f'<pre>{html.escape(text)}</pre></div>')
    return button, box


def analysis_page(approve: dict | None) -> Path | None:
    """The one page a PR can be approved from while Claude's analysis of an answer has to be
    read first (watcher/standing.py `read_first`); None when any page may carry Approve."""
    if not approve:
        return None
    from watcher import followup, standing
    job = standing.latest([j for j in followup.all_jobs()
                           if (j.get("pr") or {}).get("id") == approve["pr_id"]], approve["head"])
    return Path(job["report"]) if job and job["standing"].get("read_first") else None


def approve_draft_url(path: Path, head: str, sha: str) -> str:
    file_s = str(path.resolve())
    return (f"{SCHEME}://approve-draft?file={quote(file_s, safe='')}&head={head}&sha={sha}"
            f"&sig={sign('approve-draft', file_s, head, sha)}")


def post_review_url(path: Path, sha: str) -> str:
    """The link that posts a draft's prepared comments, to which the page adds `pick` and
    `event`."""
    file_s = str(path.resolve())
    return (f"{SCHEME}://post-review?file={quote(file_s, safe='')}&sha={sha}"
            f"&sig={sign('post-review', file_s, sha)}")


def _approve_button(url: str, label: str, title: str) -> str:
    return (f'<a class="btn send" id="approve" href="{html.escape(url)}" '
            f'title="{html.escape(title)}">✅ {label}</a>'
            '<span class="note" id="approve-note" role="status"></span>')


# Sends the Approve button's signed link to review/page_server.py and shows how it went.
APPROVE_SCRIPT = """<script>
(function () {
  var b = document.getElementById('approve'), busy = false;
  b.addEventListener('click', function (e) {
    e.preventDefault();
    if (busy) return;
    busy = true;
    var label = b.textContent, note = document.getElementById('approve-note');
    note.textContent = '';
    b.textContent = '⏳ Approving…';
    fetch('%s', {method: 'POST', body: b.getAttribute('href')}).then(function (r) { return r.json(); }).then(function (r) {
      if (!r.ok) throw new Error(r.error);
      var done = document.createElement('a');
      done.className = 'btn done';
      done.href = r.url;
      done.textContent = '✓ Approved';
      b.replaceWith(done);
    }).catch(function (err) {
      busy = false;
      b.textContent = label;
      note.textContent = 'Not approved: ' + (err instanceof TypeError ?
        'no answer from the local helper (review/page_server.py install). Check the PR before retrying.' : err.message);
    });
  });
})();
</script>"""


def _comments(n: int) -> str:
    return f"{n} comment" + ("" if n == 1 else "s")


def review_parts(path: Path, cfg: dict | None = None) -> tuple[str, str]:
    """(Approve button for the bar, Post review panel) for a coworker review draft;
    ("", "") for anything else, including a multi-PR story draft and a draft whose PR
    author isn't known to be someone else."""
    if kind_of(path, cfg) != "review" or path.name.endswith("-rollup.md"):
        return "", ""
    try:
        from review import post_review as pr_mod
        from review import record as review_record
        cfg = cfg or settings.load()
        pr = pr_mod.pr_of(path)
        if not pr or pr_mod.refusal(path, cfg):
            return "", ""
        raw, data = pr_mod.read_current(path)
        plain = pr_mod.plain_head(path, cfg)
        text = path.read_text(errors="replace")
        findings = review_record.parse_findings(text)
        # Comments post on the head the draft's own text reviewed, so once the record has
        # moved past it an approval carrying them would only be refused.
        behind = not review_record.covers(
            review_record.load(pr["repo"], pr["number"]), pr["head"])
    except Exception:  # noqa: BLE001 — the page must render without it
        return "", ""
    file_s = str(path.resolve())
    file_q = quote(file_s, safe="")
    target = html.escape(f"{pr['owner']}/{pr['repo']}#{pr['number']} at {pr['head'][:7]}")
    if plain and not (data and data.get("posted_url") and data.get("head") == plain):
        where = html.escape(f"{pr['owner']}/{pr['repo']}#{pr['number']} at {plain[:7]}")
        button = _approve_button(approve_draft_url(path, plain, pr_mod.text_sha(text)), "Approve",
                                 "Posts a plain approval: no body, no comments")
        return button, ('<div class="send-box"><p><strong>Approve</strong> (top of the page) '
                        f'posts a plain approval on {where}: no comments and no body text.'
                        '</p></div>')
    blocking = any(f["severity"] == "blocking" for f in findings)
    if not data:
        url = f"{SCHEME}://prepare?file={file_q}&sig={sign('prepare', file_s)}"
        return "", ('<div class="send-box"><h3>Post review</h3>'
                f'<p>Posts to {target}. Claude rewrites each finding as the comment the '
                'author will read (about a minute), then this page reopens with them to '
                'pick from. Nothing posts.</p>'
                f'<a class="btn send" href="{html.escape(url)}">✍️ Prepare comments to post</a></div>')
    if data.get("posted_url"):
        done = {"APPROVE": "Approved", "REQUEST_CHANGES": "Changes requested"}.get(
            data.get("posted_event") or "", "Review posted")
        badge = (f'<a class="btn done" href="{html.escape(data["posted_url"])}" '
                 f'title="See it on GitHub">✓ {done}</a>')
        return badge, (f'<div class="send-box done"><h3>✓ {done} on GitHub</h3><p><a href="'
                f'{html.escape(data["posted_url"])}">{html.escape(data["posted_url"])}</a></p></div>')
    sha = pr_mod.text_sha(raw)
    base = post_review_url(path, sha)
    rows = []
    for c in data["comments"]:
        where = f"{c.get('path') or ''}:{c.get('line')}" if c.get("line") else (c.get("path") or "")
        mark = review_record.PLAIN.get(c.get("severity") or "", "")
        rows.append(
            f'<label class="pick"><input type="checkbox" name="pick" value="{c["n"]}" '
            f'data-blocking="{1 if c.get("severity") == "blocking" else 0}">'
            f'<div><span class="where">{c["n"]}. {mark} {html.escape(where)}</span>'
            f'<pre>{html.escape(pr_mod.with_footer(pr_mod.shown(c["body"])))}</pre></div></label>')
    summary = html.escape(data.get("summary") or "")
    every = [c["n"] for c in data["comments"]]
    button = "" if blocking or behind else _approve_button(
        f"{base}&pick={','.join(map(str, every))}&event=APPROVE",
        f"Approve with {_comments(len(every))}",
        "Approves with the ticked comments below, or all of them when none is ticked")
    return button, f"""<div class="send-box"><h3>Post review: tick the comments to post</h3>
<p class="hint">Posts to {target}. Review body: {summary} (plus the footer). A comment whose
line isn't in the diff goes in the review body under its file:line. Posting numbers the
ticked comments ("Comment N · Label:"), counting on from your earlier comments on this PR,
and turns each "comment [#n]" into a link to that comment.</p>
{''.join(rows)}
<div class="post-row">
  <select id="event">
    <option value="COMMENT">Comment</option>
    <option value="REQUEST_CHANGES">Request changes</option>
    <option value="APPROVE">Approve</option>
  </select>
  <a class="btn send" id="post" href="#">📤 Post review</a>
  <span class="hint" id="count">0 comments ticked</span>
</div>
<script>
(function () {{
  var base = {json.dumps(base)}, ev = document.getElementById('event'), touched = false;
  var boxes = Array.prototype.slice.call(document.querySelectorAll('input[name=pick]'));
  ev.addEventListener('change', function () {{ touched = true; }});
  function sync() {{
    var on = boxes.filter(function (b) {{ return b.checked; }});
    document.getElementById('count').textContent = on.length + (on.length === 1 ? ' comment' : ' comments') + ' ticked';
    var top = document.getElementById('approve'), use = on.length ? on : boxes;
    if (top) {{
      top.href = base + '&pick=' + use.map(function (b) {{ return b.value; }}).join(',') + '&event=APPROVE';
      top.textContent = '✅ Approve with ' + use.length + (use.length === 1 ? ' comment' : ' comments');
    }}
    if (!touched) ev.value = on.some(function (b) {{ return b.dataset.blocking === '1'; }}) ? 'REQUEST_CHANGES' : 'COMMENT';
  }}
  boxes.forEach(function (b) {{ b.addEventListener('change', sync); }});
  sync();
  document.getElementById('post').addEventListener('click', function (e) {{
    e.preventDefault();
    var picks = boxes.filter(function (b) {{ return b.checked; }}).map(function (b) {{ return b.value; }});
    if (!picks.length && ev.value !== 'APPROVE') {{ alert('Tick at least one comment, or choose Approve.'); return; }}
    location.href = base + '&pick=' + picks.join(',') + '&event=' + ev.value;
  }});
}})();
</script></div>"""


def reapprove_url(job_id: str, sha: str) -> str:
    return f"{SCHEME}://reapprove?job={job_id}&sha={sha}&sig={sign('reapprove', job_id, sha)}"


def reapprove_parts(path: Path, cfg: dict | None = None) -> tuple[str, str]:
    """(bar button, box above the report) for a settle check that proposes re-approving
    while auto_settle is in shadow: the exact text and a Re-approve button
    (`prdigest://reapprove?job=&sha=&sig=`, posted by `watcher reapprove`, which checks
    the text still hashes to `sha` and the PR hasn't moved). ("", "") otherwise."""
    if kind_of(path, cfg) != "followup":
        return "", ""
    try:
        from watcher import followup
        jobs = [j for j in page_jobs(path) if j.get("trigger") == "settle"
                and j.get("status") == "ready" and j.get("would") == "re-approve"
                and j.get("would_post")]
    except Exception:  # noqa: BLE001 — the page must render without the watcher
        return "", ""
    if not jobs:
        return "", ""
    job = jobs[0]
    url = reapprove_url(job["id"], followup.text_sha(job["would_post"]))
    button = (f'<a class="btn send" href="{html.escape(url)}"'
              f' title="Posts the re-approval below on the PR">✅ Re-approve</a>')
    box = (f'<div class="send-box"><h3>Re-approve posts exactly this</h3>'
           f'<pre>{html.escape(job["would_post"].strip())}</pre>'
           f'<a class="btn send" href="{html.escape(url)}">✅ Re-approve</a></div>')
    return button, box


def validated_reapprove(url: str) -> tuple[str, str]:
    """(job id, sha256) from a prdigest://reapprove URL, or ValueError."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc != "reapprove":
        raise ValueError(f"not a {SCHEME}://reapprove link")
    q = parse_qs(parsed.query)
    jobs, shas = q.get("job") or [], q.get("sha") or []
    if len(jobs) != 1 or len(shas) != 1:
        raise ValueError("expected exactly one job= and one sha=")
    if not re.fullmatch(r"[0-9a-f]{12}", jobs[0]) or not re.fullmatch(r"[0-9a-f]{64}", shas[0]):
        raise ValueError("malformed job= or sha=")
    if not _signed(q, "reapprove", jobs[0], shas[0]):
        raise ValueError("bad signature")
    return jobs[0], shas[0]


def send_url(job_id: str, sha: str) -> str:
    return f"{SCHEME}://send?job={job_id}&sha={sha}&sig={sign('send', job_id, sha)}"


_COMBINED = re.compile(r"(?P<repo>[\w.-]+)-(?P<number>\d+)-responses\.md")


def page_jobs(path: Path) -> list[dict]:
    """The follow-up jobs a report page shows: the one whose report it is (a check of the
    whole PR also shows the PR's mentions and drafted replies), or, for the
    combined `<repo>-<n>-responses.md` a notification opens, every job on that PR with
    a drafted reply."""
    from watcher import followup
    m = _COMBINED.fullmatch(path.name)
    if not m:
        job = followup.job_for_report(path)
        if (job or {}).get("trigger") != "settle":
            return [job] if job else []
        return [job] + [j for j in followup.all_jobs() if j.get("trigger") != "settle"
                        and (j.get("pr") or {}).get("id") == (job.get("pr") or {}).get("id")
                        and (j.get("reply_file") or j.get("trigger") == "mention")
                        and (j.get("status") == "ready"
                             or j.get("status") == "posted" and j.get("head") == job.get("head"))]
    return [j for j in followup.all_jobs() if j.get("reply_file")
            and (j.get("pr") or {}).get("repo") == m["repo"]
            and str((j.get("pr") or {}).get("number")) == m["number"]
            and j.get("status") in ("ready", "posted")]


def _send_box(job: dict) -> str:
    """One reply's box: who and where, then a Send button and the exact text it posts,
    or why it can't be sent."""
    from watcher import followup
    who = f"@{job.get('actor')}" if job.get("actor") else "the thread"
    where = Path(job.get("path") or "").name or "PR comment"
    head = f"Reply to {html.escape(who)} · {html.escape(where)}"
    why = followup.unsendable(job)
    if why:
        posted = job.get("posted_url")
        link = f' <a href="{html.escape(posted)}">See it on GitHub</a>' if posted else ""
        return (f'<div class="send-box done"><h3>{head}</h3>'
                f'<p class="nosend">No Send: {html.escape(why)}.{link}</p></div>')
    text = followup.postable_text(job)
    url = send_url(job["id"], followup.text_sha(text))
    return (f'<div class="send-box"><h3>{head}</h3><pre>{html.escape(text.strip())}</pre>'
            f'<a class="btn send" href="{html.escape(url)}" title="Posts exactly the text above">'
            f'📤 Send this reply</a></div>')


def send_parts(path: Path, cfg: dict | None = None) -> tuple[str, str]:
    """(bar item, boxes above the report) for a follow-up page's drafted replies: each
    reply's exact text with its own Send button, or a note saying why it has none.
    ("", "") for a page with no drafted reply."""
    if kind_of(path, cfg) != "followup":
        return "", ""
    try:
        jobs = [j for j in page_jobs(path) if j.get("reply_file")]
    except Exception:  # noqa: BLE001 — the page must render without the watcher
        return "", ""
    if not jobs:
        return "", ""
    return "", "".join(_send_box(j) for j in jobs)


def csp(html_text: str) -> str:
    """The page's Content-Security-Policy: no network beyond the
    Approve and Ask buttons' local helper, no remote images, and only the inline scripts this module wrote (by hash), so nothing quoted from a comment runs."""
    import base64
    import hashlib
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(m.encode()).digest()).decode() + "'"
        for m in re.findall(r"<script>(.*?)</script>", html_text, flags=re.S))
    from review import page_server
    connect = f"connect-src {page_server.URL}; " if page_server.URL in html_text else ""
    return (f"default-src 'none'; {connect}style-src 'unsafe-inline'; img-src data:; "
            f"script-src {hashes or chr(39) + 'none' + chr(39)}; form-action 'none'; base-uri 'none'")


def more_reports(path: Path) -> str:
    """The reports of the mentions and replies a whole-PR check's page also shows
    (`page_jobs`), each folded."""
    out = []
    for j in page_jobs(path)[1:] if not _COMBINED.fullmatch(path.name) else []:
        report = Path(j.get("report") or "/none")
        if report.is_file():
            what = "mentioned you" if j.get("trigger") == "mention" else "replied"
            body = markdown.markdown(_prepare(report.read_text(errors="replace")), extensions=[
                "tables", "fenced_code", "md_in_html", "sane_lists"])
            out.append(f"<details><summary>@{html.escape(j.get('actor') or '')} {what}: "
                       f"Claude's read of it</summary>{body}</details>")
    return "".join(out)


def trail_parts(path: Path, text: str) -> tuple[str, str]:
    """(the PR's short timeline, its CSS) for a follow-up page, from the saved history
    (watcher/history.py); ("", "") for a review draft or a PR with nothing saved."""
    pr = _PR_URL.search(text)
    try:
        if not pr or kind_of(path) != "followup":
            return "", ""
        from watcher import history
        shown = history.page_html(pr.group(0))
        return (shown, history.CSS) if shown else ("", "")
    except Exception:  # noqa: BLE001 — the page matters more than its timeline
        return "", ""


def for_you_parts(path: Path, text: str) -> tuple[str, str]:
    """(what to do and each of your comments beside its answer, its CSS) for a follow-up
    page (watcher/for_you.py): from the page's own whole-PR check, or for a page about one
    thread, the PR's newest. ("", "") when there is no finished check."""
    pr = _PR_URL.search(text)
    try:
        if not pr or kind_of(path) != "followup":
            return "", ""
        from watcher import followup, for_you, standing
        job = followup.job_for_report(path)
        if not (job and job.get("trigger") == "settle"):
            job = standing.latest([j for j in followup.all_jobs()
                                   if (j.get("pr") or {}).get("url") == pr.group(0)])
        if not job or not job.get("standing"):
            return "", ""
        shown = for_you.page_html(pr.group(0), job["standing"], job.get("head") or "")
        return (shown, for_you.CSS) if shown else ("", "")
    except Exception:  # noqa: BLE001 — the report below still says all of it
        return "", ""


def approve_for(pr_url: str) -> dict | None:
    """render's `approve` for a PR that is ready for your approval now, from the
    watcher's saved state; None when it isn't."""
    try:
        from watcher import approval, followup, state
        repo, number = pr_url.split("/")[-3], int(pr_url.split("/")[-1])
        saved = next((p for p in state.load()["prs"].values()
                      if p.get("repo") == repo and p.get("number") == number), {})
        ok = approval.status(saved.get("approval"), followup.all_jobs())
    except Exception:  # noqa: BLE001 — the page still opens without the button
        return None
    return ok if ok and ok["ready"] else None


def render(path: Path, approve: dict | None = None) -> Path:
    """Write the HTML page for one draft and return its path. `approve` (pr_id, head,
    verb, repo) adds the Approve button."""
    text = path.read_text(errors="replace")
    # A review draft's page shows its brief (review/brief.py); the full draft is a link away.
    full_link = ""
    try:
        from review import brief
        shown = brief.for_viewing(path)
    except Exception:  # noqa: BLE001 — the full draft still renders
        shown = path
    href = html.escape(quote(str(path.resolve())))
    raw_link = f'<a class="btn" href="file://{href}">Raw markdown</a>'
    if shown != path:
        text = shown.read_text(errors="replace")
        full_link = f'<a class="btn" href="file://{href}">Full draft</a>'
    from review import ask, page_server
    send_button, send_box = send_parts(path)
    for_you, for_you_css = for_you_parts(path, text)
    must_read = analysis_page(approve)
    if must_read and not (for_you and must_read.resolve() == path.resolve()):
        approve = None
    approve_button, approve_box = approve_parts(approve)
    if not approve_button and not must_read:
        approve_button, approve_box = reapprove_parts(path)
    send_button, send_box = approve_button + send_button, approve_box + send_box
    review_button, panel = review_parts(path)
    if path.name.endswith("-rollup.md"):
        from review import story_approve
        review_button, panel = story_approve.parts(path)
    if 'id="approve"' in review_button:
        if page_server.PLIST.exists():   # else the link opens the handler app
            panel += APPROVE_SCRIPT % page_server.URL
    send_button, send_box = send_button + review_button, send_box + panel
    trail, trail_css = trail_parts(path, text)
    body = markdown.markdown(_prepare(text), extensions=[
        "tables", "fenced_code", "md_in_html", "sane_lists"])
    title = ""
    if shown != path and not for_you:
        # The heading and what the ticket asks for lead the page, above the post panel.
        m = re.match(rf"\s*(<h1>.*?</h1>\s*(?:<p><strong>{brief.TICKET}:</strong>.*?</p>)?)",
                     body, flags=re.S)
        title, body = (m[1], body[m.end():]) if m else ("", body)
    if for_you:
        # The section leads, under the report's title; the report and the timeline fold away.
        m = re.match(r"\s*(<h1>.*?</h1>)", body, flags=re.S)
        title, body = (m[1], body[m.end():]) if m else ("", body)
        from watcher import followup
        if (followup.job_for_report(path) or {}).get("trigger") == "settle":
            body = f"<details><summary>Claude's full check</summary>{body}</details>"
            body = more_reports(path) + body
        if trail:
            body += f"<details><summary>Everything that happened on this PR</summary>{trail}</details>"
            trail = ""
    pr = _PR_URL.search(text)
    pr_link = (f'<a class="btn" href="{html.escape(pr.group(0))}">Open PR on GitHub</a>'
               if pr else "")
    from review.brief import ticket_urls
    top = next((ln for ln in text.splitlines() if ln.startswith("#")), "")
    jira_link = "".join(f'<a class="btn" href="{html.escape(u)}">Open {u.rsplit("/", 1)[-1]} in Jira</a>'
                        for u in ticket_urls(top))
    ask_script = ask.script(path) if page_server.PLIST.exists() else ""
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{csp(send_box + ask_script)}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(path.stem)}</title><style>{CSS}{ask.CSS}{for_you_css}{trail_css}</style></head>
<body>
<div class="bar">
  <span class="name">{html.escape(path.name)}</span>
  {pr_link}
  {jira_link}
  {send_button}
  <a class="btn primary" href="{html.escape(discuss_url(path))}"
     title="Opens a Claude Code session primed on this draft">💬 Discuss with Claude</a>
  {full_link or raw_link}
</div>
<main>{title}{for_you}{trail}{send_box}{body}
<p class="hint">Rendered from {html.escape(str(path))}. Re-open from the menu to refresh.</p>
</main>{ask_script}</body></html>
"""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{path.stem}.html"
    out.write_text(open_in_new_tabs(page), encoding="utf-8")
    return out


def validated_path(url: str, cfg: dict | None = None) -> Path:
    """The draft a prdigest://discuss URL points at, or ValueError when the URL isn't
    a discuss link to an existing .md file inside an allowed draft folder."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc != "discuss":
        raise ValueError(f"not a {SCHEME}://discuss link")
    files = parse_qs(parsed.query).get("file") or []
    if len(files) != 1:
        raise ValueError("expected exactly one file=")
    path = Path(files[0]).resolve()
    if path.suffix != ".md" or not path.is_file():
        raise ValueError(f"not an existing .md file: {path}")
    if not any(d in path.parents for d in allowed_dirs(cfg)):
        raise ValueError(f"outside the draft folders: {path}")
    return path


def validated_pr(url: str, cfg: dict | None = None) -> str:
    """The PR a prdigest://respond URL points at, or ValueError when the URL isn't a
    respond link to a pull request in the configured org."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc != "respond":
        raise ValueError(f"not a {SCHEME}://respond link")
    prs = parse_qs(parsed.query).get("pr") or []
    if len(prs) != 1:
        raise ValueError("expected exactly one pr=")
    org = re.escape((cfg or settings.load())["org"])
    if not re.fullmatch(rf"https://github\.com/{org}/[\w.-]+/pull/\d+", prs[0]):
        raise ValueError(f"not a pull request in the configured org: {prs[0]}")
    return prs[0]


def validated_send(url: str) -> tuple[str, str]:
    """(job id, sha256) from a prdigest://send URL, or ValueError when it isn't one.
    Only the shapes are checked here; `followup.post` checks them against the job."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc != "send":
        raise ValueError(f"not a {SCHEME}://send link")
    q = parse_qs(parsed.query)
    jobs, shas = q.get("job") or [], q.get("sha") or []
    if len(jobs) != 1 or len(shas) != 1:
        raise ValueError("expected exactly one job= and one sha=")
    if not re.fullmatch(r"[0-9a-f]{12}", jobs[0]) or not re.fullmatch(r"[0-9a-f]{64}", shas[0]):
        raise ValueError("malformed job= or sha=")
    if not _signed(q, "send", jobs[0], shas[0]):
        raise ValueError("bad signature")
    return jobs[0], shas[0]


REVIEW_LINKS = ("prepare", "post-review", "approve-draft")


def validated_review_link(url: str, cfg: dict | None = None) -> tuple[str, Path, dict]:
    """(action, draft, query) for a prdigest:// link in REVIEW_LINKS that carries
    this machine's token and names a draft in the review drafts folder; else ValueError."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc not in REVIEW_LINKS:
        raise ValueError(f"not a {SCHEME}:// link of {', '.join(REVIEW_LINKS)}")
    q = parse_qs(parsed.query, keep_blank_values=True)
    files = q.get("file") or []
    if len(files) != 1:
        raise ValueError("expected exactly one file=")
    path = Path(files[0]).resolve()
    drafts = settings.path_of((cfg or settings.load())["review"]["drafts_dir"]).resolve()
    if path.suffix != ".md" or not path.is_file() or drafts not in path.parents:
        raise ValueError(f"not a review draft: {path}")
    if parsed.netloc == "post-review":
        picks = (q.get("pick") or [""])[0]
        if not re.fullmatch(r"(\d+(,\d+)*)?", picks):
            raise ValueError("malformed pick=")
        if (q.get("event") or [""])[0] not in ("COMMENT", "REQUEST_CHANGES", "APPROVE"):
            raise ValueError("malformed event=")
        if not re.fullmatch(r"[0-9a-f]{64}", (q.get("sha") or [""])[0]):
            raise ValueError("malformed sha=")
        if not _signed(q, "post-review", files[0], q["sha"][0]):
            raise ValueError("bad signature")
    elif parsed.netloc == "approve-draft":
        head, sha = (q.get("head") or [""])[0], (q.get("sha") or [""])[0]
        if not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("malformed head= or sha=")
        if not _signed(q, "approve-draft", files[0], head, sha):
            raise ValueError("bad signature")
    elif not _signed(q, "prepare", files[0]):
        raise ValueError("bad signature")
    return parsed.netloc, path, q


def handle_review_link(url: str) -> int:
    from review import post_review as pr_mod
    import notify
    action, path, q = validated_review_link(url)
    if action == "prepare":
        notify.banner("✍️ Preparing review comments", path.stem, "About a minute. The page reopens.")
        try:
            pr_mod.prepare(path)
        except Exception as exc:  # noqa: BLE001 — every failure gets a banner
            notify.banner("⚠️ Comments not prepared", path.stem, str(exc)[:200])
            return 1
        return subprocess.run(["/usr/bin/open", str(render(path))]).returncode
    rc, _ = run_review_link(url)
    if rc == 0:
        subprocess.run(["/usr/bin/open", str(render(path))])
    return rc


def run_review_link(url: str) -> tuple[int, Path]:
    """Post what a signed approve-draft or post-review link asks for:
    (exit code, its draft)."""
    from review import post_review as pr_mod
    action, path, q = validated_review_link(url)
    if action == "approve-draft":
        rc = pr_mod.approve_plain(path, q["head"][0], q["sha"][0])
    else:
        picks = [int(n) for n in (q.get("pick") or [""])[0].split(",") if n]
        rc = pr_mod.post(path, picks, q["event"][0], q["sha"][0])
    if rc == 0:
        _update_menu(path, q["event"][0] if action == "post-review" else "APPROVE")
    return rc, path


def approve_draft(path: Path, head: str, sha: str) -> int:
    """Post a plain approval for a draft with nothing to raise, with the same checks as
    its page's Approve (`run_review_link`), and without opening the page."""
    try:
        rc, _ = run_review_link(approve_draft_url(path, head, sha))
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return rc


def _update_menu(path: Path, event: str) -> None:
    """Have the menu row and the notification for this draft's PR reflect the review."""
    from review import post_review
    try:
        from watcher import __main__ as watcher_main
        pr = post_review.pr_of(path)
        url = f"https://github.com/{pr['owner']}/{pr['repo']}/pull/{pr['number']}"
        watcher_main.settle_soon(args=("reviewed", url, event))
    except Exception as exc:  # noqa: BLE001 — the review is out; the next tick catches up
        print(f"menu not updated: {exc}", file=sys.stderr)


def open_url(pr_url: str, page: Path) -> str:
    return (f"{SCHEME}://open?pr={quote(pr_url, safe='')}"
            f"&page={quote(str(page.resolve()), safe='')}")


def validated_open(url: str, cfg: dict | None = None) -> tuple[str, Path]:
    """(PR url, page) from a prdigest://open link, or ValueError."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc != "open":
        raise ValueError(f"not a {SCHEME}://open link")
    q = parse_qs(parsed.query)
    pages = q.get("page") or []
    if len(pages) != 1:
        raise ValueError("expected exactly one page=")
    pr = validated_pr(f"{SCHEME}://respond?pr={quote((q.get('pr') or [''])[0], safe='')}", cfg)
    page = Path(pages[0]).resolve()
    roots = allowed_dirs(cfg) + [OUT_DIR.resolve()]
    if page.suffix not in (".md", ".html") or not page.is_file() or \
            not any(r in page.parents for r in roots):
        raise ValueError(f"not a page pr-digest wrote: {page}")
    return pr, page


def pr_state(pr_url: str) -> tuple[str, str]:
    """(state, title) of the PR from GitHub; ("", "") when it can't be read."""
    proc = subprocess.run(["gh", "pr", "view", pr_url, "--json", "state,title"],
                          capture_output=True, text=True, env=claude_run.env(), timeout=30)
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        data = {}
    return data.get("state") or "", data.get("title") or ""


def handle_open(url: str, state=pr_state) -> int:
    import notify
    pr, page = validated_open(url)
    st, title = state(pr)
    if st in ("MERGED", "CLOSED"):
        notify.banner(f"Already {st.lower()}", title or pr, "Nothing left to do on it.", href=pr)
        return 0
    target = page
    if page.suffix == ".md":
        target = render(page, approve_for(pr) if kind_of(page) == "followup" else None)
    return subprocess.run(["/usr/bin/open", str(target)]).returncode


def validated_approve(url: str) -> tuple[str, str, str]:
    """(pr id, head, verb) from a signed prdigest://approve URL, or ValueError."""
    parsed = urlparse(url)
    if parsed.scheme != SCHEME or parsed.netloc != "approve":
        raise ValueError(f"not a {SCHEME}://approve link")
    q = parse_qs(parsed.query)
    prs, heads, verbs = q.get("pr") or [], q.get("head") or [], q.get("verb") or []
    if len(prs) != 1 or len(heads) != 1 or len(verbs) != 1:
        raise ValueError("expected exactly one pr=, head= and verb=")
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", prs[0]) or not re.fullmatch(r"[0-9a-f]{40}", heads[0]) \
            or verbs[0] not in ("approve", "reapprove"):
        raise ValueError("malformed pr=, head= or verb=")
    if not _signed(q, "approve", prs[0], heads[0], verbs[0]):
        raise ValueError("bad signature")
    return prs[0], heads[0], verbs[0]


def prompt_for(path: Path, cfg: dict | None = None) -> str:
    if kind_of(path, cfg) == "followup":
        prompt = f"Let's go over the follow-up on my review comment: {path}"
    elif path.name.endswith("-rollup.md"):
        return (f"Let's go over this story rollup: whether the story's PRs agree with each "
                f"other, then each PR's brief, each linking its own draft: {path}")
    else:
        prompt = (f"Let's go over this review draft, following "
                  f"~/avetta/.claude/review/after-review.md: {path}")
    pr = _PR_URL.search(path.read_text(errors="replace"))
    if pr:
        import status_report
        prompt += f" The PR's current status is in {status_report.path_for(pr.group(0))}."
    return prompt


def session_place(path: Path, cfg: dict | None = None) -> tuple[bool, str]:
    """(mine, tab) for a session on the draft or follow-up at `path` (session.launch):
    a review draft is yours when its PR's review record names you as the author; a
    follow-up on your review comment, a draft of anyone else's PR, or one with no
    record isn't. The tab is named for the PR the file is about."""
    cfg = cfg or settings.load()
    pr = _PR_URL.search(path.read_text(errors="replace"))
    tab = session.tab_for(pr.group(0)) if pr else ""
    if kind_of(path, cfg) != "review":
        return False, tab
    if path.name.endswith("-rollup.md"):
        return False, path.name[:-len("-rollup.md")]
    from review import post_review, record
    ref = post_review.pr_of(path)
    author = ((record.load(ref["repo"], ref["number"]) or {}).get("author") if ref else "") or ""
    return bool(author) and author == cfg.get("me"), tab


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--handle-url"] and len(argv) == 2:
        try:
            if urlparse(argv[1]).netloc == "open":
                return handle_open(argv[1])
            if urlparse(argv[1]).netloc in REVIEW_LINKS:
                return handle_review_link(argv[1])
            if urlparse(argv[1]).netloc == "approve":
                pr_id, head, verb = validated_approve(argv[1])
                return subprocess.run([str(REPO_DIR / "bin" / "watcher"), "approve", pr_id,
                                       head, "--verb", verb]).returncode
            if urlparse(argv[1]).netloc == "reapprove":
                jid, sha = validated_reapprove(argv[1])
                return subprocess.run([str(REPO_DIR / "bin" / "watcher"), "reapprove", jid,
                                       "--expect", sha]).returncode
            if urlparse(argv[1]).netloc == "send":
                jid, sha = validated_send(argv[1])
                return subprocess.run([str(REPO_DIR / "bin" / "watcher"), "post", jid,
                                       "--expect", sha]).returncode
            view = None
            if urlparse(argv[1]).netloc == "respond":
                pr_url = validated_pr(argv[1])
                prompt, mine, tab = session.respond_prompt(pr_url), True, session.tab_for(pr_url)
            else:
                path = validated_path(argv[1])
                prompt, (mine, tab), view = prompt_for(path), session_place(path), str(path)
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        return session.launch(prompt, mine=mine, tab=tab, view=view)
    if len(argv) == 4 and argv[0] == "--approve-draft":   # the menu's Approve
        return approve_draft(Path(argv[1]), argv[2], argv[3])
    approve = None
    if len(argv) == 6 and argv[1] == "--approve":
        approve = dict(zip(("pr_id", "head", "verb", "repo"), argv[2:]))
    elif len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[0]).expanduser()
    page = render(path, approve)
    rc = subprocess.run(["/usr/bin/open", str(page)]).returncode
    read_self_review(path)
    return rc


def read_self_review(path: Path) -> None:
    """Opening your own PR's review draft is reading it: its banner (a self-review
    popup, watcher/popups.py) has served its purpose, so it's withdrawn."""
    try:
        if kind_of(path) != "review":
            return
        from review import post_review
        pr = post_review.pr_of(path)
        if not pr or not post_review.self_review(path, settings.load()):
            return
        from watcher import popups
        group = popups.group_for(popups.SELF, pr["repo"], pr["number"])
        if group in popups.load():
            popups.withdraw({group: "you opened the draft"})
    except Exception:  # noqa: BLE001 — opening the page matters more than the cleanup
        pass


if __name__ == "__main__":
    sys.exit(main())

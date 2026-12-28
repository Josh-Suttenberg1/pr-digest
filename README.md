# pr-digest

A tiny tool that fetches your open GitHub pull requests and surfaces the ones
that need you — the PRs where you're a **requested reviewer** or the
**assignee**. Run it from the command line for a printed digest, or drop the
included **SwiftBar plugin** into your macOS menu bar for a glanceable count of
what is your move.

## Preview

The menu bar shows a count and turns red when something is new or updated since
you last looked. Open it for the full list, grouped by repo, as clickable links:

![PR Digest menu bar dropdown](docs/dropdown.png)

The icon at a glance:

![Menu bar icon states](docs/states.png)

> Screenshots use demo data (`PR_DIGEST_DEMO=1`); your real PRs never leave your
> machine.

## What it does

Using the GitHub REST search API (`GET /search/issues`), it runs three queries:

- `is:open is:pr review-requested:@me` — PRs waiting on your review
- `is:open is:pr assignee:@me` — PRs assigned to you
- `is:open is:pr author:@me` — PRs you opened

It de-duplicates across the lists, prints a clean digest grouped by repo
(title, number, author, repo, age in days, URL) with a total count at the top,
and also writes the same digest to a timestamped file in `./digests/`. If
nothing's waiting, it prints `No PRs need your attention.`

To scope the digest to one or more orgs (e.g. a work machine), set
`PR_DIGEST_ONLY_ORGS` in `.env` to a comma-separated owner allowlist — PRs from
other owners are dropped. Unset shows everything.

## Setup

Requires Python 3.9+.

```bash
git clone https://github.com/m0n01d/pr-digest.git
cd pr-digest

# 1. Install dependencies (a virtualenv is recommended)
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Configure your token
cp .env.example .env
# then edit .env and paste your token
```

### Token

The tool reads a GitHub personal access token from the `GITHUB_TOKEN`
environment variable — never hardcoded. It's loaded from `.env` via
[python-dotenv](https://pypi.org/project/python-dotenv/) if present, and `.env`
is git-ignored.

The token only needs **read-only** access to pull requests:

- **Fine-grained PAT**: Repository permissions → **Pull requests: Read**
- **Classic PAT**: the **`repo`** scope

Create one at <https://github.com/settings/tokens>.

## Setting up your own copy

This gets you the menu bar, notifications about your PRs and your reviews, and,
if you want them, Claude reviews and automatic re-approval. macOS only.

1. **Install** the repo as in [Setup](#setup) above, with the `.env` token.
2. **Log in to GitHub's CLI:** `gh auth login`. The triage, the watcher and every
   post (a drafted reply, a re-approval) go through `gh`, as you.
3. **Install the Claude Code CLI and log in** (`claude` on your PATH), if you want
   reviews or follow-ups. Without it you still get the menu and notifications.
   "Open in Claude" opens a new tab in iTerm2 by default, so it needs iTerm2
   installed, or set `[session] terminal = "herdr"` to open it in Herdr instead: a tab
   in a "Code Review" space for others' PRs and a "My PRs" space for yours, each made
   the first time it's needed (`session.py`). In Herdr, a session about a review draft
   opens with the draft rendered in a viewer pane to the right of Claude (Herdr's
   `file-viewer` mod), and `bin/show-draft <file>` opens one beside a session already
   running.
4. **Write your config:** copy `config.example.toml` to
   `~/.config/pr-digest/config.toml` and fill it in (see below).
5. **Menu bar:** install SwiftBar and point it at `swiftbar-plugins/`, as described
   under [Menu bar app](#menu-bar-app-swiftbar). Then set **System Settings →
   Notifications → SwiftBar → Alerts**, so notifications stay on screen until you
   close them.
6. **Watcher:** `bin/watcher install` starts it under launchd (every 2 minutes);
   `bin/watcher status` checks it, and `bin/watcher notify-test` plays each sound.
7. **Red alerts:** `bin/watcher alert-app` builds `~/Applications/PR Digest
   Alerts.app`, a copy of terminal-notifier that red notifications go through. In
   **System Settings → Notifications → PR Digest Alerts**, allow notifications and
   set the style to **Alerts**. `bin/watcher notify-test --withdraw-after 10` shows a
   red alert and a yellow banner, then takes both back. Without the app, red alerts
   go through SwiftBar and can't be taken back.
8. **Links:** `url-handler/install.sh` registers the `prdigest://` links that
   notifications and draft pages use to open a Claude session.

### Your config

| Setting | What it does |
|---|---|
| `me` | Your GitHub login. |
| `workspace` | The folder you start Claude in. Reviews, follow-ups and "Open in Claude" sessions start there, so they load its `CLAUDE.md` and `.claude/agents/`. Your clones are expected at `<workspace>/<repo>`. |
| `repos_root` | Only if your clones live somewhere other than the workspace. |
| `[review] reviewer_agent` | Your review agent's name. `""` turns reviews off. |
| `[review] verifier_agent` | An agent that checks the reviewer's findings before you see them. `""` skips it. |
| `[triage] team` | Your teammates' GitHub logins. Their PRs count as review requests to you even when GitHub doesn't request you: a review row and a popup, like any request. Only PRs whose title carries a key from `team_tickets` (`["WS", "CONN"]`; `[]` counts every PR). |
| `[review] auto_draft` | Off by default. When on, every review you owe gets a draft without being asked, and the draft updates itself when the author pushes (see "Automatic review drafts"). |
| `[watcher] auto_reapprove` | Off by default. When on, and `auto_settle` is `"on"`, it re-approves a PR you approved once the author has done everything your comments asked, nothing else changed in their commits, and no blocking comment or change request from anyone is left unanswered. The follow-up's page says what's holding it otherwise. |
| `[watcher] auto_settle` | `"shadow"` by default: responses that need nothing from you (a fix done exactly as asked, a "thanks", an agreement not pushed yet) get no dot and no popup, a re-approval it would post waits under Replies to you with a Re-approve button on its page, and Done for you says what it would have cleared ("Would have cleared"), posting nothing. `"on"` also posts the re-approval and resolves threads a reviewer only acknowledged. `"off"`: every response comes to you as before. |
| `[notify] sounds` | `false` makes every notification silent. |

Everything else has a default in `settings.py`.

**How your review agent is found.** The tool runs `claude --agent <name>` from your
workspace, so Claude looks for the agent in `<workspace>/.claude/agents/` and then
`~/.claude/agents/`, the same places it looks when you start a session there. Its
model and effort come from the agent file's frontmatter. The draft it writes must
start each PR's section with `## <TICKET> … avetta/<repo>#<n> … head <sha>` and end
with a `SEVERITY: substantive | nits-only | clean` line; see `review/review_pr.py`.

**Names.** People show by their GitHub profile name, or their login when the profile
has none. To show someone by another name, such as the nickname you use for them, list
their login under `[names]` in your config (`plaxdan = "Woods"`); the menu,
notifications and status files then use it.

## Run

```bash
# with the venv active and .env in place
python3 pr_digest.py

# or via the wrapper (also used by cron/launchd below)
./run
```

You can also pass the token inline instead of using `.env`:

```bash
GITHUB_TOKEN=ghp_xxx python3 pr_digest.py
```

## Menu bar app (SwiftBar)

For a glanceable view instead of a file, there's a [SwiftBar](https://swiftbar.app)
plugin. Every PR gets **one row**, in a section that says what kind of work it is,
with a dot that says how urgent it is. The menu-bar title counts what's waiting:
`🔴1 🟡1 🆕5` is one high-priority row, one medium, and five new reviews (`✓` when
there's nothing).

The sections, in the order to work through them (empty ones are left out):

1. **Replies to you (N):** others' PRs where someone is waiting on you: a reply to your
   comment or a fix under it, an answer to your change request, a re-request, a
   mention, or Claude finding your comments addressed (Approve / Re-approve).
2. **Your PRs (N):** every open PR of yours, the ones that need you first, then those
   waiting on reviewers, then Ready ones, then GitHub drafts. **Copy PRs that need
   review**, under them, copies a message for your team's chat: each PR that still needs
   someone's review, linked, with how long it has been up for review, what it needs, a
   thank-you to everyone who has reviewed it, and whether anything pushed since then needs
   reading or only merged main (`share_prs.py`).
3. **Code review done (N):** your PRs with every approval they need and nothing to answer,
   by where the Jira ticket stands with QA (`triage/qa.py`): 🔴 **Ready for QA** while the
   ticket is still in code review (its submenu moves it), 🟡 when the ticket is back in
   development or has waited for a tester past `stale_after_days`, and no dot while QA is
   testing or once it passed. **Copy PRs ready for QA** copies a message for testers: each
   ticket that needs one, its branch and its PR.

   In both sections, a PR whose ticket has no testing section in its description says 🟡
   **Write testing steps** (a GitHub draft only mentions it), its submenu opens Claude to
   draft one, and the ticket can't be moved to QA or copied for testers until it's there.
4. **New reviews (N):** reviews you owe that landed on you on the last 2 work days
   (Monday to Friday; `NEW_WORK_DAYS`), newest first.
5. **Older reviews (N):** the rest of the reviews you owe, oldest first.

New and Older reviews put your pod mates' PRs (`[triage] pod`) under a **Pod mates**
subsection first, then **Everyone else**; with no pod mate PR there are no subsections.
Below those come FYIs (⚪), Done for you (✅), and collapsed submenus: **Waiting on
their authors (N)**, **Already 2+ approvals (N)** and **Nothing needed (N)**.

The dot is the priority, the same in every section:

- 🔴 high: anything in Replies to you, a pod mate's PR, a change request or a question
  (any comment that isn't a nit or a suggestion) on your PR, an auto-fix that gave up.
- 🟡 medium: only nits and suggestions waiting on your PR, a review of yours that has
  waited long enough to nudge, an older review nobody else is on.
- 🟢 on you, not urgent: every other review you owe.
- no dot: waiting on someone else, Ready, dismissed, or Claude still drafting.

Every row reads the same way:

    <dot> <service> · <action> · <approvals> · <ticket> <PR title> · <who> · <age>

e.g. `🟢 PD · First review · 1/2 · CONN-2623 assignedToCaller filter on grouped
instance-step search · Deepak · 9d`. The approval count is colored: red with none, amber with some,
green with enough. The actions: **First review**, **Re-review**, **Approve**,
**Re-approve**, **Answer question**, **Check the fix**, **Check response**, **Answer
mention** on others' PRs; **Address change request**, **Answer 2 nits, 1 question** (by
kind, with "(auto-fix stopped)" when auto-fix gave up), **Nudge Mykal**, **Waiting on
Kyler**, **Ready** on yours. A review's action names its draft only when it isn't
ready ("First review (draft failed)"). The title leads with its ticket key (the first of
several as "WS-5340 +2"; "#919", the PR number, when the title has none), and only
the words after the key are cut to fit. Hovering a row shows its full title and why it has its dot. A row
opens its draft, the one page Claude keeps for the PR, and **Open PR** in the submenu opens
the PR: the review draft for a review you owe (what it proposes comes first), the follow-up page once the author answered you,
Claude's take on the comments on yours. Until there is a draft it opens the newest reply, the
comment to answer, or the PR. Notifications open the same page. The follow-up page starts with
what to do and what happened since your last review, then each of your comments beside the author's reply, both linked, then what
else changed and who asked for it (`watcher/for_you.py`). Claude's full check and the PR's
timeline, from the events the watcher saves per PR (`watcher/history.py`;
`bin/watcher history '<repo>#<n>'` prints them all), fold away below. Every line in a submenu does something
when clicked: it opens a review, comment, reply, fix or page, or runs an action; facts
with nothing to open (an auto-fix's steps, a reply as posted, what holds an approval
back) are on hover instead. A Jira story or a ticket with several PRs shows as a
📘 header row with its PRs under it. The header opens the ticket in Jira, or, once the
story has a contract check (below), says how it came out and opens the story's PRs
together.

What each kind of row means:

1. **Your PRs:**
   - **Comments to answer**: 🔴 for a change request you haven't re-requested, or any comment
     to answer that isn't a nit or a suggestion (`Mykal requested changes: 1
     question · 1 of 2 approvals · 1d`). 🟡 when only nits and suggestions wait
     (`Woods left 3 suggestions, 5 nits · 2 of 2 approvals · today`).
   - **Waiting on others**: who you're waiting on and since when, for a review or a
     re-review (`Waiting on Mykal to re-review · 1 of 2 approvals · 5d`). 🟡 once the wait passes
     `[priority] stale_after_days`, as a cue to nudge them (`Nudge Mykal`).
   - **Ready**: the required approvals, nothing to answer and no change request
     standing. In a repo whose rules require an approval of the latest push (ui), a
     PR with none on its head commit says `Ready · re-approve the latest push before
     merge`, still with no dot.

   The submenu says why the row has its dot, lists approvals with dates (marking any
   given before the latest push), change requests and whose move each is, who hasn't
   reviewed, every comment to answer by kind (Blocking / Suggestion / Question / Nit,
   linked to its thread), and **Go through these with Claude**. GitHub drafts with
   nothing to answer come last.
2. **Everyone else's PRs** you're involved in:
   - **Follow-ups (Replies to you), mentions and reviews you owe (New and Older reviews).**
     - A follow-up is one of your reviews someone responded to, or an @mention. Always
       🔴: a mention, a re-request, or an answer to (or code change under) any of your
       comments, blocking or not. The watcher
       drafts a reply to each response and each mention, and the submenu lists them,
       then **Open PR** and **Open in Claude**. A response line opens
       the author's exact reply (or, when they only pushed, the fix) and ends "· fixed
       in abc1234" when Claude found the commit that addressed your comment; hovering it
       shows 💬 their reply, 🔧 each fixing commit's diff scrolled to the line, and ↩︎
       your comment. The notification says "fixed in abc1234 at Foo.elm:131" too, and
       the follow-up page lists the same links at the top. The follow-up's page shows each drafted
       reply's exact text with **Send this reply**, and, when Claude found everything
       your review asked for addressed, **Approve** or **Re-approve** with the exact
       approval text.
       Once Claude has checked the whole PR, the submenu's blue top line counts how your
       comments were answered, and each comment gets a line: a square for what kind it was
       (🟥 blocking, 🟨 suggestion, 🟦 nit, ⬜ question or unlabeled), then an icon for what
       became of it (✅ fixed, ↪️ moved to a ticket, ✋ pushed back, 🔀 done another way,
       🌓 partly done, ❓ asked you something, ❌ fix looks wrong, ⏳ not done or
       unanswered). "no reply" means the author changed the code without writing back.
       A comment that needs your judgment is named in the row ("Your call: Retry is gone
       (done another way)"), and under its line are what the author did and your choice.
       When the author did it another way or in part, Claude judges the answer in the draft
       (is the problem solved, what does their way cost, accept or ask for more). Approve is
       then only on that page, whose top box holds the analysis, and not at all for a blocking comment.
     - A review you owe is a PR you haven't reviewed yet (or whose review of yours was
       dismissed): one that requests you, or a teammate's (`[triage] team`) that
       doesn't: `Dwight opened it · 0 of 2 approvals · 7d`, aged from when the PR was
       opened (or last marked ready for review). Its color counts from when it landed
       on you. 🟡 when stalled: waiting more than `[priority] stale_after_days`,
       under the required approvals, and at most `max_engaged_for_stale` others
       engaged. 🟢 otherwise. Each row has its review draft's status and actions: **Open
       PR** (the row opens the draft), **Open in Claude**, and **Re-run review** only when the draft is for an
       older commit or the last run failed (a current draft is kept up to date by the
       auto-drafter, which also retries a run that failed for a transient reason, such
       as the API or network dropping, up to twice).
       With `[review] auto_draft` on, the row says the draft's state (`Dwight opened
       it · draft ready · 1 of 2 approvals · 5d`, who approved is in the submenu), its tooltip
       says what the draft cost, and it gets its dot only once the draft is ready.
   - **Waiting on the author** (a notification): PRs you left comments or a change request on whose author
     hasn't responded to them yet (`Waiting on Dwight to answer you`), with how long
     since your review. No dot.
   - **Already 2+ approvals (N):** a collapsed submenu of others' PRs that already
     have the required approvals (`[watcher] required_approvals`) and no change request
     standing, so your review can't unblock them. A row says when GitHub still requests
     you. An approval stops counting once the author re-requests that reviewer, as
     GitHub shows it, so such a PR stays a review you owe until someone approves again.
     ⚪, never counted, never notified.
   - **Nothing needed (N):** a collapsed submenu with the rest (parked, you approved,
     GitHub drafts), each with the reason in words. ⚪, never counted, never
     notified. A PR you approved offers no review draft there: the auto-drafter stops
     updating a draft once you approve, so it could only be out of date, and Open in
     Claude starts from the PR itself.

The menu-bar title counts 🔴 and 🟡 rows, plus `new` for new reviews that aren't
already counted by a 🔴 dot (a pod mate's).

PRs for the same Jira ticket in one section show as one group: sub-tasks under
their parent (an epic never groups its children), and PRs in several repos that share
a ticket key. The group takes its most urgent PR's dot and counts its PRs
by state (`WS-5769 · 2 PRs: 2 needs you · Record rejections on the parent form`); its
submenu lists each PR, with its repo, and that PR's own submenu. Parents are looked
up with `acli` and cached for a week (`[jira]` in the config; `cli = ""` turns the
lookup off).

Holding ⌥ turns a colored row into **Dismiss**: it loses its dot until something newer
happens on the PR. The rules live in `triage/priority.py`, which the menu, the
watcher's notifications, the status files and the personal readouts all share.

A review draft (`<KEY>-<repo>.md`) holds only the readable part of the review: summary,
typed issues, decisions, gates and acceptance criteria. The reviewer's evidence and the
verifier's table go to Claude's copy in `notes/<KEY>-<repo>.md` beside it.

Review drafts and follow-up reports open as rendered pages in your browser
(click the row; via `review/view_draft.py`; nothing leaves your machine). The page's
**Discuss with Claude** button opens a Claude Code session (iTerm, or Herdr) primed on that
draft, once you register the `prdigest://` link handler: run `url-handler/install.sh`
(`--remove` to undo).

To question specific comments, click **Ask** beside a proposed comment or the verdict, or
select any text and click **Ask about this**, and type. **Send N questions to Claude** at the
bottom sends them all to one session on that draft (`review/ask.py`). Unsent questions
survive a reload. It needs the page helper: `review/page_server.py install`.

Each refresh also writes `output/status/`: an `index.md` and one file per PR stating
its section, its menu part, its priority, the reason, and the facts behind it, so a Claude session can start from
them. The menu's Open in Claude items point the session at that file.

**Notifications** come only for PRs that turn red or yellow, one per PR. The title
says what set it off, naming who and the ticket (`🟡 Mykal approved ABC-123`,
`🔴 Woods requested changes on ABC-123 with 2 comments`); the body says where the PR
stands now, approval tally included, then what was said. A distinct chime plays for
red and a softer one for yellow
(`[notify] red_sound` / `yellow_sound`, played with `afplay`). All of a tick's events
on a PR make one notification; later activity at the same or a lower color only
updates the menu, and a PR pops up again only when it rises (yellow → red) or after
its row clears. Approvals and activity on PRs you haven't engaged with never pop up.
**A new review you owe pops up once**, in its color (`🟢 Mykal asked you to review
ABC-123`, or `🟢 Review Woods's ABC-123` for a teammate's PR that doesn't request
you), and opens the PR; with `[review] auto_draft` on, it waits for the draft and
opens that instead. It's withdrawn once you review, the PR closes, you're removed as
a reviewer, or (a teammate's PR) it stops waiting on you. The first time the watcher
runs this, every review already owed is recorded without a popup. A notification only links to something that exists:
clicking one of your PRs' opens a Claude session on its comments (a
`prdigest://respond` link, so it needs the link handler above). A follow-up or
mention waits until Claude's drafted replies are written, then opens them as a page;
if the drafts don't come within 30 minutes it goes out linking to the comment on
GitHub. A re-request on its own opens the review draft, or the PR when it has none. Every notification the
watcher sends is logged to `~/.cache/pr-digest/watcher.log`.

**Comments on your PRs come with Claude's take.** Each comment newly waiting on you
(an open thread whose last word isn't yours, a top-level comment, or a change request's
body) gets read by Claude against the PR's code (`[models] followup`), unless an auto-fix
is working on it. Claude takes a stance: it answers a question, agrees to a change,
pushes back with the reason, or says it needs your call and what to decide, and writes a
suggested reply. The PR's row shows "Claude is drafting replies" with no dot until
they're written; then the dot and the popup arrive together, and the popup opens a
Claude session on the PR. In the menu each comment's line ends with Claude's stance
("Claude agrees to change it"), the row opens the write-up, and "Go through
these with Claude" starts a session that already has every take. The menu never posts a
reply. The write-up's page has **Send this reply**, which posts exactly the text it shows,
except when Claude agrees to a change: a reply promising a change nobody has made goes
out from the Claude session, together with the change.

**Auto-fix: the mechanical comments on your PRs** (`[autofix]`, `dry_run` on by
default: it stops before the commit). It takes a labeled nit or suggestion, or an
unlabeled comment that proposes a concrete code change (a suggestion block, or code it
names with a word like "use", "rename" or "drop"); blocking comments never qualify.
Claude rates each one's category (bug, design, convention, readability, test gap,
question, nit) and effort from 1 (mechanical) to 5 (needs your call), and only effort up
to `max_effort` (default 1), with Claude agreeing, goes on to the change. Claude's
self-rated confidence is kept on the job but decides nothing. It can delete a file when the comment asks. The comment's menu
line leads with that rating ("Convention · effort 1 · …"). If the PR's own Playwright
specs already fail without the fix, the stop says so instead of blaming the fix
(`watcher/autofix.py`).

**Routine responses settle themselves** (`[watcher] auto_settle`, shadow by default).
Each response is classified: done, agreed but not pushed yet, deferred, pushback, a
question back, partly done, done differently, or a plain acknowledgement. Only pushback,
questions, partial or different fixes, deferrals and changes you didn't ask for reach
you as a dot and a popup. On someone else's PR your top-level comments count as asks
too: the author's answer to them, an @mention of you that answers them, or a push after
them starts a check of the whole PR (watcher/settle.py), and so does a re-request on a
PR you approved on an older commit. The check judges every ask of yours against the
author's commits since your approval, and lists anything else those commits changed.
Commits that are only merges don't count as the author's code: merges from the base
branch, and GitHub's own squash or merge commit of a PR that has the required approvals
and no change request there (`settle.own_commits`). When everything is done exactly as
asked, nothing else changed, and no other reviewer's change request or blocking comment
is open, it re-approves; so does a re-request whose new commits are only merges ("only
merged #9564, no code of their own"), citing the merged PR. In shadow mode it posts
nothing: the PR stays under Replies to you as **Re-approve**, its popup opens Claude's
page, and the page's ✅ Re-approve posts the exact text shown (`watcher reapprove`, which
re-reads the PR first). The row says whether the author replied or only pushed ("pushed
2 commits of their own, no reply"), and a push opens only the new commits.
On your own PRs a reviewer's "thanks" or "sounds good" after your
answer stops counting as a comment to answer ("Would have cleared"; "on" resolves the
thread). A popup whose PR keeps needing you but for a different reason is replaced
quietly with the new text, and records of popups older than 14 days are forgotten.

**The shadow log: would it have done what you did?** (`[watcher] shadow_log`, on.) While
auto-settle runs in shadow and auto-fix in dry run, every decision they make is logged
as a prediction: a re-approval, an auto-fix (the files and commit it would make), clearing
a reviewer's "thanks", and each time either held back and left it to you. Every tick the
watcher reads those PRs and records what you actually did, by hand or through a Claude
session, and whether it matched: match, partial, mismatch, missed (you did what it held
back from), agreed (you also left it), or inconclusive (the PR moved or closed first, or a
week passed). An auto-fix that stopped before its assessment (the commented file changed
since the comment, the thread was already answered) isn't a prediction, so it's logged as a
skip and listed under "Never judged" with its reason. It lives in `output/shadow/`
(git-ignored): `ledger.jsonl` (append-only), `open.json` (still waiting) and `report.md`,
which `bin/watcher shadow-report` rewrites and the menu's footer line ("Shadow log: 3 same
as you · 1 different · 2 waiting · 2 never judged") opens.
Read it before turning `auto_settle` on or `[autofix] dry_run` off (`watcher/shadow.py`).

**Red stays, the rest slide away.** A red notification is an alert that stays on
screen, sent through the PR Digest Alerts app; yellow and green are banners that slide
away into Notification Center.

**A notification goes away once it's done.** The watcher re-checks every PR with a
notification out on every tick, and takes the notification out of Notification Center
once the thing it asked for is done, wherever you did it (the menu, a Claude session,
github.com): your PR has nothing left to answer, you answered a follow-up or mention,
you reviewed a PR you owed a review, an auto-fix that escalated was answered, or the
PR merged or closed. Clicking a notification or a menu link doesn't count as done by
itself. A stale wait (🟡, time to nudge someone) stays until the review arrives. The
menu refetches at the same moment, so its row goes too. Each withdrawal is logged to
`~/.cache/pr-digest/watcher.log` (`withdrew popup: …`), and what's out is recorded in
`state/watcher/popups.json` (`watcher/popups.py`).

**FYI (⚪): news that asks nothing of you.** Someone approved your PR with no comment,
or with praise only ("LGTM 🚀"; anything that might ask for something keeps its usual
handling, and Claude judges the unclear ones with `[models] fyi`); one of your PRs
became Ready; or a review you owed is no longer needed because the PR merged or closed
or you were removed as a reviewer. Each gets one slide-away banner with no sound and a
⚪ row below the action rows. Opening the menu marks the rows seen and takes their
banners out of Notification Center; they're gone the next time you open it (at least
10 seconds later). They're stored in `state/watcher/fyi.json` (`watcher/fyi.py`) and
never count in the title.

### Automatic review drafts

With `[review] auto_draft = true`, the watcher's tick also runs `review/auto_draft.py`:

- **Every review you owe gets a draft,** in the order the review list ranks them, with
  no limit on how many run at once. A PR that already has the required approvals gets
  none, unless its author is in `[triage] pod`.
- **The dot and the notification wait for the draft.** While it's being written the
  PR is an undotted row under its review section (`First review (Claude is drafting it)`), and its
  submenu shows the run. Then it moves to its priority section, and
  one notification opens the draft as a page. If the draft fails, or isn't ready after
  `fallback_minutes` (45), the dot and notification come anyway with `draft failed` or
  `no draft`.
- **New commits update the draft.** A merge from the base branch that changes nothing in
  the PR's own diff leaves the draft current. Other new commits mark it `draft outdated`
  (`draft outdated, last update failed` when the previous update didn't finish)
  and, once the author has stopped pushing for `quiet_minutes` (10), an update review
  covers only what changed (`review/interdiff.py`, `review/update_review.py`): each
  earlier finding addressed or not, each open review comment on the changed lines, and
  any new issue, at the top of the draft. When the change passes `update_max_share` of
  the PR's changed lines, or touches a file the draft never saw, a full review runs
  instead. The row goes back to `draft ready` with no second notification.
- **A story's PRs get checked against each other.** When two or more PRs you owe a
  review on fold under one 📘 row (a story's sub-tasks, or one ticket across repos) and
  every one has a draft for its current head, one Sonnet run (`review/story_rollup.py`,
  `[models] rollup`) reads the drafts and both sides of each place the PRs meet: fields,
  endpoints, enum values, what one removes and another still calls. It writes a verdict
  (`contract ✅` agree, `❌` disagree, `❔` can't tell) and the land order. It doesn't
  review the PRs again. The 📘 row shows the verdict and opens one page: the
  check first, then one section per PR with its brief and a link to its own draft page,
  where you approve and post as before. **Approve both PRs** (or all N) at the top of that page
  approves every PR at once, each with the review body and comments its draft proposes,
  shown in full with a checkbox per comment (`review/story_approve.py`). It is held back,
  with the reason, when a PR has a blocking finding or can't be approved from its draft,
  or when the PRs disagree. A new push re-runs the check once the drafts are
  current again; a PR whose draft failed is listed as not covered instead of holding it
  back. The row's submenu has the Jira link and "Re-run the contract check". State is in
  `state/rollups/<KEY>.json`, the page in `<drafts_dir>/<KEY>-rollup.md`.
- `bin/watcher drafts --dry-run` says what a pass would start; `bin/watcher status`
  counts the drafts by state; `state/drafts/<repo>#<n>.json` holds each PR's
  scheduling state and `state/reviews/<repo>#<n>.json` what its draft reviewed.

### A batch of PRs at once

When someone hands you a list of PRs to review, `bin/review-batch` sorts them by what
their drafts say: ✅ no findings, 🟦 nits only, 💬 discuss (an open suggestion or
decision), 🟥 changes needed (an open blocking finding), ⏳ reviewing, 👍 you approved,
⚫ closed. Every open finding, nits included, is listed under its PR in the reviewer's
words, and each drafted PR links its draft page. It starts a review (`menubar.sh --review`) only for a PR whose draft is
missing or out of date, and calls no model itself.

```bash
bin/review-batch < pasted.txt            # every GitHub PR link (or repo#n) in the text
bin/review-batch --no-start <url> ...    # report only
```

In a Claude session, `/review-batch` with the pasted list runs it and shows the output as is.

### Briefs: the human-readable cut of a draft

A draft holds everything the review process needs (issues with evidence, gates, acceptance
criteria, what the reviewer read). What you're shown is its **brief** (`review/brief.py`,
written to `output/briefs/<draft>.md`): what the Jira ticket asks for in a few sentences
(the draft's "The ticket" section, first on the page, above the post panel), the TL;DR, the Summary, and "What I propose", the
proposed action (unnumbered) and the exact comments to post, numbered from 1. An update review writes a new proposal for
its head: request changes while anything blocking is open, else approve, with the comment
for each issue still open. (A draft updated before it did that shows what's still open and
the earlier comments that still hold.) The draft page (a menu
row, review-batch links) renders the brief with a Full draft link; the Herdr viewer beside
a session (`bin/show-draft`, Open in Claude) shows the brief too.

In Herdr, Cmd-clicking one of those draft links shows the brief in the file-viewer beside
the terminal (Herdr can't render the HTML page). That's the `review-page` mod in
`herdr-mods/`; `herdr-mods/install.sh` links it into Herdr and puts its handler first.

Other people's comments on PRs you haven't engaged with never appear. Bots (GitHub
Apps, `*[bot]` logins, and the `bots` list in `~/.config/pr-digest/config.toml`) never
count as someone waiting on you.

The menu **opens instantly** — it renders from a local cache, never blocking on
the network. Opening it (and an **hourly** timer) kicks off a detached
background fetch (at most every 5 minutes; a full triage takes about a minute);
the icon shows a **refresh spinner** while that runs, then the count and list
update in place. So you get a snappy menu *and* fresh data.

```bash
brew install --cask swiftbar

# Point SwiftBar at this repo's plugin folder, then launch it
# (use the absolute path to your clone — run `pwd` inside the repo)
defaults write com.ameba.SwiftBar PluginDirectory "$(pwd)/swiftbar-plugins"
open -a SwiftBar
```

On first launch SwiftBar may ask you to **choose the plugin folder** — pick
`pr-digest/swiftbar-plugins`. (macOS sandboxing means the folder sometimes has
to be granted through the picker, not just the `defaults` command above.)

It reuses the same `.env` token as the CLI, so no extra setup. The plugin
(`swiftbar_plugin.py`, launched by `swiftbar-plugins/prdigest.1h.sh`) shares the
fetch code in `gh_prs.py`.

The triage lives in `triage/` (`reviews.py` for reviews you owe, `mine.py` for your
own PRs); its knobs are under `[triage]` in the config.

The other menu bar tool in the plugin folder,
[`claude-heartbeat/`](claude-heartbeat/), shows whether each Claude Code session is
working, stalled, or idle. Run `claude-heartbeat/install.sh` once.

**Reading the icon:**

| Menu bar | Meaning |
|---|---|
| `✓` | Nothing is your move. |
| `🔴2 🟡1 🟢2` | PRs per color: 2 need you now, 1 has waited a while, 2 are new. |
| `🔴2 🟡1` 🔄 (spinner) | Refreshing in the background — the counts and list stay visible. |

**Refresh now** re-fetches on demand.

State lives in `state/` (git-ignored); `cache.json` holds the last fetched triage
so the menu can draw instantly.

> The SwiftBar plugin handles the live view; it does **not** write to
> `digests/`. The dated digest files stay the job of the CLI / launchd schedule
> below, so you keep both a glanceable menu and a daily archived record.

## Scheduling

The CLI deliberately has **no built-in scheduler** — run it once and let your
OS schedule it. (SwiftBar self-refreshes, so this section is only needed for the
dated `digests/` file archive.)

### cron (Linux / macOS)

Run once each weekday morning at 9:00. Edit your crontab with `crontab -e`:

```cron
0 9 * * 1-5  cd /path/to/pr-digest && GITHUB_TOKEN=ghp_xxx ./run >> cron.log 2>&1
```

The `./run` wrapper `cd`s to its own directory and activates `.venv`, so it
works regardless of cron's working directory. If you keep your token in `.env`
you can drop the inline `GITHUB_TOKEN=` (the script loads `.env` itself).

### launchd (macOS, recommended alternative)

macOS prefers `launchd`. Save this as
`~/Library/LaunchAgents/com.example.pr-digest.plist` (replace the
`/path/to/pr-digest` paths with your clone), then load it with
`launchctl load ~/Library/LaunchAgents/com.example.pr-digest.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.pr-digest</string>

  <key>ProgramArguments</key>
  <array>
    <string>/path/to/pr-digest/run</string>
  </array>

  <key>EnvironmentVariables</key>
  <dict>
    <key>GITHUB_TOKEN</key>
    <string>ghp_xxx</string>
  </dict>

  <!-- Weekdays (1=Mon … 5=Fri) at 09:00. launchd uses one dict per day. -->
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
  </array>

  <key>StandardOutPath</key>
  <string>/path/to/pr-digest/cron.log</string>
  <key>StandardErrorPath</key>
  <string>/path/to/pr-digest/cron.log</string>
</dict>
</plist>
```

## Error handling

The tool exits non-zero with a clear message on:

- **Missing token** — tells you to set `GITHUB_TOKEN` and which scope it needs.
- **Auth failure (401)** — token invalid or expired.
- **Forbidden (403)** — token missing the required scope.
- **Rate limit** — reports when the limit resets.
- **Network errors** — surfaces the underlying problem.

## Files

| File | Purpose |
|---|---|
| `gh_prs.py` | Shared fetch/auth logic (used by both front-ends). |
| `pr_digest.py` | The CLI — prints the digest and writes the dated file. |
| `claude_run.py` | Every headless `claude -p` run: its environment, launch, and reading its answer. |
| `gitfetch.py` | `git fetch` into a shared local clone, one job at a time. |
| `swiftbar_plugin.py` | The SwiftBar menu: fetch, sort into sections, render. |
| `review/review_pr.py`, `bin/review-pr` | Runs the reviewer and verifier agents and saves the draft. |
| `review/auto_draft.py`, `review/interdiff.py`, `review/update_review.py`, `review/record.py` | Automatic drafts and their updates on new commits; the per-PR record of what was reviewed. |
| `review/batch.py`, `bin/review-batch` | Sorts a pasted batch of PRs into no findings / nits only / discuss / changes from their drafts. |
| `herdr-mods/` | Herdr mods (`review-page`) and `install.sh`, which links them into `~/.config/herdr-app/mods`. |
| `review/ask.py` | The page's Ask buttons, and sending all the questions to one Claude session. |
| `review/view_draft.py`, `url-handler/` | Draft pages in the browser + the `prdigest://` handler for Discuss with Claude. |
| `status_report.py` | Writes `output/status/` on each menu refresh: one plain-text file per PR saying where the menu put it and why, plus `index.md`, for Claude sessions to read. |
| `triage/` | Whose move is it: reviews you owe (`reviews.py`), your PRs waiting on you (`mine.py`). |
| `swiftbar-plugins/prdigest.1h.sh` | SwiftBar launcher (hourly + refresh-on-open). |
| `review-drafter/` | Review actions behind the menu's Review with Claude rows (see its README). |
| `claude-heartbeat/` | Claude session status menu + hook (see its README). |
| `swiftbar-plugins/claude-heartbeat.5s.sh` | Launcher for the heartbeat menu. |
| `run` | Wrapper for cron/launchd (activates venv, fixes cwd). |
| `requirements.txt` | `requests`, `python-dotenv`. |
| `.env.example` | Template — copy to `.env`. |
| `docs/` | README screenshots. |
| `digests/`, `state/`, `output/` | Generated output, menu and watcher state, draft pages (git-ignored). |

## Pages and the prdigest:// links

The menu posts one thing: **Approve** (or **Re-approve**), above Dismiss in the submenu of
a PR someone answered you on or a review you owe. It is green and clickable only when
Claude recommends approving and there's nothing left to read: every comment of yours is
settled with no pushback, or the review draft for this commit is clean. Changes you didn't
ask for don't hold it; they are listed above it. Otherwise it is grey and says why ("read
the drafted reply first", "your approval still counts"). Hovering shows the text it posts,
and the click re-reads the PR first, so a push since then posts nothing.

Everything else that posts lives on a page that shows the exact text first: **Send this
reply** for a drafted reply, the same **Approve** / **Re-approve**, and **Post review** on a
coworker's review draft.

**Approve, at the top of a coworker's review draft.** With nothing open in the draft it
posts a plain approval: no comments, no body. With findings, there is no
Approve button until **Prepare comments to post** has written the comments and the page
shows their text; **Approve with N comments** then posts the ones you ticked, or all of
them if you ticked none. The button then turns
into **✓ Approved**, linked to the review, or says why it didn't post. The PR leaves your
reviews in the menu right away and its notification is withdrawn. The click goes to a
small helper on this machine (`review/page_server.py install`, started by launchd per
click); without it, the browser asks to open the link handler app instead. A draft with a blocking finding has no such button; use the verdict picker below.

**Posting a review from its draft.** A review draft is written for you, so its page
first offers **Prepare comments to post**: one Claude run (`[models] followup`, about a
minute) rewrites each finding as the comment the author reads and reopens the page. Each
comment then shows its exact text with a checkbox; pick a verdict (it suggests Request
changes when a blocking comment is ticked) and **Post review** posts one review of just
the ticked comments, inline where GitHub can anchor them and in the body otherwise. It
refuses if the PR moved since the draft or the prepared comments changed. A draft of
your own PR has no panel (`review/post_review.py`). Their `prdigest://` links are checked before anything
posts. A send link carries the hash of the shown text, and nothing posts if the reply
changed since. Every posting link is also signed for its exact target (an HMAC keyed by
`state/page_token`; delete that file to void every link already rendered), approve
re-reads the PR and approves only if it's still ready on the commit and wording the page
showed, and a double click posts once. Pages escape any HTML quoted from a comment and
allow no network and no script but their own. See `review/view_draft.py`.

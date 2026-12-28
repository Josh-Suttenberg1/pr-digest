#!/usr/bin/env python3
"""SwiftBar plugin: the one PR menu. Each PR gets one row with a priority dot.

Output follows the SwiftBar/xbar plugin protocol:
  * lines before the first `---` become the menu bar title
  * lines after it become the dropdown

Run by the launcher in swiftbar-plugins/prdigest.1h.sh (hourly + on open).

Every PR is classified once by triage/priority.py, which gives it a section, a color
(🔴 act now, 🟡 act soon, 🟢 new, ⚪ no action needed, or no dot) and the reason in
words. Each row reads `<dot> <ticket> · <what happened> · <PR title>`; a grey legend
at the top explains the dots. Sections, top to bottom:
  1. My PRs — every open PR you author (triage/mine.py), under the sub-headers
     Needs you, Waiting on others and Ready. The submenu says why it has its dot,
     where review stands (approvals with dates, change requests and whose move
     each is, who hasn't reviewed), every comment to answer by kind and linked to its
     thread, and a Claude session to work through them. GitHub drafts with nothing to
     answer collapse into one submenu.
  2. Other PRs — everyone else's PRs, under two sub-headers and a collapsed submenu:
     - Needs you: follow-ups (others' PRs you reviewed where someone responded — a
       re-request, or replies / code changes under your comments — and any PR where
       someone @mentioned you; the watcher drafts a reply to each, and the submenu
       lists every response with its own drafted reply and actions) together with
       reviews you owe (PRs you haven't reviewed, or whose review of yours was
       dismissed, with the review draft's status and actions, run through
       review-drafter/menubar.sh, which calls bin/review-pr), most severe first.
     - Waiting on others: PRs you left comments on whose author hasn't responded.
     - Done for you: ✅, what pr-digest did on its own today (auto-fixes it pushed,
       watcher/autofix.py, and automatic re-approvals), each with its proof in the
       submenu. Never counted; ⌥ dismisses it, and it's gone the next day.
     - FYI: ⚪, things to know that ask nothing of you (watcher/fyi.py): an approval
       with no comment or only praise, a PR of yours that became Ready, a review you
       owed that's no longer needed. Never counted; gone the next time the menu
       opens after you've seen it.
     - Already 2+ approvals (N): ⚪, others' PRs that already have the required
       approvals (`[watcher] required_approvals`) and no change request, whether or
       not GitHub still requests you. Never counted.
     - Nothing needed (N): ⚪, every other open PR the GitHub searches or the triage
       turned up, with what happened in words (parked, you approved, drafts). Never
       counted.
  A PR of yours with auto-fixes in flight, stopped or dry-run lists them in its
  submenu under Auto-fix, with each step's outcome.

Each PR appears in exactly one place. Inside a sub-header rows go red, yellow, green,
then no dot. The menu-bar title counts red and yellow PRs (`🔴2 🟡1`), or shows ✓.
Holding ⌥ turns a colored row into Dismiss: it loses its dot until something newer
happens on the PR.

Cache-first, so the menu opens instantly. A render reads the last-known result from a
local cache and prints it immediately (no network), then — if the cache is older than
REFRESH_TTL — kicks a detached background fetch. That fetch runs the triage, updates
the cache and pokes SwiftBar to redraw. While a fetch is in flight the icon shows a
refresh glyph and the counts stay visible. Review status (running / failed / draft)
and follow-up jobs are read from local files at render time, so they are always
current.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_DIR))

import settings  # noqa: E402
from triage import priority, qa  # noqa: E402
from watcher import approval  # noqa: E402
LAUNCHER = REPO_DIR / "swiftbar-plugins" / "prdigest.1h.sh"
PLUGIN_ID = "prdigest.1h.sh"  # unique id for swiftbar://refreshplugin
REVIEW_MENU = REPO_DIR / "review-drafter" / "menubar.sh"   # review actions backend
REVIEW_STATE = REPO_DIR / "review-drafter" / "state"       # inflight-/phase-/fail-<key>
REVIEW_INDEX = REPO_DIR / "state" / "reviews"              # <repo>#<n>.json per review
WATCHER = REPO_DIR / "bin" / "watcher"
TITLE_MAX = 60

# Refetch when the cached data is older than this (seconds). A full triage takes about
# a minute, so this also keeps a menu held open from re-running it back to back.
REFRESH_TTL = 300
# A fetch running longer than this is presumed dead (crashed child); its in-flight
# marker is cleared so the spinner can never wedge permanently.
MARKER_TTL = 600

# --------------------------------------------------------------------------- #
# State: a per-plugin dir holding cache.json and the in-flight marker.
# --------------------------------------------------------------------------- #
def state_dir() -> Path:
    """The repo's state/ folder, however the plugin was started. SwiftBar passes its own
    per-plugin folder (SWIFTBAR_PLUGIN_DATA_PATH), which the watcher, run by launchd,
    never sees; following it would give the menu one cache.json and the watcher's
    refetches another, so a row resolved elsewhere would stay until the menu's own
    copy went stale."""
    directory = REPO_DIR / "state"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def load_cache() -> dict | None:
    path = state_dir() / "cache.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (ValueError, OSError):
        return None


def save_cache(payload: dict) -> None:
    payload = {**payload, "fetched_at": datetime.now(timezone.utc).isoformat()}
    try:
        tmp = state_dir() / "cache.json.tmp"
        tmp.write_text(json.dumps(payload, default=str), encoding="utf-8")
        os.replace(tmp, state_dir() / "cache.json")
    except OSError:
        pass


# Where a PR sits in the review list once you've given that verdict; a plain comment
# leaves the placing to the next fetch.
_AFTER_VERDICT = {"APPROVE": "done", "REQUEST_CHANGES": "author"}


def mark_reviewed(pr_url: str, event: str) -> bool:
    """Move a PR you just reviewed out of the cached reviews you owe, so its row changes
    before the next fetch confirms it. True when the cache changed. `fetched_at` stays:
    this isn't fresh data."""
    cache, bucket = load_cache() or {}, _AFTER_VERDICT.get(event)
    owed = (cache.get("reviews") or {}).get("needs_you") or []
    url = pr_url.rstrip("/")
    hit = [r for r in owed if (r.get("pr_url") or "").rstrip("/") == url]
    if not hit or not bucket:
        return False
    cache["reviews"]["needs_you"] = [r for r in owed if r not in hit]
    cache["reviews"][bucket] = hit + (cache["reviews"].get(bucket) or [])
    tmp = state_dir() / "cache.json.tmp"
    tmp.write_text(json.dumps(cache, default=str), encoding="utf-8")
    os.replace(tmp, state_dir() / "cache.json")
    return True


def cache_age(cache: dict | None) -> float | None:
    if not cache or not cache.get("fetched_at"):
        return None
    try:
        when = datetime.fromisoformat(cache["fetched_at"])
        return (datetime.now(timezone.utc) - when).total_seconds()
    except ValueError:
        return None


# --- in-flight marker: the single source of truth for the spinner --------- #
def marker_path() -> Path:
    return state_dir() / "fetching"


def set_marker() -> None:
    try:
        marker_path().write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    except OSError:
        pass


def clear_marker() -> None:
    try:
        marker_path().unlink(missing_ok=True)
    except OSError:
        pass


def is_fetching() -> bool:
    """True only while a fetch is actually running. Self-heals if it dies."""
    path = marker_path()
    if not path.exists():
        return False
    try:
        started = datetime.fromisoformat(path.read_text(encoding="utf-8").strip())
        age = (datetime.now(timezone.utc) - started).total_seconds()
    except (ValueError, OSError):
        clear_marker()
        return False
    if age > MARKER_TTL:
        clear_marker()
        return False
    return True


# --------------------------------------------------------------------------- #
# Fetching (network) — only in the detached --fetch child, or inline on the very
# first render when there's no cache yet.
# --------------------------------------------------------------------------- #
_HEAVY = ("timeline", "issue_comments", "author_reviews", "draft", "teams", "me")


def _slim(st: dict) -> dict:
    """A triage record without the raw GitHub payloads it was built from."""
    return {k: (str(v) if isinstance(v, Path) else v)
            for k, v in st.items() if k not in _HEAVY}


def review_drafts(org: str) -> list[dict]:
    """The local review drafts bin/review-pr has written, in the shape the triage
    takes: pr_url, path, draft_head, blocking."""
    out = []
    for path in sorted(REVIEW_INDEX.glob("*.json")):
        try:
            idx = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not (idx.get("repo") and idx.get("number")):
            continue
        out.append({
            "pr_url": f"https://github.com/{org}/{idx['repo']}/pull/{idx['number']}",
            "path": idx.get("story") or idx.get("draft") or "",
            "draft_head": idx.get("head") or "",
            "blocking": bool((idx.get("counts") or {}).get("blocking")),
        })
    return out


def collect() -> dict:
    """Everything the menu shows, from GitHub. Raises on failure."""
    from gh_prs import collect_prs, get_token, load_env
    from triage import reviews as R

    cfg = settings.load()
    me = cfg.get("me") or R.me_login()
    if not me:
        raise RuntimeError("Set `me` in ~/.config/pr-digest/config.toml")
    reviews = R.review_triage(me, review_drafts(cfg.get("org") or R.ORG))
    for st in reviews["needs_you"]:
        st.setdefault("tier", R.TIER_FIRST)
    ordered_needs = R.ranked(reviews["needs_you"]) if reviews["needs_you"] else []
    mine_rows = mine_rows_with_tickets(me, cfg)
    load_env()
    legacy = collect_prs(get_token())
    from triage import jira
    from triage import priority as P
    titles = [r.get("title") or "" for r in mine_rows]
    titles += [st.get("title") or "" for bucket in reviews.values() for st in bucket]
    keys = {m.group(0) for t in titles for m in [P.TICKET_RE.search(t)] if m}
    return {
        "me": me,
        "reviews": {
            "needs_you": [_slim(st) for st in ordered_needs],
            **{b: [_slim(st) for st in reviews[b]]
               for b in ("author", "well_approved", "done", "unreadable")},
        },
        "mine": mine_rows,
        "legacy": legacy,
        "groups": jira.groups(keys, cfg),
        "error": None,
    }


def write_status(data: dict) -> None:
    """Refresh output/status/ (see status_report.py) from freshly fetched data."""
    try:
        import status_report
        required = _required_approvals()
        people = _people(fetch=True)
        status_report.write(build_sections(data, _followup_jobs(), load_dismissed(), required,
                                           people, prio=_priority_settings(),
                                           autofix_jobs=_autofix_jobs(),
                                           drafts=_draft_states(data),
                                           approval_needs=_approval_needs(),
                                           settle=_settle()),
                            data, people, required=required)
    except Exception:  # noqa: BLE001 — the status files must never break the menu
        pass


def fetch_and_cache(trigger_redraw: bool) -> None:
    try:
        data = collect()
        save_cache(data)
        write_status(data)
    except Exception as exc:  # noqa: BLE001 — keep the last good data, show why
        prev = load_cache() or {}
        prev.pop("fetched_at", None)
        msg = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        save_cache({**prev, "error": msg})
    finally:
        clear_marker()
    if trigger_redraw:
        trigger_refresh()


def trigger_refresh() -> None:
    try:
        subprocess.Popen(
            ["open", "-g", f"swiftbar://refreshplugin?plugin={PLUGIN_ID}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def kick_background_fetch() -> None:
    """Spawn a fully detached `--fetch` so the menu render returns now."""
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--fetch"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Sorting the fetched data into the three sections (pure: no I/O)
# --------------------------------------------------------------------------- #
PARKED_TIER = priority.PARKED_TIER


def _key(url: str) -> str:
    """`processservice#833` from a PR url."""
    parts = url.rstrip("/").split("/")
    return f"{parts[-3]}#{parts[-1]}"


def mine_activity(row: dict) -> str:
    """When someone last acted on your PR: the newest change request, open-thread
    comment, or unanswered comment (ISO timestamp, "" when none)."""
    stamps = [b.get("at") or "" for b in row.get("blockers") or []]
    stamps += [t.get("last_at") or "" for t in row.get("threads_waiting") or []]
    stamps += [c.get("at") or "" for c in row.get("unanswered_comments") or []]
    return max(stamps, default="")


def _priority_settings() -> dict:
    """[priority], plus `pod` from [triage]: whose PRs are red reviews from the start."""
    try:
        cfg = settings.load()
        return {**cfg["priority"], "pod": list(cfg["triage"].get("pod") or [])}
    except Exception:  # noqa: BLE001
        return {"stale_after_days": 2, "max_engaged_for_stale": 1, "pod": []}


def _group_key(e: dict, groups: dict[str, dict]) -> str:
    key = priority.ticket(e.get("title") or "", e["url"])
    return (groups.get(key) or {}).get("key") or key


def grouped(entries: list[dict], groups: dict[str, dict]) -> list[dict]:
    """`entries` (already in menu order) with every set of two or more PRs that share a
    group key (their ticket's Jira group, or the ticket itself) replaced by one group
    entry at the place of its first, most urgent, child: {"kind": "group", "key",
    "summary", "label" ("story · 2 sub-tasks", or "2 PRs" for one ticket across
    repos), "children" (each with its `tree` marker, ├ or └), "color" (the most severe
    child's), "group" (the first child's sub-header), "url", "title",
    "waiting_since"}."""
    buckets: dict[str, list[dict]] = {}
    for e in entries:
        buckets.setdefault(_group_key(e, groups), []).append(e)
    out, seen = [], set()
    for e in entries:
        g = _group_key(e, groups)
        if g in seen:
            continue
        seen.add(g)
        kids = buckets[g]
        if len(kids) == 1:
            out.append(e)
            continue
        first = priority.ticket(kids[0].get("title") or "", kids[0]["url"])
        info = groups.get(first) or {}
        summary = info.get("summary") or _title(kids[0])
        # A parent of sub-tasks, or one ticket whose PRs span several repos.
        parent = any(priority.ticket(k.get("title") or "", k["url"]) != g for k in kids)
        label = (f"{info.get('type') or 'ticket'} · {len(kids)} sub-tasks" if parent
                 else f"{len(kids)} PRs")
        out.append({"kind": "group", "key": g, "summary": summary, "label": label,
                    "children": [{**k, "tree": "└ " if i == len(kids) - 1 else "├ "}
                                 for i, k in enumerate(kids)],
                    "color": max((k.get("color") for k in kids), key=priority.rank),
                    "group": kids[0].get("group"), "url": kids[0]["url"],
                    "title": f"{g} {summary}",
                    "waiting_since": min((k.get("waiting_since") or "~" for k in kids))})
    return out


def build_sections(data: dict, followup_jobs: list[dict],
                   dismissed: dict[str, str] | None = None, required: int = 2,
                   nick: dict[str, str] | None = None, now: datetime | None = None,
                   prio: dict | None = None, autofix_jobs: list[dict] | None = None,
                   drafts: dict[str, dict] | None = None,
                   approval_needs: dict[str, dict] | None = None,
                   settle: dict | None = None) -> dict:
    """Sort cached data into the menu's sections through triage/priority.py.

    Returns {"mine", "mine_drafts", "followups", "owed", "other", "others_needs",
    "others_waiting", "approved", "nothing", "done": [entry], "counts": {color: n}, "title": str,
    "count": int}. `done` is Done for you (priority.done_for_you): today's auto-fixes
    (`autofix_jobs`, watcher/autofix.py) and automatic re-approvals, never counted.
    Your PRs' entries carry their auto-fix jobs. `others_needs` is the follow-ups and
    reviews you owe together; `others_waiting`, `approved` and `nothing` split `other` by
    its group.
    An entry is a priority.classify result (url, title, section, color, reason, why,
    waiting_since, activity_at, dismissed, row | st, jobs).

    What the menu draws (`render_menu`), each list with PRs that share a Jira group
    (data["groups"], triage/jira.py) folded into one group entry (`grouped`):
    `replies` (follow-ups: someone answered you, re-requested you or mentioned you),
    `yours` (your PRs still in code review, GitHub drafts last), `review_done` (your PRs
    whose code review is done, by where each stands with QA), `new_reviews` and
    `older_reviews` (reviews you owe that arrived on the last priority.NEW_WORK_DAYS
    work days, newest first, and the rest, oldest first; each split into "pod", your
    pod mates' PRs, and "rest"), and `waiting_others` (others' PRs waiting on their
    author). `new_count` is the new reviews the title counts as `new`: not dismissed,
    and not already counted by their red or yellow dot.

    Each PR appears in exactly one section. My PRs go by group (Needs you, Waiting on
    others, Ready: priority.MINE_GROUPS), then as below. Inside a section
    rows go red, yellow, green, then no dot; inside a color the longest wait first,
    except Reviews you owe, which keeps reviews.ranked() order. GitHub drafts of yours
    with no dot collapse into `mine_drafts`. `dismissed` maps a PR url to the activity
    time it was dismissed at; the row loses its dot until something newer happens.

    `drafts` (PR url → {"state", "tooltip"}) is given while automatic review drafts
    are on (`_draft_states`): a review you owe shows its draft's state, and is an
    undotted notification ("Claude is drafting your review") until its draft is ready
    (priority.classify).

    `approval_needs` (PR url → watcher/approval.py `needs`, saved by the watcher;
    `_approval_needs`) is held against `followup_jobs` here, so a follow-up's entry
    says "Ready to approve" as soon as Claude's last verdict is in.

    `settle` ({"mode", "me", "acks"}, `_settle`) is watcher/followup.py's auto_settle
    mode and its ack records. Unless the mode is off, a reply on your PR that only
    acknowledges you isn't waiting on you, and shows in Done for you instead ("Would
    have cleared", or "Cleared" once the "on" mode resolved it).

    `title` is the menu-bar title (priority.title) and `count` the PRs it counts."""
    nick = nick or {}
    settle = settle or {"mode": "off", "me": data.get("me") or "", "acks": {}}
    now = now or datetime.now(timezone.utc)
    prio = prio or {"stale_after_days": 2, "max_engaged_for_stale": 1}
    reviews = data.get("reviews") or {}
    entries = priority.classify(
        data.get("mine") or [], reviews, followup_jobs, nick=nick, now=now,
        required=required, stale_after_days=prio["stale_after_days"],
        max_engaged=prio["max_engaged_for_stale"], dismissed=dismissed or {},
        autofix=autofix_jobs or [], pod=frozenset(prio.get("pod") or ()), drafts=drafts,
        approvals={url: approval.status(n, followup_jobs)
                   for url, n in (approval_needs or {}).items()},
        me=settle["me"], settle_acks=settle["mode"] != "off")

    ranked = {st.get("pr_url"): i for i, st in enumerate(reviews.get("needs_you") or [])}
    mine_rows = [e for e in entries if e["section"] == priority.MINE]
    mine_drafts = [e for e in mine_rows if e["row"].get("isDraft") and not e["color"]
                   and not e["dismissed"]]
    mine_rows = [e for e in mine_rows if e not in mine_drafts]
    mine_rows.sort(key=lambda e: e["row"].get("updated_at") or "", reverse=True)
    mine_rows.sort(key=lambda e: (priority.MINE_GROUP_ORDER.get(e.get("group"), 9),
                                  *priority.sort_key(e)))
    followups = sorted((e for e in entries if e["section"] == priority.FOLLOWUP),
                       key=priority.sort_key)
    owed = sorted((e for e in entries if e["section"] == priority.OWED),
                  key=lambda e: priority.sort_key(e, ranked.get(e["url"], len(ranked))))
    other = [e for e in entries if e["section"] == priority.OTHER]
    placed = {e["url"] for e in entries}
    for pr in data.get("legacy") or []:
        url = pr.get("url", "").rstrip("/")
        if url and url not in placed:
            placed.add(url)
            other.append(priority.other_entry(pr, data.get("me") or "", nick))
    other.sort(key=lambda e: (e.get("order", 9), e.get("title") or ""))
    # Other PRs → Needs you: follow-ups and reviews you owe together, most severe first;
    # inside a color follow-ups lead, then reviews in ranked order.
    others_needs = sorted(followups + owed, key=lambda e: (
        -priority.rank(e.get("color")), e["section"] != priority.FOLLOWUP,
        ranked.get(e["url"], len(ranked)), e.get("waiting_since") or "~"))
    others_waiting = sorted((e for e in other if e.get("group") == priority.WAITING),
                            key=lambda e: e.get("waiting_since") or "~")
    approved = [e for e in other if e.get("group") == priority.APPROVED]
    nothing = [e for e in other if e.get("group") not in (priority.WAITING, priority.APPROVED)]

    groups = data.get("groups") or {}
    mine_view = grouped(mine_rows, groups)

    def by_arrival(es: list[dict], newest_first: bool) -> list[dict]:
        """By when each landed on you, dismissed rows last."""
        es = sorted(es, key=lambda e: e.get("waiting_since") or "", reverse=newest_first)
        return sorted(es, key=lambda e: bool(e.get("dismissed")))

    def split_pod(es: list[dict]) -> dict:
        return {"pod": grouped([e for e in es if e.get("pod")], groups),
                "rest": grouped([e for e in es if not e.get("pod")], groups)}

    new_owed = [e for e in owed if e.get("new")]
    shown = mine_rows + followups + owed
    counts = priority.counts(shown)
    new_count = sum(1 for e in new_owed if not e.get("dismissed")
                    and e.get("color") not in priority.COUNTED)
    return {
        "replies": grouped(followups, groups),
        "yours": grouped([e for e in mine_rows if not e.get("qa")] + mine_drafts, groups),
        "review_done": grouped([e for e in mine_rows if e.get("qa")], groups),
        "new_reviews": split_pod(by_arrival(new_owed, newest_first=True)),
        "older_reviews": split_pod(by_arrival([e for e in owed if not e.get("new")],
                                              newest_first=False)),
        "waiting_others": grouped(others_waiting, groups),
        "new_count": new_count,
        "mine_view": mine_view,
        "mine": mine_rows,
        "mine_drafts": mine_drafts,
        "followups": followups,
        "owed": owed,
        "other": other,
        "others_needs": others_needs,
        "others_waiting": others_waiting,
        "approved": approved,
        "nothing": nothing,
        "done": priority.done_for_you(autofix_jobs or [], followup_jobs, nick, now,
                                      acks=_ack_items(entries, settle.get("acks") or {})),
        "counts": counts,
        "title": priority.title(shown, new_count),
        "count": sum(counts[c] for c in priority.COUNTED),
    }


def _ack_items(entries: list[dict], records: dict[str, dict]) -> list[dict]:
    """Acknowledgements for Done for you: the ones split off your rows this render, with
    their record's dismissed/resolved marks, plus recorded ones the "on" mode already
    resolved (no longer on any row)."""
    out, seen = [], set()
    for e in entries:
        for a in e.get("acks") or []:
            key = a.get("url") or ""
            seen.add(key)
            out.append({**a, **{k: v for k, v in (records.get(key) or {}).items()
                                if k in ("dismissed_at", "resolved_at")}, "key": key})
    out += [{**a, "key": k} for k, a in records.items()
            if k not in seen and a.get("resolved_at")]
    return out


def _settle() -> dict:
    """The auto_settle mode, your login and the ack records, for build_sections; "off"
    when the watcher can't be read, so the menu never breaks."""
    try:
        from watcher import followup
        cfg = settings.load()
        return {"mode": followup.settle_mode(cfg), "me": cfg["me"], "acks": followup.load_acks()}
    except Exception:  # noqa: BLE001
        return {"mode": "off", "me": "", "acks": {}}


# --------------------------------------------------------------------------- #
# Rendering (SwiftBar protocol)
# --------------------------------------------------------------------------- #
def sanitize(text: str) -> str:
    """SwiftBar uses `|` to separate text from params, and lines are records."""
    return " ".join(str(text).split()).replace("|", "¦")


def truncate(text: str, limit: int = TITLE_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def emit(text: str = "", **params: str) -> None:
    """One SwiftBar line: `text`, then its params. Text carrying ANSI color codes (a
    row's approval count, `approvals_text`) gets `ansi=true`, so SwiftBar colors it
    instead of printing the codes."""
    if "\x1b[" in text and "ansi" not in params:
        params = {**params, "ansi": "true"}
    parts = []
    for key, value in params.items():
        value = str(value)
        if value == "":
            continue
        # SwiftBar splits params on spaces, so any value containing a space must be
        # quoted — otherwise it's cut at the first space.
        if " " in value or '"' in value:
            parts.append(f'{key}="{value.replace(chr(34), chr(39))}"')
        else:
            parts.append(f"{key}={value}")
    print(f"{text} | {' '.join(parts)}" if parts else text)


def fmt_dur(seconds: float) -> str:
    s = int(max(0, seconds))
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    if s >= 60:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s}s"


def _title(item: dict) -> str:
    """A PR title without its leading ticket key, or keys: '[WS-1, WS-2] Read x' and
    'WS-1: Read x' both give 'Read x'."""
    return priority.LEADING_KEYS.sub("", item.get("title") or "").strip()


def ticket_label(title: str, url: str) -> str:
    """The ticket a row is about, for the front of its title: the PR title's leading
    key, or its first key anywhere ("[INTERNAL REVIEW] CONN-813: …"), with "+2" when it
    names more ("WS-5340 +2"); "#919", the PR's number, when the title has none."""
    lead = priority.LEADING_KEYS.match(title or "")
    keys = list(dict.fromkeys(priority.TICKET_RE.findall(lead.group(0) if lead and lead.group(0).strip()
                                                         else title or "")))
    if not keys:
        return "#" + (url or "").rstrip("/").split("/")[-1]
    return keys[0] + (f" +{len(keys) - 1}" if len(keys) > 1 else "")


def _pid_alive(path: Path) -> bool:
    try:
        pid = int(path.read_text().strip())
    except (OSError, ValueError):
        return True     # just created by --review, pid not written yet
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def review_status(key: str, head: str) -> dict:
    """Where the local review of one PR stands, from review-drafter/state and
    state/reviews: running (with step + elapsed), failed (with reason), and/or a
    draft (current or for an older commit)."""
    out: dict = {}
    now = datetime.now().timestamp()
    inflight = REVIEW_STATE / f"inflight-{key}"
    if inflight.exists():
        if _pid_alive(inflight):
            started = inflight.stat().st_mtime
            step = "working"
            phase = REVIEW_STATE / f"phase-{key}"
            if phase.exists():
                bits = phase.read_text().strip().split("\t", 1)
                if len(bits) == 2:
                    step = bits[1]
            out["running"] = {"elapsed": now - started, "step": step}
        else:
            for stale in (inflight, REVIEW_STATE / f"phase-{key}"):
                stale.unlink(missing_ok=True)
    if "running" not in out:
        try:
            from review import auto_draft
            job = auto_draft.load_job(key)
            if auto_draft.running(job):
                out["running"] = {"elapsed": now - (job.get("started_at") or now),
                                  "step": f"automatic {job.get('kind') or 'full'} draft",
                                  "auto": True}
        except Exception:  # noqa: BLE001 — the menu must keep working without the drafter
            pass
    fail = REVIEW_STATE / f"fail-{key}"
    if fail.exists():
        out["failed"] = (fail.read_text().strip().split("\t", 1) + [""])[1]
    idx = REVIEW_INDEX / f"{key}.json"
    if idx.exists():
        try:
            rec = json.loads(idx.read_text())
        except (OSError, ValueError):
            rec = {}
        if rec:
            counts = ", ".join(f"{v} {k}" for k, v in (rec.get("counts") or {}).items() if v)
            reviewed, live = (rec.get("head") or "").lower(), (head or "").lower()
            out["draft"] = {
                "current": bool(reviewed and live)
                and (live.startswith(reviewed) or reviewed.startswith(live)),
                "severity": rec.get("severity") or "",
                "counts": counts,
                "path": rec.get("story") or rec.get("draft") or "",
            }
    return out


ROW_MAX = 115
# Indents a story's PRs under it. Blank Braille cells are printable characters, not
# whitespace, so a leading run of them isn't trimmed away the way spaces are.
TREE_INDENT = "\u2800\u2800"
# Stands in for a dot and its space on a row with no dot, so every row's ticket key
# starts at the same x. Braille blank + em space + hair space measures 22.65pt in the
# 13pt menu font against 22.58pt for "\ud83d\udd34 " (NSString sizes); the Braille cell leads so
# the run isn't trimmed as leading whitespace.
NO_DOT = "\u2800\u2003\u200a"


# Section titles are bold sky blue, the one color no row uses: the dots are red, yellow and
# green, row text is the menu's own, and fine print is grey. SwiftBar takes a light,dark pair.
TITLE_COLOR = "#0060DF,#64D2FF"


def section_title(text: str) -> None:
    """A section's title ('Do now (2)', 'Your PRs: waiting or ready (4)'), drawn so it
    stands apart from the rows under it. Also the label of a collapsed section's
    submenu, which this keeps clickable: a line with no parameters is drawn disabled."""
    emit(f"**{text}**", color=TITLE_COLOR, md="true")


TITLE_ROW_MAX = 60


# Approval counts are colored by how far the PR is from the approvals it needs: none
# yet, some, or enough. ANSI codes; `emit` switches SwiftBar's ansi mode on for them.
_APPROVAL_COLORS = {"none": "\x1b[31m", "some": "\x1b[33m", "enough": "\x1b[32m"}
_ANSI_RESET = "\x1b[0m"
# A row's ticket key is the section titles' light blue (TITLE_COLOR's dark-menu #64D2FF),
# so the eye finds which ticket a row is about first. SwiftBar 2.1.1 reads no 24-bit ANSI,
# and its own 256-color math draws index 74 as #77CAFF, the nearest it has to that blue.
_KEY_COLOR = "\x1b[38;5;74m"


def approvals_text(n: int | None, required: int) -> str:
    """'0/2' in red, '1/2' in amber, '2/2' in green; past the requirement, '4 approved'
    in green. '' when unknown."""
    if n is None:
        return ""
    words = f"{n}/{required}" if n <= required else f"{n} approved"
    level = "none" if n == 0 else "enough" if n >= required else "some"
    return f"{_APPROVAL_COLORS[level]}{words}{_ANSI_RESET}"


def row_text(e: dict, limit: int = ROW_MAX) -> str:
    """One menu row, read left to right as which service, what to do, how close it
    is to merging, what it is, and who and how long:
    '🟢 PD · First review · 1/2 · assignedToCaller filter on grouped… · Deepak · 9d'.

    The parts come from the entry (triage/priority.py): the repo (priority.repo_short),
    `action` (a verb, or a status such as 'Waiting on Kyler' or 'Ready'), the approval
    count (`approvals_text`, colored), the title led by its ticket key in blue
    (`ticket_label`, priority.title_without_keys),
    `who` and `age`; empty parts are left out. An entry without an `action` (a PR that
    needs nothing from you, an FYI) shows its `reason` in the action's place. Only the
    title is cut to fit. A row with no dot keeps a dot's width of blank (`NO_DOT`) so
    the text lines up, and a PR under a story starts with its tree marker."""
    d = priority.dot(e.get("color"))
    head = f"{d} " if d else NO_DOT
    if e.get("tree"):
        head = TREE_INDENT + e["tree"] + head
    repo = priority.repo_short(e["url"])
    label = sanitize(e.get("action") or e.get("reason") or "")
    if e.get("action") and e.get("dismissed"):
        label += " (dismissed)"
    count = approvals_text(e.get("approvals_n"), e.get("required") or 2) if e.get("action") else ""
    before = [x for x in (repo, label, count) if x]
    after = [sanitize(x) for x in (e.get("who"), e.get("age")) if x] if e.get("action") else []
    key = ticket_label(e.get("title") or "", e["url"])
    words = sanitize(priority.title_without_keys(e.get("title") or ""))
    visible = len(head) + sum(len(x) + 3 for x in before + after)
    if count:
        visible -= len(count) - len(re.sub(r"\x1b\[[0-9;]*m", "", count))
    room = min(TITLE_ROW_MAX, max(limit - visible, 30)) - len(key) - 1
    shown = f"{_KEY_COLOR}{key}{_ANSI_RESET}"
    title = f"{shown} {truncate(words, room)}" if words else shown
    return head + " · ".join(before + [title] + after)


def _draft_actions(key: str, head: str, url: str, sub: str = "--",
                   offer_review: bool = True) -> None:
    """The review draft's actions: running (cancel), Review with Claude
    when there's no draft, Re-run review only when the draft is for an older commit
    or the last attempt failed, and Open in Claude. `sub` is the submenu's prefix ("----"
    for a row nested one level down). `offer_review` False (a PR that needs nothing from
    you) leaves out Review with Claude and Re-run review: the auto-drafter starts one if
    the PR comes back to you, and Open in Claude says when the draft is out of date.
    Every line is something to click; a review the auto-drafter is running shows no line
    (the row's action already says Claude is drafting it)."""
    status = review_status(key, head)
    if "running" in status:
        run = status["running"]
        if not run.get("auto"):   # menubar.sh --cancel stops only a review it started
            emit(f"{sub}Cancel the review ({sanitize(run['step'])}, "
                 f"{fmt_dur(run['elapsed'])} in)", bash=str(REVIEW_MENU), param1="--cancel",
                 param2=key, terminal="false", refresh="true")
        return
    draft = status.get("draft")
    # A current draft needs no re-run: the auto-drafter redoes it when the PR moves.
    if _reviews_on() and offer_review and not draft:
        emit(f"{sub}Review with Claude", bash=str(REVIEW_MENU), param1="--review",
             param2=key, terminal="false", refresh="true")
    elif _reviews_on() and offer_review and (not draft["current"] or "failed" in status):
        emit(f"{sub}Re-run review", bash=str(REVIEW_MENU), param1="--review", param2=key,
             terminal="false", refresh="true")
    if draft:
        emit(f"{sub}Open in Claude", bash=str(REVIEW_MENU), param1="--open-claude",
             param2=key, param3=head, terminal="false")
    else:
        _claude_item(f"{sub}Open in Claude",
                     _status_prompt(f"Let's look at the PR {url}.", url))


def _open_pr(url: str, sub: str = "--") -> None:
    emit(f"{sub}Open PR", href=url)


def draft_link(url: str, head: str) -> tuple[str, str]:
    """(where a row opens its PR's review draft, what the tooltip says of it: "Draft: older
    commit, nits only: 2 nits"); ("", "") while there is no draft."""
    draft = review_status(_key(url), head).get("draft")
    if not draft or not Path(draft.get("path") or "/none").is_file():
        return "", ""
    from review import view_draft
    found = (f"{draft['severity']}: {draft['counts']}" if draft.get("counts")
             else draft.get("severity") or "")
    notes = ", ".join(x for x in ("" if draft.get("current") else "older commit", found) if x)
    return view_draft.open_url(url, Path(draft["path"])), f"Draft: {notes}" if notes else ""


APPROVE_COLOR = "#1A7F37,#3FB950"


def _approve_line(label: str, action: dict | None, why: str, tip: str = "") -> None:
    """The submenu's Approve, in its own group above Dismiss. Green and clickable when
    `action` (what the click runs) is given; grey, inert and saying `why` otherwise.
    `tip` is what the click posts."""
    emit("-----")
    if action:
        emit(f"--**{label}**", **action, terminal="false", md="true", color=APPROVE_COLOR,
             sfimage="checkmark.circle.fill", sfcolor=APPROVE_COLOR.split(",")[1],
             tooltip=sanitize(tip))
    else:
        emit(f"--{label} · {sanitize(why)}", color="#888888", sfimage="checkmark.circle",
             sfcolor="#888888")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def followup_approval(e: dict, jobs: list[dict]) -> tuple[str, dict | None, str, str]:
    """`_approve_line`'s arguments for a PR whose author answered your review. The click
    runs the same command as the follow-up page's button (bin/watcher approve or
    reapprove), which re-reads the PR and posts only if it is still ready on this head.
    A drafted reply, a new finding in the review draft of this head, or Claude's analysis of
    an answer that isn't what you asked for has to be read on its page first."""
    ok, st, check = e.get("approval") or {}, e.get("st") or {}, e.get("check")
    ready = [j for j in jobs if j.get("status") == "ready"]
    proposed = next((j for j in ready if priority.proposes_reapproval(j)), None)
    again = ok.get("verb") == "reapprove" or bool(proposed)
    label = "Re-approve" if again else "Approve"
    replies = sum(1 for j in ready if j.get("reply_file"))
    if replies:
        return label, None, ("read the drafted reply first" if replies == 1
                             else f"read the {replies} drafted replies first"), ""
    found = _new_findings(_key(e["url"]), ok.get("head") or st.get("head_sha") or "")
    if found:
        return label, None, f"read the {_plural(found, 'new finding')} first", ""
    if ok.get("ready") and ok.get("read_first"):
        return label, None, "read Claude's analysis in the draft first", ""
    watcher = str(REPO_DIR / "bin" / "watcher")
    if ok.get("ready") and (ready or check):
        return label, {"bash": watcher, "param1": "approve", "param2": ok["pr_id"],
                       "param3": ok["head"], "param4": "--verb", "param5": ok["verb"]}, "", (
                           f"Posts on the PR: {approval_text(ok)}")
    if proposed and proposed.get("would_post"):
        from watcher import followup
        text = proposed["would_post"]
        return label, {"bash": watcher, "param1": "reapprove", "param2": proposed["id"],
                       "param3": "--expect", "param4": followup.text_sha(text)}, "", (
                           f"Posts on the PR: {text}")
    if ok.get("why"):
        return label, None, ok["why"], ""
    if any(j.get("status") in ("queued", "running") for j in jobs):
        return label, None, "Claude is still checking", ""
    if (st.get("mine") or [""])[0] == "APPROVED" and not st.get("rerequested_at"):
        return label, None, "your approval still counts", ""
    return label, None, "Claude hasn't recommended it", ""


def _new_findings(key: str, head: str) -> int:
    """Open findings an update review raised (review/record.py ids "u…") in the draft of
    `head`. The first review's findings aren't counted: you already chose which to post."""
    from review import record
    repo, _, number = key.rpartition("#")
    rec = record.load(repo, int(number)) if number.isdigit() else None
    if not rec or not head or rec.get("head") != head:
        return 0
    return sum(1 for f in rec.get("findings") or []
               if str(f.get("id", "")).startswith("u") and f.get("status", "open") in record.OPEN)


def draft_approval(key: str, head: str) -> tuple[str, dict | None, str, str]:
    """`_approve_line`'s arguments for a review you owe. Clickable only when the draft is
    for this head and has nothing to raise (review/post_review.py plain_head): the click
    posts a plain approval. A draft with comments is read, and approved with them, on its
    page."""
    status = review_status(key, head)
    draft = status.get("draft")
    if "running" in status:
        return "Approve", None, "Claude is still reviewing", ""
    if not draft or not draft.get("path"):
        return "Approve", None, "not reviewed yet", ""
    if not draft["current"]:
        return "Approve", None, "the draft is for an older commit", ""
    if draft["severity"] != "clean":
        return "Approve", None, "read the draft's comments first", ""
    try:
        from review import post_review
        path = Path(draft["path"])
        plain = post_review.plain_head(path, settings.load())
        sha = post_review.text_sha(path.read_text(errors="replace"))
    except Exception:  # noqa: BLE001 — the menu must draw without the draft
        plain = ""
    if not plain or plain != head:
        return "Approve", None, "read the draft first", ""
    return "Approve", {"bash": str(REPO_DIR / ".venv" / "bin" / "python"),
                       "param1": str(REPO_DIR / "review" / "view_draft.py"),
                       "param2": "--approve-draft", "param3": str(path), "param4": plain,
                       "param5": sha}, "", "Posts a plain approval: no body, no comments"


def _dismiss(e: dict, jobs: list[dict] = ()) -> None:
    """⌥ Dismiss for a colored row (or one already dismissed): it loses its dot until
    newer activity. Goes after the row's submenu."""
    if not e.get("color"):
        return
    params = {"param1": "--dismiss", "param2": e["url"],
              "param3": e.get("activity_at") or ""}
    if jobs:
        params["param4"] = ",".join(j["id"] for j in jobs if j.get("id"))
    _dismiss_line(priority.ticket(e.get("title") or "", e["url"]), bash=str(LAUNCHER),
                  **params)


def _tooltip(e: dict, *more: str) -> str:
    """What a row shows on hover: the full title, why it has its dot, and any extra
    facts. The submenu holds only things to click."""
    parts = [_title(e), e.get("why") or "", e.get("tooltip") or "", *more]
    return sanitize(" · ".join(x for x in parts if x))


def owed_block(e: dict, nick: dict[str, str]) -> None:
    """A review you owe: the row opens the review draft, or the PR until there is one; its
    submenu holds Open PR, the review draft's
    actions and Approve (`draft_approval`). The PR's size and why it has its dot are in the row's tooltip."""
    st = e["st"]
    url = e["url"]
    link, about = draft_link(url, st.get("head_sha") or "")
    emit(row_text(e), href=link or url, tooltip=_tooltip(e, st.get("size") or "", about))
    if link:
        _open_pr(url)
    _draft_actions(_key(url), st.get("head_sha") or "", url)
    _approve_line(*draft_approval(_key(url), st.get("head_sha") or ""))
    _dismiss(e)


def _who(login: str, nick: dict[str, str]) -> str:
    return priority.who(login, nick)


def _names(logins, nick: dict[str, str]) -> str:
    return priority.names(logins, nick)


def to_answer(row: dict) -> list[dict]:
    """Every comment waiting on you on one of your PRs, most decision-heavy first:
    {kind, author, summary, path, url, body}."""
    from triage import comment_kind as ck
    items = []
    for t in row.get("threads_waiting") or []:
        body = next((b["body"] for b in t.get("bodies") or []
                     if b["author"] == t.get("author")), "")
        items.append({"kind": t.get("kind") or ck.kind(body),
                      "author": t.get("author") or t.get("last_author", "?"),
                      "summary": t.get("summary") or ck.summary(body),
                      "path": t.get("path") or "", "url": t.get("url") or "", "body": body,
                      "thread_id": t.get("thread_id") or ""})
    for c in row.get("unanswered_comments") or []:
        items.append({"kind": c.get("kind") or ck.kind(c.get("body", "")),
                      "author": c.get("author", "?"),
                      "summary": c.get("summary") or ck.summary(c.get("body", "")),
                      "path": "", "url": c.get("url") or "", "body": c.get("body", ""),
                      "thread_id": ""})
    items.sort(key=lambda i: ck.sort_key(i["kind"]))
    return items


def mine_link(row: dict, asks: list[dict]) -> str:
    """Where one of your PRs' rows opens: the thing its action names. The standing change
    request when there is one ("Address change request"), else the first comment to answer
    in `to_answer` order ("Answer 1 question"), else the PR."""
    for b in row.get("blockers") or []:
        if b.get("url"):
            return b["url"]
    return next((i["url"] for i in asks if i["url"]), row["url"])


def answer_drafts(row: dict, jobs: list[dict]) -> dict[str, dict]:
    """Comment url -> the answer job drafting your reply to it (watcher/followup.py),
    for every comment still waiting on you on this PR that has one."""
    try:
        from watcher import followup
    except Exception:  # noqa: BLE001 — the menu must keep working without the watcher
        return {}
    by_id = {j["id"]: j for j in jobs if j.get("status") in ("queued", "running", "ready", "failed")}
    out = {}
    for ask in followup.answer_asks(row):
        job = by_id.get(followup.answer_job_id(ask))
        if job and ask.get("url"):
            out[ask["url"]] = job
    return out


def draft_note(job: dict) -> str:
    """Claude's take on one comment, for its line in the menu."""
    if job["status"] in ("queued", "running"):
        return "Claude is reading it"
    if job["status"] == "failed":
        return "Claude's take failed"
    from watcher import followup
    return f"Claude {followup.STANCE_WORDS.get(job.get('verdict'), 'has a take')}"


def review_lines(row: dict, nick: dict[str, str], required: int) -> list[tuple[str, str]]:
    """Where review of one of your PRs stands, as (text, link) lines, each opening the
    review it names: the approvals with their dates, and each change request with whose
    move it is. Who hasn't reviewed yet is in the row itself ("Waiting on Kyler")."""
    url = row["url"]
    approvals = row.get("approvals") or []
    lines = []
    if approvals:
        each = ", ".join(
            f"{_who(a['author'], nick)} {when(a.get('at'))}".strip()
            + ("" if a.get("on_head", True) else " (before the latest push)")
            for a in approvals)
        count = (f"{len(approvals)}" if len(approvals) > required
                 else f"{len(approvals)} of {required}")
        lines.append((f"Approvals: {count} ({each})",
                      approvals[-1].get("url") or url))
    for b in row.get("blockers") or []:
        lines.append((f"Change request: {_who(b['author'], nick)} {when(b.get('at'))}"
                      " · answer, then re-request", b.get("url") or url))
    for b in row.get("answered_change_requests") or []:
        lines.append((f"Change request: {_who(b['author'], nick)} · you re-requested "
                      f"{when(b.get('rerequested_at'))}, waiting on them", b.get("url") or url))
    return lines


def mine_block(e: dict, nick: dict[str, str], required: int) -> None:
    """One of your PRs: the row, which opens Claude's take on its comments, or `mine_link`
    until there is one (why it has its dot on hover), then a submenu with where
    review stands, every comment to answer (by its assessed category and effort, else its kind;
    linked to its thread), and a Claude session for working through them."""
    from triage import comment_kind as ck
    row = e["row"]
    url = row["url"]
    asks = to_answer(row)
    drafts = answer_drafts(row, e.get("answers") or [])
    opens = _page_link(url, e.get("title") or "", list(drafts.values())) or mine_link(row, asks)
    emit(row_text(e), href=opens, tooltip=_tooltip(e))
    for text, link in review_lines(row, nick, required):
        emit(f"--{sanitize(text)}", href=link)
    fixes = shown_fixes(e.get("autofix") or [])
    by_thread = {j.get("thread_id"): j for j in fixes}
    if asks:
        emit("-----")
        for i in asks:
            where = f" · {Path(i['path']).name}" if i["path"] else ""
            job = by_thread.get(i["thread_id"]) if i["thread_id"] else None
            draft = drafts.get(i["url"])
            note = fix_state(job) if job else (draft_note(draft) if draft else "")
            note = f" · {truncate(sanitize(note), 60)}" if note else ""
            rated = job if (job or {}).get("effort") else (draft if (draft or {}).get("effort") else job)
            tip = truncate(sanitize(i["body"]), 600) + (f" · Auto-fix: {fix_steps(job)}" if job else "")
            emit(f"--{comment_label(i['kind'], rated)} · {_who(i['author'], nick)}{where} — "
                 f"{truncate(sanitize(i['summary']), 80)}{note}",
                 href=i["url"] or url, tooltip=tip)
    for b in row.get("blockers") or []:
        draft = drafts.get(b.get("url") or "")
        if draft:
            emit(f"--Change request · {_who(b['author'], nick)} — "
                 f"{truncate(sanitize(ck.summary(b.get('body') or '')), 70)} · {draft_note(draft)}",
                 href=b.get("url") or url)
    listed = {i["thread_id"] for i in asks if i["thread_id"]}
    loose = [j for j in fixes if j.get("thread_id") not in listed]
    if loose:
        autofix_lines(loose, nick)
    emit("-----")
    key = (row.get("ticket") or {}).get("key") or ""
    if priority.lacks_test_steps(row):
        _claude_item(f"--Write testing steps for {key} with Claude", _test_steps_prompt(key, url),
                     e, mine=True)
    elif e.get("qa") == qa.HANDOFF and qa.qa_status(key):
        emit(f"--Move {key} to {qa.qa_status(key)}", bash=str(LAUNCHER), param1="--hand-to-qa",
             param2=url, terminal="false")
    if (e.get("qa") or priority.lacks_test_steps(row)) and key and _jira_url(key):
        emit(f"--Open {key} in Jira", href=_jira_url(key))
    if opens != url:
        _open_pr(url)
    if asks or row.get("blockers"):
        _claude_item("--Go through these with Claude", _respond_prompt(url), e, mine=True)
    else:
        _claude_item("--Open in Claude", _status_prompt(f"Let's look at my PR {url}.", url),
                     e, mine=True)
    # The ⌥ alternate goes after the submenu: SwiftBar hangs `--` lines on the item
    # just above them, so placing it first would give the submenu to the alternate.
    _dismiss(e)


CATEGORY_WORDS = {"bug": "Bug", "design": "Design", "convention": "Convention",
                  "readability": "Readability", "test_gap": "Test gap", "question": "Question",
                  "nit": "Nit"}


def comment_label(kind: str, job: dict | None) -> str:
    """How a comment on your PR leads its line: what auto-fix's assessment (or, for a
    comment auto-fix didn't take, the reply drafter's) found it to be and how much of
    you it needs ("Convention · effort 1": 1 is mechanical, 5 needs your
    call), or its label ("Nit", "Comment") when nothing has assessed it."""
    from triage import comment_kind as ck
    word = CATEGORY_WORDS.get((job or {}).get("category") or "") or ck.WORDS.get(kind, kind)
    effort = (job or {}).get("effort")
    return f"{word} · effort {effort}" if effort else word


# Auto-fix job statuses (watcher/autofix.py) shown in the PR's submenu; a finished fix
# shows under Done for you instead, and a cleared one nowhere.
SHOWN_FIXES = ("queued", "running", "escalated", "dry_run")


def shown_fixes(jobs: list[dict]) -> list[dict]:
    return [j for j in jobs if j.get("status") in SHOWN_FIXES]


def fix_state(job: dict) -> str:
    """One auto-fix job's state in a few words."""
    status, dry = job.get("status"), job.get("dry_run")
    reason = job.get("reason") or ""
    if status in ("queued", "running"):
        return "auto-fix dry run running" if dry else "Claude is fixing it"
    if status == "escalated":
        return f"{'dry run stopped' if dry else 'couldn’t auto-fix'}: {reason}"
    if status == "dry_run":
        return f"dry run: would commit “{job.get('summary') or ''}”"
    return status or ""


def autofix_lines(fixes: list[dict], nick: dict[str, str]) -> None:
    """The PR's auto-fixes that aren't finished and whose comment has no line of its own
    above (`mine_block`), one line each, opening the comment it was fixing. The steps it went through, where it stopped and, for a dry run, the
    commit it would make are in the line's tooltip."""
    from triage import comment_kind as ck
    emit("-----")
    for j in fixes:
        where = Path(j.get("path") or "").name + (f":{j['line']}" if j.get("line") else "")
        text = (f"Auto-fix · {ck.WORDS.get(j.get('kind'), j.get('kind') or '')} · "
                f"{_who(j.get('reviewer') or '', nick)} · {where} · {fix_state(j)}")
        emit(f"--{truncate(sanitize(text), 110)}", href=j.get("comment_url") or "",
             tooltip=fix_steps(j))


def fix_steps(j: dict) -> str:
    """An auto-fix's steps, where it stopped and, for a dry run, the commit it would
    make, as one line of hover text."""
    steps = [f"{'✓' if s.get('ok') else '✗'} {s.get('step')}"
             + (f": {s['detail']}" if s.get("detail") else "") for s in j.get("steps") or []]
    if j.get("detail"):
        steps.append(j["detail"])
    if j.get("would_commit"):
        steps.append("Would commit: " + " ".join(j["would_commit"].split()))
    return truncate(sanitize(" · ".join(steps) or j.get("reason") or ""), 900)


def done_block(e: dict, nick: dict[str, str], org: str = "avetta") -> None:
    """One PR in Done for you: what was done and when, and a submenu with the proof
    for each fix (its commit, the reply as posted, the resolved thread) and each
    re-approval, Open in Claude, and ⌥ Dismiss."""
    from triage import comment_kind as ck
    url = e["url"]
    emit(row_text({**e, "reason": f"{e.get('reason') or ''} · {when(e.get('done_at'))}"}),
         href=url, tooltip=_tooltip(e))
    repo = url.rstrip("/").split("/")[-3]
    for j in e.get("fixes") or []:
        where = Path(j.get("path") or "").name
        emit(f"--Fixed {ck.WORDS.get(j.get('kind'), j.get('kind') or '').lower()} · "
             f"{_who(j.get('reviewer') or '', nick)}" + (f" · {where}" if where else "")
             + f" — {truncate(sanitize(j.get('summary') or ''), 70)} · {when(j.get('done_at'))}")
        sha = j.get("commit_sha") or ""
        if sha:
            emit(f"----Commit {sha[:7]}", href=f"https://github.com/{org}/{repo}/commit/{sha}")
        thread = j.get("reply_url") or j.get("comment_url") or url
        again = f", re-requested {_who(j.get('reviewer') or '', nick)}" if j.get("rerequested") else ""
        emit(("----Open the resolved thread" if j.get("resolved")
              else "----Open the thread (not resolved)") + again, href=thread,
             tooltip=sanitize(" ".join((j.get("reply_text") or "").split())))
    for j in e.get("reapprovals") or []:
        emit(f"--Re-approved: {_who(j.get('actor') or '', nick)} did what you asked · "
             f"{when(j.get('reapproved_at') or j.get('finished_at'))}",
             href=j.get("posted_url") or url)
    for j in e.get("would") or []:
        text = (f"--Would have re-approved: "
                f"{truncate(sanitize(j.get('summary') or 'every comment of yours is done as asked'), 100)}")
        if j.get("report"):
            _read_item(text, j["report"], tooltip=sanitize(j.get("would_post") or ""))
        else:
            emit(text, href=url, tooltip=sanitize(j.get("would_post") or ""))
    for a in e.get("acks") or []:
        where = Path(a.get("path") or "").name or "PR comment"
        verb = "Cleared" if a.get("resolved_at") else "Would have cleared"
        tail = " and resolved the thread" if a.get("resolved_at") else (
            " and resolved the thread" if a.get("thread_id") else "")
        emit(f"--{verb}: {_who(a.get('author') or '', nick)} · {where} — "
             f"“{truncate(sanitize(a.get('body') or ''), 60)}”{tail}",
             href=a.get("url") or url)
    emit("-----")
    _claude_item("--Open in Claude", _status_prompt(f"Let's look at my PR {url}.", url),
                 e, mine=True)
    ids = [f"a:{j['id']}" for j in e.get("fixes") or []]
    ids += [f"f:{j['id']}" for j in (e.get("reapprovals") or []) + (e.get("would") or [])]
    ids += [f"k:{a['key']}" for a in e.get("acks") or [] if a.get("key")]
    _dismiss_line(priority.ticket(e.get("title") or "", url), bash=str(LAUNCHER),
                  param1="--dismiss-done", param2=",".join(ids))


def done_rows(entries: list[dict], nick: dict[str, str]) -> None:
    """Done for you (✅ rows, below the action rows): what pr-digest did on its own
    today, newest first."""
    org = _org()
    for e in entries:
        done_block(e, nick, org)


def fyi_rows(items: list[dict]) -> None:
    """FYI (⚪ rows, below the action rows): things to know that ask nothing of you
    (watcher/fyi.py), oldest first. Each row opens its PR; it's gone the next time
    the menu opens."""
    for it in items:
        pr = it.get("pr") or {}
        if not pr.get("url"):
            continue
        emit(row_text({"color": priority.LOW, "title": pr.get("title") or "", "url": pr["url"],
                       "reason": f"{it.get('row') or it.get('headline') or ''} · {when(it.get('at'))}"}),
             href=pr["url"], tooltip=sanitize(it.get("headline") or ""))


def fyi_items() -> list[dict]:
    """The FYI rows for this render, marking them seen when the render comes from
    opening the menu (watcher/fyi.py on_render). Never breaks the menu."""
    try:
        from watcher import fyi
        return fyi.on_render(os.environ.get("SWIFTBAR_PLUGIN_REFRESH_REASON", ""))
    except Exception:  # noqa: BLE001
        return []


def dismiss_done(spec: str) -> None:
    """Take Done for you rows away: `spec` is a:<id> for auto-fixes, f:<id> for
    re-approvals (done or would-have) and k:<reply url> for acknowledgements,
    comma-separated."""
    try:
        from watcher import autofix, followup
    except Exception:  # noqa: BLE001 — the menu must keep working without the watcher
        return
    for item in filter(None, spec.split(",")):
        kind, _, jid = item.partition(":")
        try:
            {"a": autofix.dismiss_done, "k": followup.dismiss_ack}.get(
                kind, followup.dismiss_done)(jid)
        except (OSError, ValueError, KeyError):
            continue


def entry_block(e: dict, nick: dict[str, str], required: int) -> None:
    """One menu row and its submenu, drawn by what it is: a Jira group (each child
    drawn the same way), your PR, a follow-up, a review you owe, or a PR with nothing
    for you."""
    if e.get("kind") == "group":
        group_block(e, lambda kid: entry_block(kid, nick, required))
    elif e.get("section") == priority.MINE:
        mine_block(e, nick, required)
    elif e.get("section") == priority.FOLLOWUP:
        followup_block(e, nick)
    elif e.get("section") == priority.OWED:
        owed_block(e, nick)
    else:
        other_block(e, nick)


def group_block(e: dict, child) -> None:
    """A Jira story and its PRs, as a tree: a header row for the story (no dot), then
    each PR drawn by `child` as an ordinary row with its tree marker, so each keeps its
    own dot and submenu.

    The header opens the ticket in Jira (when `[jira] browse_url` is set), unless the
    story has a contract check (review/story_rollup.py): then the row says how the
    check stands ("contract ✅") and opens the rollup page, the check and each PR's
    brief together, with the ticket and a re-run in its submenu."""
    title = truncate(sanitize(e.get("summary") or ""), 70)
    text = f"📘 {e['key']} {title} · {e.get('label') or ''}".rstrip(" ·")
    rollup = _rollup_state(e["key"])
    status = _rollup_status(rollup)
    if not status:
        emit(text, href=_jira_url(e["key"]))
    else:
        script = str(REPO_DIR / "review" / "story_rollup.py")
        py = str(REPO_DIR / ".venv" / "bin" / "python")
        emit(f"{text} · {status}", bash=py, param1=script, param2="--open",
             param3=e["key"], terminal="false",
             tooltip="Open the story's PRs together: does the contract line up, then each PR's brief")
        emit("--Open the story's PRs together", bash=py, param1=script, param2="--open",
             param3=e["key"], terminal="false")
        if _jira_url(e["key"]):
            emit(f"--Open {e['key']} in Jira", href=_jira_url(e["key"]))
        if len(rollup.get("members") or []) >= 2 and rollup.get("status") != "running":
            emit("--Re-run the contract check", bash=py, param1=script, param2="--rerun",
                 param3=e["key"], terminal="false", refresh="true")
    for kid in e["children"]:
        child(kid)


def _rollup_state(key: str) -> dict:
    try:
        from review import story_rollup
        return story_rollup.load(key) or {}
    except Exception:  # noqa: BLE001 — the menu must keep working without it
        return {}


def _rollup_status(st: dict) -> str:
    try:
        from review import story_rollup
        return story_rollup.status_line(st) if st else ""
    except Exception:  # noqa: BLE001
        return ""


def _jira_url(key: str) -> str:
    try:
        base = settings.load()["jira"]["browse_url"]
    except Exception:  # noqa: BLE001
        return ""
    return f"{base}{key}" if base else ""


def when(stamp) -> str:
    """'14:12' for today, 'Nov 3' otherwise, in local time. Takes an ISO string or
    epoch seconds; '' when unknown."""
    if not stamp:
        return ""
    try:
        if isinstance(stamp, (int, float)):
            dt = datetime.fromtimestamp(stamp).astimezone()
        else:
            dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone()
    except (ValueError, OSError):
        return ""
    if dt.date() == datetime.now().astimezone().date():
        return f"{dt:%H:%M}"
    return f"{dt:%b} {dt.day}"


def _status_prompt(prompt: str, pr_url: str) -> str:
    """`prompt` plus the PR's status file, so the session starts from the facts
    rather than re-deriving them."""
    import status_report
    status = status_report.path_for(re.sub(r"#.*$", "", pr_url))
    return f"{prompt} The PR's current status is in {status}."


def _test_steps_prompt(key: str, pr_url: str) -> str:
    return (f"Ticket {key} has no testing section in its description, and its PR is {pr_url}. "
            f"Draft one a tester can follow by hand, from the ticket (its comments too), the "
            f"PR's diff and the screens it changes. Show me the exact text and wait for my OK "
            f"before changing the ticket.")


def _respond_prompt(pr_url: str) -> str:
    import session
    return session.respond_prompt(pr_url)


def _claude_item(text: str, prompt: str, e: dict | None = None, mine: bool = False) -> None:
    """A menu item that opens a Claude session primed with `prompt` (session.py): in
    Herdr's My PRs space when `mine` (your own PR), else its Code Review space, or in
    iTerm. `e`, the PR's row, names the Herdr tab after its ticket."""
    extra = {"param4": "--mine"} if mine else {}
    if e:
        import session
        tab = session.tab_for(e["url"], e.get("title") or "")
        if tab:
            extra[f"param{4 + len(extra)}"] = "--tab"
            extra[f"param{4 + len(extra)}"] = tab
    emit(text, bash=str(REPO_DIR / ".venv" / "bin" / "python"),
         param1=str(REPO_DIR / "session.py"), param2="--prompt", param3=prompt,
         terminal="false", **extra)


def _read_item(text: str, md_path: str, approve: dict | None = None,
               tooltip: str = "") -> None:
    """Open a draft or report as a rendered page in the browser (review/view_draft.py).
    `approve` (watcher/approval.py status, when ready) puts its Approve button on the
    page."""
    extra = {}
    if approve and approve.get("ready"):
        extra = {"param3": "--approve", "param4": approve["pr_id"], "param5": approve["head"],
                 "param6": approve["verb"], "param7": approve["repo"]}
    if tooltip:
        extra["tooltip"] = tooltip
    emit(text, bash=str(REPO_DIR / ".venv" / "bin" / "python"),
         param1=str(REPO_DIR / "review" / "view_draft.py"), param2=md_path, terminal="false",
         **extra)


def _dismiss_line(label: str, **action: str) -> None:
    """Dismiss for the row just emitted, twice over: a "Dismiss" item closing its
    submenu, and its ⌥ alternate (hold Option and the row becomes "✕ Dismiss · …").
    Called after the row's other submenu items, since SwiftBar hangs `--` lines on the
    top-level item just above them and the alternate must directly follow the row's."""
    emit("-----")
    emit("--Dismiss", terminal="false", refresh="true", sfimage="xmark.circle", **action)
    emit(f"✕ Dismiss · {label}", alternate="true", terminal="false", refresh="true",
         sfimage="xmark.circle", **action)


def _unquoted(body: str) -> str:
    """A comment without its leading quoted lines ("> written by AI …"), so its summary
    starts at what the author wrote."""
    lines = (body or "").splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith(">")):
        lines.pop(0)
    return "\n".join(lines)


def _response_text(job: dict, nick: dict[str, str]) -> str:
    """'Blocking · Types.elm:42 · Mykal replied: "Moved the check…" · addressed'."""
    from triage import comment_kind as ck
    if job.get("trigger") == "settle":
        state = {"queued": "Claude is checking…", "running": "Claude is checking…",
                 "failed": "check failed"}.get(job["status"], "")
        said = next((r.get("body") for r in job.get("responses") or []
                     if r.get("trigger") != "pushed" and r.get("body")), "")
        verdict = state or (priority.settle_left(job, nick)
                            if job.get("needs") or priority.proposes_reapproval(job)
                            else "Claude found it all addressed")
        what = (f'{_who(job.get("actor") or "", nick)} commented: "{ck.summary(_unquoted(said), 60)}"'
                if said else priority.settle_did(job, nick))
        return f"{what} · {verdict}"
    where = (f"{Path(job.get('path') or '').name}" + (f":{job['line']}" if job.get("line") else "")
             if job.get("path") else "thread")
    actor = _who(job.get("actor") or "", nick)
    state = {"ready": (job.get("verdict") or "").replace("_", " "),
             "running": "drafting…" if job.get("trigger") == "mention" else "checking the commits…",
             "queued": "drafting…" if job.get("trigger") == "mention" else "checking the commits…",
             "failed": "follow-up failed"}.get(job["status"], job["status"])
    if job.get("trigger") == "mention":
        where = {"issue": "PR comment", "review": "review"}.get(job.get("where"), where)
        state = "reply drafted" if job["status"] == "ready" else state
        return f'Mention · {where} · {actor}: "{ck.summary(job.get("body") or "", 50)}" · {state}'
    if job.get("trigger") == "change_request":
        said = next((r.get("body") for r in job.get("responses") or []
                     if r.get("trigger") != "pushed" and r.get("body")), "")
        what = (f'{actor}: "{ck.summary(said, 50)}"' if said else f"{actor} pushed commits")
        if said and "pushed" in (job.get("triggers") or []):
            what += " + commits"
        return f"Change request · {what} · {state}"
    kind = "blocking" if priority.job_blocking(job) else ck.kind(job.get("my_comment") or "")
    if job.get("trigger") == "reply":
        reply = next((c["body"] for c in reversed(job.get("thread") or [])
                      if c.get("author") == job.get("actor")), "")
        what = f'{actor} replied: "{ck.summary(reply, 50)}"' if reply else f"{actor} replied"
    else:
        what = "code changed"
    return f"{ck.SQUARES.get(kind, '⬜')} {ck.WORDS.get(kind, kind)} · {where} · {what} · {state}"


# Reasons that mean re-approval was never in play, so the menu doesn't mention them.
_NOT_IN_PLAY = ("auto re-approval is off", "your latest decision on the PR isn't an approval",
                "you already approved the current head")


def reapproval_hold(jobs: list[dict]) -> str:
    """'Didn't re-approve automatically: <why>' from the latest checked job, when you approved the PR,
    automatic re-approval is on, and something holds it; '' otherwise."""
    checked = [j for j in jobs if j.get("status") == "ready" and j.get("reapproval")]
    if not checked:
        return ""
    why = max(checked, key=lambda j: j.get("finished_at") or 0)["reapproval"]
    return "" if why in _NOT_IN_PLAY else f"Didn't re-approve automatically: {why}"


def approval_text(ok: dict) -> str:
    """approval.body's text as the menu shows it: links reduced to their short sha."""
    text = approval.body(ok["repo"], ok["head"], ok["verb"], _org())
    return sanitize(re.sub(r"\[([0-9a-f]+)\]\([^)]*\)", r"\1", text))


def response_link(job: dict, pr_url: str) -> str:
    """Where one response opens: the author's reply, else the fix Claude cited, else
    the comment or thread the job is about."""
    links = []
    if job.get("trigger") in _LINKED:
        try:
            from watcher import followup
            links = followup.job_links(job)
        except Exception:  # noqa: BLE001 — fall back to the job's own link
            links = []
    first = next((l for l in links if l[0] in ("reply", "fix")), None)
    if first:
        return first[2]
    if job.get("trigger") == "settle" and not _said_something(job):
        return new_commits_link(job, pr_url)
    return job.get("url") or pr_url


def new_commits_link(job: dict, pr_url: str) -> str:
    """The PR's Files changed narrowed to what a settle check covered (the commit it
    started from to the head it checked), so a push opens the new code only."""
    base, head = job.get("base") or "", job.get("head") or ""
    root = ((job.get("pr") or {}).get("url") or pr_url).rstrip("/")
    if base and head and base != head:
        return f"{root}/files/{base}..{head}"
    return job.get("url") or pr_url


def _said_something(job: dict) -> bool:
    """Whether the response includes words from the author, not only a push."""
    if job.get("trigger") in ("reply", "mention"):
        return True
    if job.get("trigger") == "change_request":
        return any(r.get("trigger") != "pushed" and r.get("body")
                   for r in job.get("responses") or [])
    if job.get("trigger") == "settle":
        return "commented" in (job.get("triggers") or [])
    return False


def latest_reply_link(jobs: list[dict], pr_url: str) -> str:
    """Where a follow-up row opens: the newest response in which the author said
    something (a reply, an answer to your change request, a PR comment), else the
    newest response of any kind, else the PR."""
    newest = sorted(jobs, key=lambda j: j.get("created_at") or "", reverse=True)
    said = [j for j in newest if _said_something(j)]
    pick = (said or newest or [None])[0]
    return response_link(pick, pr_url) if pick else pr_url


def _page_link(url: str, title: str, jobs: list[dict], check: dict | None = None) -> str:
    """followup.page_link for a row, '' when it has no page or the watcher can't be read."""
    try:
        from watcher import followup
        key = _key(url)
        repo, _, number = key.rpartition("#")
        return followup.page_link({"url": url, "repo": repo, "number": int(number), "title": title},
                                  jobs, check, settings.load())
    except Exception:  # noqa: BLE001 — the row still opens the reply or the PR
        return ""


def followup_block(e: dict, nick: dict[str, str]) -> None:
    """Others' PR you reviewed, where someone responded. The row opens the follow-up page
    (`_page_link`), or the newest reply until there is one; why it has its dot, a re-request and anything holding
    an approval back are in its tooltip. The submenu lists each response, linked to its
    reply or fix (or, once a check of the whole PR is in, what became of each of your
    comments, `standing_rows`), then Open PR, the PR's actions and Approve
    (`followup_approval`), the one thing here that posts. A
    drafted reply goes out from its page (review/view_draft.py "Send reply"), and when
    Claude found everything your review asked for addressed (the entry's `approval`,
    watcher/approval.py), the page carries "Approve" too or "Re-approve", which posts
    `approval_text` (the click is your approval)."""
    url = e["url"]
    st = e.get("st") or {}
    jobs = e.get("jobs") or []
    ok = e.get("approval") or {}
    hover = [f"Not ready to approve: {ok['why']}" if ok.get("why") else "",
             f"{_who(st.get('author', ''), nick)} re-requested your review "
             f"{when(st['rerequested_at'])}" if st.get("rerequested_at") else "",
             reapproval_hold(jobs)]
    check = e.get("check")
    page_link = _page_link(url, e.get("title") or "", jobs, check)
    emit(row_text(e), href=page_link or latest_reply_link(jobs, url), tooltip=_tooltip(e, *hover))
    if check:
        standing_rows(check, nick, url, page_link)
    for job in jobs:
        # The check's own lines cover every comment, so only @mentions are left to list.
        if not check or job.get("trigger") == "mention":
            response_row(job, nick, url)
    emit("-----")
    ready = [j for j in jobs if j["status"] == "ready"]
    _open_pr(url)
    head = st.get("head_sha") or ((jobs[0].get("pr") or {}).get("head") if jobs else "") or ""
    if ready or check:
        # Re-running the review would only repeat the one already given.
        emit("--Open in Claude", bash=str(REVIEW_MENU), param1="--open-claude",
             param2=_key(url), param3=head, terminal="false")
    else:
        _draft_actions(_key(url), head, url)
    _approve_line(*followup_approval(e, jobs))
    _dismiss(e, jobs)


def standing_rows(check: dict, nick: dict[str, str], pr_url: str, page_link: str = "") -> None:
    """How the author answered your review (watcher/standing.py): the one-line count,
    which opens the follow-up page (`page_link`),
    each comment of yours with its kind as a square (triage/comment_kind.py SQUARES) and
    what became of it, linked to its thread (one that needs your judgment also says what
    the author did and the choice it leaves you), then each change
    you didn't ask for, linked to the new commits."""
    from watcher import standing
    st, new_code = check["standing"], new_commits_link(check, pr_url)

    def named(text: str) -> str:
        return re.sub(r"@([\w-]+)", lambda m: _who(m.group(1), nick), text)

    emit(f"--**{sanitize(st['line'])}**", href=page_link or new_code, color=TITLE_COLOR, md="true")
    for item in st["items"]:
        text = sanitize(named(standing.item_text(item)))
        emit(f"--{truncate(text, 110)}", href=item["url"] or pr_url,
             tooltip=sanitize(named(item["note"])))
        for detail in standing.details(item):
            for i, part in enumerate(textwrap.wrap(sanitize(named(detail)), 100)):
                emit(f"--{TREE_INDENT * 2}{'↳ ' if not i else NO_DOT}{part}",
                     href=item["url"] or pr_url)
    for n in st["new"]:
        emit(f"--🆕 {truncate(sanitize(named(n['what'])), 105)}", href=new_code,
             tooltip=sanitize(named(n["why"])))


# Follow-up triggers whose responses link to a reply, a fix and your comment.
_LINKED = ("reply", "outdated", "moved", "change_request", "mention")
_LINK_ICONS = {"reply": "💬", "fix": "🔧", "yours": "↩︎"}


def response_row(job: dict, nick: dict[str, str], pr_url: str) -> None:
    """One response under a follow-up: its line, which opens the author's reply (or the
    fix, when they only pushed), and a small submenu of links: the reply, each commit and
    line Claude cited as the fix, and your comment."""
    links = []
    if job.get("trigger") in _LINKED:
        try:
            from watcher import followup
            links = followup.job_links(job)
        except Exception:  # noqa: BLE001 — the row still shows without its links
            links = []
    who = _who(job.get("actor") or "", nick)
    fix = next((l for l in links if l[0] == "fix"), None)
    text = _response_text(job, nick) + (f" · fixed in {fix[1].split()[1]}" if fix else "")
    emit(f"--{truncate(sanitize(text), 120)}", href=response_link(job, pr_url),
         tooltip=sanitize(job.get("error") or ""))
    for kind, label, link in links:
        label = f"{who}'s {label}" if kind == "reply" else label
        emit(f"----{_LINK_ICONS[kind]} {truncate(sanitize(label), 90)}", href=link)
    if job.get("trigger") == "settle" and job.get("status") == "ready":
        emit("----🔧 Only the new commits", href=new_commits_link(job, pr_url))
        for m in job.get("merged_prs") or []:
            by = priority.names(m.get("approvers") or [], nick) or "nobody"
            emit(f"----↪︎ #{m['number']} {truncate(sanitize(m.get('title') or ''), 60)} · "
                 f"approved by {by}", href=m.get("url") or pr_url)


def other_block(e: dict, nick: dict[str, str], depth: int = 0) -> None:
    """A row with nothing for you to do; why is in its tooltip. `depth` 1 nests it in
    the Already N+ approvals or Nothing needed submenu. A PR from the review triage (a parked review, one
    already well approved, …) opens its draft and keeps Open in Claude; only a parked review,
    which is still owed, also offers a review run. A PR you approved offers no draft at all: the auto-drafter stops updating its
    draft once you approve, so the draft could only be out of date, and Open in Claude
    starts from the PR itself."""
    url = e["url"]
    top, sub = "--" * depth, "--" * (depth + 1)
    st = e.get("st") or {}
    done = st.get("bucket") == "done"
    link, about = ("", "") if done or not st.get("head_sha") else draft_link(url, st["head_sha"])
    emit(top + row_text(e), href=link or url, tooltip=_tooltip(e, about))
    if link:
        _open_pr(url, sub)
    if done:
        _claude_item(f"{sub}Open in Claude", _status_prompt(f"Let's look at the PR {url}.", url), e)
    elif st.get("pr_url") and st.get("head_sha"):
        # A parked review is still owed (on hold until CI passes, say); the rest need
        # nothing from you.
        _draft_actions(_key(url), st["head_sha"], url, sub,
                       offer_review=st.get("tier") == PARKED_TIER)


def nested(draw) -> None:
    """Run `draw` and print what it emits one submenu level down, so any block (a row
    and its own submenu) can sit inside a collapsed section."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        draw()
    for line in buf.getvalue().splitlines():
        print("--" + line)


def _pr_count(entries: list[dict]) -> int:
    """How many PRs `entries` hold, counting each PR of a Jira group."""
    return sum(len(e["children"]) if e.get("kind") == "group" else 1 for e in entries)


def subsection_title(text: str) -> None:
    """A subsection inside a section ('Pod mates (1)'): the section title's color,
    smaller and not bold, indented under it."""
    emit(f"{NO_DOT}{text}", color=TITLE_COLOR, size="12")


def section(title: str, entries: list[dict], nick: dict[str, str], required: int) -> bool:
    """One section: its title with the PR count, then every row. Nothing when empty.
    Returns whether it drew anything."""
    if not entries:
        return False
    section_title(f"{title} ({_pr_count(entries)})")
    for e in entries:
        entry_block(e, nick, required)
    return True


def your_prs(sections: dict, nick: dict[str, str], required: int) -> bool:
    """Your PRs, then a button that copies them as a message for the team
    (`copy_my_prs`) when at least one needs someone else's review."""
    import share_prs
    drew = section(priority.YOURS_NAME, sections.get("yours") or [], nick, required)
    if drew and share_prs.shareable([e["row"] for e in sections.get("mine") or []], required):
        emit("Copy PRs that need review", bash=str(LAUNCHER), param1="--copy-my-prs",
             terminal="false", sfimage="doc.on.doc",
             tooltip="A message for your team: how long each has been up for review, who to "
                     "thank, and whether new commits need reading or only merged main")
    return drew


def qa_section(sections: dict, nick: dict[str, str], required: int) -> bool:
    """Your PRs whose code review is done, by where each stands with QA, then a button that
    copies the ones that still need a tester (`copy_for_qa`)."""
    entries = sections.get("review_done") or []
    drew = section(priority.REVIEW_DONE_NAME, entries, nick, required)
    if _needs_tester(sections):
        emit("Copy PRs ready for QA", bash=str(LAUNCHER), param1="--copy-for-qa",
             terminal="false", sfimage="doc.on.doc",
             tooltip="A message for testers: each ticket that needs one, its branch and its PR")
    return drew


def _needs_tester(sections: dict) -> list[dict]:
    """The rows of your PRs that are done with code review, that nobody is testing yet, and
    whose ticket tells a tester what to do."""
    return [e["row"] for e in sections.get("mine") or []
            if e.get("qa") in (qa.HANDOFF, qa.QUEUED) and not priority.lacks_test_steps(e["row"])]


def mine_rows_with_tickets(me: str, cfg: dict) -> list[dict]:
    """Your open PRs from GitHub (triage/mine.py), each with its Jira ticket's status as
    `ticket` ({} when the title has no key or Jira couldn't be read)."""
    from triage import jira
    from triage import mine as M
    rows = M.mine_triage(me, set((cfg.get("watcher") or {}).get("bots") or []))
    keys = {}
    for r in rows:
        m = priority.TICKET_RE.search(r.get("title") or "")
        keys[r["url"]] = m.group(0) if m else ""
    found = jira.statuses(keys.values(), cfg)
    return [{**r, "ticket": found.get(keys[r["url"]]) or {}} for r in rows]


def _fresh_cache() -> dict:
    """The cached data, with your PRs read again from GitHub and Jira when the cache is older
    than REFRESH_TTL or predates a field the copied messages need, so a merged PR isn't
    shared. Raises when that read fails."""
    cache = load_cache() or {}
    age = cache_age(cache)
    if (age is not None and age <= REFRESH_TTL
            and all("ticket" in r and "head_ref" in r
                    and (not r["ticket"] or "test_steps" in r["ticket"]) for r in cache.get("mine") or [])):
        return cache
    cfg = settings.load()
    me = cfg.get("me") or cache.get("me") or ""
    if not me:
        raise RuntimeError("Set `me` in ~/.config/pr-digest/config.toml")
    return {**cache, "mine": mine_rows_with_tickets(me, cfg)}


def _reason(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def _copy_message(build, nothing: str) -> None:
    """Copy what `build(cache)` returns, (how many PRs, plain text, HTML), and say so in a
    banner; with no PRs, or when anything fails, copy nothing and say why."""
    import notify
    import share_prs
    try:
        n, text, html = build(_fresh_cache())
        if not n:
            notify.banner("No PRs to share", "", nothing)
            return
        share_prs.copy(text, html)
        notify.banner(f"Copied {n} PR{'' if n == 1 else 's'}", "", "Paste it in your team chat.")
    except Exception as exc:  # noqa: BLE001 — a click has no terminal to show a traceback
        notify.banner("Couldn't copy your PRs", "", _reason(exc))


def copy_my_prs() -> None:
    """Copy your PRs that need a review as a message for the team (share_prs.py)."""
    import share_prs

    def build(cache: dict) -> tuple[int, str, str]:
        rows, required = cache.get("mine") or [], _required_approvals()
        return (len(share_prs.shareable(rows, required)),
                *share_prs.message(rows, _people(fetch=True), required))
    _copy_message(build, "None of your PRs needs someone else's review.")


def copy_for_qa() -> None:
    """Copy your PRs that need a tester as a message for QA (share_prs.py)."""
    import share_prs

    def build(cache: dict) -> tuple[int, str, str]:
        rows = _needs_tester(menu_sections(cache, _people()))
        browse = (settings.load().get("jira") or {}).get("browse_url") or ""
        return len(rows), *share_prs.qa_message(rows, browse, _required_approvals())
    _copy_message(build, "Nothing that's done with code review is ready for a tester.")


def hand_to_qa(url: str) -> None:
    """Move the ticket of your PR at `url` out of code review to where QA picks it up
    (triage/qa.py `move`), after reading GitHub again: a change request or comment that
    arrived since the menu was drawn stops it. Says what happened in a banner."""
    import notify
    from triage import mine as M
    try:
        cfg = settings.load()
        cache = load_cache() or {}
        old = next((r for r in cache.get("mine") or [] if r["url"] == url), None)
        if not old or not (old.get("ticket") or {}).get("key"):
            raise RuntimeError("that PR isn't in the menu's data any more; refresh and retry")
        owner, name, _, num = url.split("/")[-4:]
        row = M.row_for(owner, name, int(num), old["title"], url, cfg.get("me") or cache["me"],
                        set((cfg.get("watcher") or {}).get("bots") or []))
        fresh = menu_sections({**cache, "mine": [{**row, "ticket": old["ticket"]}]}, _people())
        if not any(e.get("qa") for e in fresh["mine"]):
            raise RuntimeError("its code review isn't done any more")
        key = old["ticket"]["key"]
        status = qa.move(key, cfg["jira"]["cli"], qa.read_status)
        notify.banner(f"{key} is in {status}", "", "Copy PRs ready for QA to ask for a tester."
                      if status == "Ready for Team Testing" else "Tell QA it's ready.")
        set_marker()
        kick_background_fetch()
    except Exception as exc:  # noqa: BLE001 — a click has no terminal to show a traceback
        notify.banner("The ticket wasn't moved", "", _reason(exc))


def review_section(title: str, split: dict, nick: dict[str, str], required: int) -> bool:
    """New reviews or Older reviews: your pod mates' PRs under "Pod mates" first, then
    everyone else's. With no pod mate PR, no subsections at all."""
    pod, rest = split.get("pod") or [], split.get("rest") or []
    if not pod and not rest:
        return False
    section_title(f"{title} ({_pr_count(pod) + _pr_count(rest)})")
    for name, rows in (("Pod mates", pod), ("Everyone else", rest)):
        if pod and rows:
            subsection_title(f"{name} ({_pr_count(rows)})")
        for e in rows:
            entry_block(e, nick, required)
    return True


def work_rows(sections: dict, nick: dict[str, str], required: int = 2) -> None:
    """The sections of work, in the order to do them: Replies to you (someone is
    waiting on you), Your PRs, Code review done, New reviews, Older reviews. The dot on each row is its
    priority (triage/priority.py); the section is what kind of work it is."""
    drew = [section(priority.REPLIES_NAME, sections.get("replies") or [], nick, required),
            your_prs(sections, nick, required),
            qa_section(sections, nick, required),
            review_section(priority.NEW_NAME, sections.get("new_reviews") or {}, nick, required),
            review_section(priority.OLDER_NAME, sections.get("older_reviews") or {}, nick,
                           required)]
    if not any(drew):
        emit("Nothing needs you right now", color="#6b6b70")


def note_rows(sections: dict, nick: dict[str, str], required: int = 2) -> None:
    """What doesn't need you: FYIs (⚪) and Done for you (✅) listed, then collapsed
    submenus: others' PRs waiting on their author, Already N+ approvals (N) and Nothing
    needed (N)."""
    fyi_rows(sections.get("fyi") or [])
    done_rows(sections.get("done") or [], nick)
    waiting = sections.get("waiting_others") or []
    if waiting:
        section_title(f"{priority.WAITING_ON_AUTHORS_NAME} ({_pr_count(waiting)})")
        nested(lambda: [entry_block(e, nick, required) for e in waiting])
    for key, name in (("approved", priority.approved_name(required)),
                      ("nothing", priority.NOTHING_NAME)):
        if sections.get(key):
            section_title(f"{name} ({len(sections[key])})")
            for e in sections[key]:
                other_block(e, nick, depth=1)


def render_menu(sections: dict, *, spinner: bool, error: str | None,
                have_data: bool, nick: dict[str, str], required: int = 2) -> None:
    title = sections.get("title") or "✓"

    # --- menu bar title (single line) ---
    if spinner:
        emit("" if title == "✓" else title, sfimage="arrow.triangle.2.circlepath")
    elif error and not have_data:
        emit(sfimage="exclamationmark.triangle", sfcolor="orange")
    else:
        emit(title)

    print("---")

    if error:
        emit("Couldn't refresh from GitHub", sfimage="exclamationmark.triangle",
             sfcolor="orange", color="#d08770")
        emit(sanitize(error), color="#888888")
        emit("Retry", bash=str(LAUNCHER), param1="--fetch", terminal="false",
             sfimage="arrow.clockwise")
        print("---")

    if not have_data:
        emit("Sorting your PRs… (about a minute the first time)", color="#888888")
    else:
        work_rows(sections, nick, required)
        print("---")
        note_rows(sections, nick, required)

    # --- footer actions ---
    print("---")
    emit("Refresh now", bash=str(LAUNCHER), param1="--fetch", terminal="false",
         sfimage="arrow.clockwise")
    emit(f"Updated {cache_label()} · {watcher_label()}", color="#888888")
    shadow_line()
    emit("Hold ⌥ to dismiss a row until something new happens on it", color="#888888",
         size="12")


def shadow_line() -> None:
    """While the automatic actions run in shadow, one grey footer line with the shadow
    ledger's tally (watcher/shadow.py); clicking it opens the report."""
    try:
        from watcher import shadow
        entries = shadow.ledger()
        if not entries:
            return
        out = [e["outcome"] for e in entries if e["event"] == shadow.RESOLVED]
        same = sum(1 for o in out if o in (shadow.MATCH, shadow.AGREED))
        differ = sum(1 for o in out if o in (shadow.MISMATCH, shadow.PARTIAL, shadow.MISSED))
        waiting = len(shadow.load_open())
        skipped = sum(1 for e in entries if e["event"] == shadow.SKIPPED)
        never = f" · {skipped} never judged" if skipped else ""
        _read_item(f"Shadow log: {same} same as you · {differ} different · {waiting} waiting{never}",
                   str(shadow.write_report()))
    except Exception:  # noqa: BLE001 — the menu must render without it
        pass


def _people(fetch: bool = False):
    """GitHub profile names (names.py); the instant render only reads the cache."""
    try:
        import names
        return names.book(fetch=fetch)
    except Exception:  # noqa: BLE001
        return {}


def _reviews_on() -> bool:
    """False when review.reviewer_agent is empty: the menu offers no reviews."""
    try:
        return bool(settings.load()["review"]["reviewer_agent"])
    except Exception:  # noqa: BLE001
        return True


def _draft_states(data: dict) -> dict[str, dict] | None:
    """Each review candidate's automatic draft state (review/auto_draft.py states), or
    None while `[review] auto_draft` is off or the states can't be read, which leaves
    the review rows as they are without automatic drafts."""
    try:
        import time

        from review import auto_draft
        cfg = settings.load()
        if not auto_draft.enabled(cfg):
            return None
        sts = auto_draft.candidates(data)
        return auto_draft.states(sts, auto_draft.all_jobs(), auto_draft.records_for(sts),
                                 time.time(), cfg["review"]["fallback_minutes"], menu=True)
    except Exception:  # noqa: BLE001 — the menu must render
        return None


def _required_approvals() -> int:
    try:
        return int(settings.load()["watcher"]["required_approvals"])
    except Exception:  # noqa: BLE001
        return 2


def load_dismissed() -> dict[str, str]:
    """PRs whose row you dismissed: url → the activity timestamp at the time. The
    row gets its dot back once something newer happens on it."""
    try:
        data = json.loads((state_dir() / "dismissed.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def dismiss(url: str, acted_at: str, job_ids: str = "") -> None:
    """Take a row's dot away until activity newer than `acted_at` arrives: record it
    for the menu, tell the watcher (so the next response notifies afresh), and
    dismiss the row's follow-up jobs."""
    data = load_dismissed()
    data[url] = acted_at or datetime.now(timezone.utc).isoformat()
    try:
        (state_dir() / "dismissed.json").write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    try:
        from watcher import followup, state
        state.mark_cleared(url, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for jid in filter(None, job_ids.split(",")):
            followup.dismiss(jid)
    except Exception:  # noqa: BLE001 — the menu must keep working without the watcher
        pass


def _settle_soon() -> None:
    """Have the watcher run a tick now (watcher/__main__.py `settle`), so a dismissed
    row's popup is withdrawn within seconds."""
    try:
        from watcher import __main__ as watcher_main
        watcher_main.settle_soon()
    except Exception:  # noqa: BLE001 — the menu must keep working without the watcher
        pass


def _followup_jobs() -> list[dict]:
    try:
        from watcher import followup
        return followup.all_jobs()
    except Exception:  # noqa: BLE001 — the menu must render even if the watcher can't load
        return []


def _approval_needs() -> dict[str, dict]:
    """PR url → what your approval waits on (watcher/approval.py `needs`), from the
    watcher's state file; {} when it can't be read."""
    try:
        prs = json.loads((REPO_DIR / "state" / "watcher" / "state.json").read_text())["prs"]
        return {n["url"].rstrip("/"): n for n in (v.get("approval") for v in prs.values()) if n}
    except Exception:  # noqa: BLE001 — the menu must render even if the state can't load
        return {}


def _autofix_jobs() -> list[dict]:
    try:
        from watcher import autofix
        return autofix.all_jobs()
    except Exception:  # noqa: BLE001 — the menu must render even if the watcher can't load
        return []


def _org() -> str:
    try:
        return settings.load()["org"]
    except Exception:  # noqa: BLE001
        return "avetta"


def watcher_label() -> str:
    """One footer line on the watcher's health, from its state file."""
    path = REPO_DIR / "state" / "watcher" / "state.json"
    try:
        st = json.loads(path.read_text())
    except (OSError, ValueError):
        return "Watcher: not running (bin/watcher install)"
    backoff = st.get("backoff") or {}
    if backoff.get("fails"):
        return f"Watcher: GitHub failing ({backoff['fails']}×) — {sanitize(backoff.get('last_error', ''))[:60]}"
    last = st.get("last_ok_at")
    if not last:
        return "Watcher: waiting for its first check"
    when = datetime.fromisoformat(last.replace("Z", "+00:00")).astimezone()
    return f"Watcher checked {when:%H:%M}"


def cache_label() -> str:
    cache = load_cache()
    if not cache or not cache.get("fetched_at"):
        return "—"
    try:
        when = datetime.fromisoformat(cache["fetched_at"]).astimezone()
        return f"{when:%H:%M}"
    except ValueError:
        return "—"


def demo_data() -> dict:
    """Fake triage output for screenshots/docs (PR_DIGEST_DEMO=1) — no token, no
    network."""
    now = datetime.now(timezone.utc)
    return {
        "me": "you",
        "reviews": {
            "needs_you": [
                {"pr_url": "https://github.com/acme/api/pull/88", "title": "ABC-12: tokenizer v3",
                 "tickets": ["ABC-12"], "author": "aturing", "tier": 1, "head_sha": "",
                 "reason": "not reviewed yet", "tags": ["asked you directly", "waiting 2d"]},
            ],
            "author": [
                {"pr_url": "https://github.com/acme/widgets/pull/137", "title": "Dark mode",
                 "author": "rsmith", "reason": "you commented; no new commits or replies since"},
            ],
            "well_approved": [], "done": [], "unreadable": [],
        },
        "mine": [
            {"repo": "widgets", "number": 142, "url": "https://github.com/acme/widgets/pull/142",
             "title": "ABC-9: fix flaky checkout total", "isDraft": False, "waiting": True,
             "blockers": [], "unanswered_comments": [],
             "answered_change_requests": [
                 {"author": "mira", "at": (now - timedelta(days=5)).isoformat(), "url": "",
                  "rerequested_at": (now - timedelta(days=4)).isoformat()}],
             "approvals": [
                 {"author": "aturing", "at": (now - timedelta(days=6)).isoformat(),
                  "url": "", "ordinal": 1},
                 {"author": "rsmith", "at": (now - timedelta(hours=2)).isoformat(),
                  "url": "", "ordinal": 2}],
             "requested": ["mira"],
             "threads_waiting": [
                 {"path": "src/total.py", "last_author": "rsmith", "author": "rsmith",
                  "last_at": (now - timedelta(hours=2)).isoformat(), "url": "",
                  "kind": "suggestion", "summary": "Add a test for an empty cart.",
                  "bodies": [{"author": "rsmith", "body": "**Suggestion:** Add a test for an empty cart."}]},
                 {"path": "src/total.py", "last_author": "rsmith", "author": "rsmith",
                  "last_at": (now - timedelta(hours=2)).isoformat(), "url": "",
                  "kind": "nit", "summary": "Rename `t` to `total`.",
                  "bodies": [{"author": "rsmith", "body": "**Nit:** Rename `t` to `total`."}]}]},
            {"repo": "api", "number": 90, "url": "https://github.com/acme/api/pull/90",
             "title": "ABC-14: paginate the orders list", "isDraft": False, "waiting": False,
             "blockers": [], "threads_waiting": [], "unanswered_comments": [],
             "answered_change_requests": [], "requested": ["aturing", "mira"],
             "approvals": [{"author": "rsmith", "at": (now - timedelta(days=1)).isoformat(),
                            "url": "", "ordinal": 1}]},
        ],
        "legacy": [],
        "fetched_at": (now - timedelta(minutes=1)).isoformat(),
    }


# --------------------------------------------------------------------------- #
def menu_sections(data: dict, nick: dict[str, str]) -> dict:
    """`build_sections` for `data` with the live local state the menu uses."""
    return build_sections(data, _followup_jobs(), load_dismissed(), _required_approvals(), nick,
                          prio=_priority_settings(), autofix_jobs=_autofix_jobs(),
                          drafts=_draft_states(data) if data else None,
                          approval_needs=_approval_needs(), settle=_settle())


def main() -> int:
    args = sys.argv[1:]

    if os.environ.get("PR_DIGEST_DEMO"):
        sections = build_sections(demo_data(), [])
        render_menu(sections, spinner="--spinner" in args, error=None, have_data=True,
                    nick={})
        return 0

    if "--fetch" in args:
        # Mark in-flight and redraw first, so "Refresh now" / "Retry" also show the
        # spinner; fetch_and_cache clears the marker when done.
        set_marker()
        trigger_refresh()
        fetch_and_cache(trigger_redraw=True)
        return 0

    if "--copy-my-prs" in args:
        copy_my_prs()
        return 0

    if "--copy-for-qa" in args:
        copy_for_qa()
        return 0

    if "--hand-to-qa" in args:
        hand_to_qa(args[args.index("--hand-to-qa") + 1])
        return 0

    if "--dismiss-done" in args:
        rest = args[args.index("--dismiss-done") + 1:] + [""]
        dismiss_done(rest[0])
        trigger_refresh()
        return 0

    for flag in ("--dismiss", "--dismiss-mine"):
        if flag in args:
            i = args.index(flag)
            rest = args[i + 1:] + ["", "", ""]
            if rest[0]:
                dismiss(rest[0], rest[1], rest[2])
                _settle_soon()
            trigger_refresh()
            return 0

    # --- render mode: instant, from cache ---
    cache = load_cache() or {}
    have_data = "reviews" in cache
    age = cache_age(cache) if have_data else None

    fetching = is_fetching()
    if not fetching and (age is None or age > REFRESH_TTL):
        set_marker()
        kick_background_fetch()
        fetching = True

    required = _required_approvals()
    nick = _people()
    sections = menu_sections(cache if have_data else {}, nick)
    sections["fyi"] = fyi_items()
    render_menu(sections, spinner=fetching, error=cache.get("error"),
                have_data=have_data, nick=nick, required=required)
    return 0


if __name__ == "__main__":
    sys.exit(main())

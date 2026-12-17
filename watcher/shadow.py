"""The shadow ledger: what pr-digest would have done on its own, set against what you did.

While the automatic actions run in shadow or dry run (`[watcher] auto_settle = "shadow"`,
`[autofix] dry_run`), every decision they make is written here as a prediction, and each
watcher tick (`reconcile`) reads the PR from GitHub and records what you actually did,
by hand or through a Claude session (both post as you), and whether it matched.

Predictions (`kind`):

  reapprove     auto-settle would re-approve someone's PR at `head`.
                match: you approved. mismatch: you requested changes, or commented
                asking for more without approving.
  autofix       auto-fix would have committed a fix for a reviewer's comment on your PR
                (the files and the one-line summary it would commit).
                match: your own commits after the comment changed the same files, and
                the thread is answered. partial: they changed some of the same files, or
                more. mismatch: you answered the thread with no code change to those files.
  ack           auto-settle would treat a reviewer's acknowledgement on your PR ("thanks",
                "sounds good") as answered and resolve its thread.
                match: you didn't reply to it. mismatch: you replied anyway.
  hold_reapprove, hold_autofix
                the automation would have left it to you (and why). These catch what it
                misses: "missed" when you then did what it held back from (approved, or
                changed the commented file yourself); "agreed" when you didn't.

Skips (`event` "skipped", kind `skip_autofix`) are not predictions: an auto-fix job that
stopped before its assessment (the comment's file changed after it, the thread was
already answered) is logged once so the report can say which comments the automation
never judged, and why. Nothing resolves a skip.

Every outcome other than those is "inconclusive": the PR closed, the head moved first,
or SHADOW_DAYS passed with no action. Each prediction is logged once (`key`) and
resolved once.

Files, all under output/shadow/ (git-ignored):
  ledger.jsonl   append-only: one {"event": "predicted" | "resolved", ...} line each.
  open.json      predictions still waiting for an outcome.
  report.md      the summary `bin/watcher shadow-report` writes: counts by kind and
                 outcome, then every mismatch and miss with its links.

Times in the ledger are UTC ISO; the report shows local time. Turn it off with
`[watcher] shadow_log = false`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402

DIR = settings.REPO_DIR / "output" / "shadow"
SHADOW_DAYS = 7
PREDICTED, RESOLVED, SKIPPED = "predicted", "resolved", "skipped"
MATCH, PARTIAL, MISMATCH, MISSED, AGREED, INCONCLUSIVE = (
    "match", "partial", "mismatch", "missed", "agreed", "inconclusive")


def _now_iso(now: float | None = None) -> str:
    return datetime.fromtimestamp(now if now is not None else time.time(), timezone.utc
                                  ).isoformat(timespec="seconds").replace("+00:00", "Z")


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def enabled(cfg: dict) -> bool:
    return bool((cfg.get("watcher") or {}).get("shadow_log", True))


def _append(entry: dict, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "ledger.jsonl", "a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def load_open(folder: Path | None = None) -> dict[str, dict]:
    try:
        return json.loads(((folder or DIR) / "open.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_open(data: dict, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "open.tmp"
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, folder / "open.json")


def ledger(folder: Path | None = None) -> list[dict]:
    try:
        lines = ((folder or DIR) / "ledger.jsonl").read_text().splitlines()
    except OSError:
        return []
    return [json.loads(ln) for ln in lines if ln.strip()]


def predict(kind: str, key: str, pr: dict, detail: dict, folder: Path | None = None,
            now: float | None = None) -> bool:
    """Log a would-be action once per `key`. `pr` needs id, repo, number, url (and
    title); `detail` is what it would have done. Returns whether it was new."""
    folder = folder or DIR
    data = load_open(folder)
    if key in data or any(e.get("key") == key for e in ledger(folder)):
        return False
    entry = {"event": PREDICTED, "key": key, "kind": kind, "at": _now_iso(now),
             "pr": {k: pr.get(k) for k in ("id", "repo", "number", "url", "title")},
             **detail}
    _append(entry, folder)
    data[key] = entry
    _save_open(data, folder)
    return True


def resolve(key: str, outcome: str, what: str, folder: Path | None = None,
            now: float | None = None, **extra) -> None:
    folder = folder or DIR
    data = load_open(folder)
    pred = data.pop(key, None)
    if pred is None:
        return
    _append({"event": RESOLVED, "key": key, "kind": pred["kind"], "at": _now_iso(now),
             "predicted_at": pred["at"], "pr": pred["pr"], "outcome": outcome,
             "what_you_did": what, **extra}, folder)
    _save_open(data, folder)


def skip(kind: str, key: str, pr: dict, detail: dict, folder: Path | None = None,
         now: float | None = None) -> bool:
    """Log once per `key` that the automation stopped before judging something (no
    prediction, nothing to resolve). Returns whether it was new."""
    folder = folder or DIR
    if any(e.get("key") == key for e in ledger(folder)):
        return False
    _append({"event": SKIPPED, "key": key, "kind": kind, "at": _now_iso(now),
             "pr": {k: pr.get(k) for k in ("id", "repo", "number", "url", "title")},
             **detail}, folder)
    return True


# --- what you did, judged against a prediction -------------------------------------------


def _mine_after(items: list[dict], me: str, since: float, stamp: str) -> list[dict]:
    return [i for i in items if i.get("author") == me and _ts(i.get(stamp)) > since]


def judge_reapprove(pred: dict, snap: dict, me: str) -> tuple[str, str] | None:
    """(outcome, what you did) once your decision is in, or None to keep waiting."""
    since = _ts(pred["at"])
    held = pred["kind"] == "hold_reapprove"
    reviews = sorted(_mine_after(snap.get("reviews") or [], me, since, "submitted_at"),
                     key=lambda r: r.get("submitted_at") or "")
    said = [c for t in snap.get("threads") or [] for c in t["comments"]
            if c["author"] == me and _ts(c.get("created_at")) > since]
    said += _mine_after(snap.get("issue_comments") or [], me, since, "created_at")
    for r in reviews:
        if r["state"] == "APPROVED":
            extra = f" (and commented: {_clip(said[0]['body'])})" if said else ""
            if held:
                return MISSED, f"you approved {_when(r)} though auto-settle held{extra}"
            return (PARTIAL if said else MATCH), f"you approved {_when(r)}{extra}"
        if r["state"] == "CHANGES_REQUESTED":
            return (AGREED if held else MISMATCH), f"you requested changes {_when(r)}: {_clip(r.get('body'))}"
    return None   # comments alone don't settle it: you may still approve after them


def judge_autofix(pred: dict, snap: dict, me: str, commits=None) -> tuple[str, str] | None:
    """Judged once the thread is answered: you replied in it or resolved it."""
    thread = next((t for t in snap.get("threads") or [] if t["id"] == pred.get("thread_id")), None)
    if thread is None:
        return None
    since = _ts(pred["at"])
    replies = [c for c in thread["comments"] if c["author"] == me and _ts(c.get("created_at")) > since]
    if not replies and not thread.get("resolved"):
        return None
    yours = commits(pred) if commits else set()
    want = set(pred.get("files") or []) | {pred.get("path")} - {None, ""}
    said = f" and replied: {_clip(replies[-1]['body'])}" if replies else " and resolved it"
    held = pred["kind"] == "hold_autofix"
    if yours is None:
        return INCONCLUSIVE, "couldn't read your commits since the comment" + said
    if not (yours & want):
        changed = f"changed {', '.join(sorted(yours))}" if yours else "made no code change"
        return (AGREED if held else MISMATCH), f"you {changed}{said}"
    if held:
        return MISSED, f"you changed {', '.join(sorted(yours & want))}{said} (auto-fix held: {pred.get('reason', '')})"
    if yours == want:
        return MATCH, f"you changed the same files ({', '.join(sorted(yours))}){said}"
    return PARTIAL, (f"you changed {', '.join(sorted(yours))}; auto-fix would have changed "
                     f"{', '.join(sorted(want))}{said}")


def judge_ack(pred: dict, snap: dict, me: str) -> tuple[str, str] | None:
    since = _ts(pred.get("ack_at") or pred["at"])
    if not pred.get("thread_id"):   # a top-level acknowledgement: any later comment of yours
        later = _mine_after(snap.get("issue_comments") or [], me, since, "created_at")
        return (MISMATCH, f"you replied anyway: {_clip(later[-1]['body'])}") if later else None
    thread = next((t for t in snap.get("threads") or [] if t["id"] == pred.get("thread_id")), None)
    if thread is None:
        return None
    replies = [c for c in thread["comments"] if c["author"] == me and _ts(c.get("created_at")) > since]
    if replies:
        return MISMATCH, f"you replied anyway: {_clip(replies[-1]['body'])}"
    if thread.get("resolved"):
        return MATCH, "the thread was resolved with no reply from you"
    return None


JUDGES = {"reapprove": judge_reapprove, "hold_reapprove": judge_reapprove,
          "autofix": judge_autofix, "hold_autofix": judge_autofix, "ack": judge_ack}


def reconcile(snaps: dict[str, dict], me: str, folder: Path | None = None,
              now: float | None = None, commits=None) -> list[tuple[str, str, str]]:
    """Resolve every open prediction whose PR snapshot (`snaps`: PR node id -> watcher/gh.py
    normalized PR, or None when it couldn't be read) shows your action. `commits(pred)`
    returns the files your commits since the prediction changed (None when unknown).
    Returns [(key, outcome, what)] resolved this pass."""
    folder = folder or DIR
    now = time.time() if now is None else now
    done = []
    for key, pred in list(load_open(folder).items()):
        snap = snaps.get((pred.get("pr") or {}).get("id"))
        if snap is None:
            continue
        judge = JUDGES.get(pred["kind"])
        verdict = None
        if judge is judge_autofix:
            verdict = judge(pred, snap, me, commits)
        elif judge:
            verdict = judge(pred, snap, me)
        if verdict is None:
            if snap.get("state") in ("MERGED", "CLOSED"):
                no_act = pred["kind"] == "ack"   # leaving an ack alone is the predicted action
                verdict = ((MATCH, "you never replied before the PR closed") if no_act else
                           (AGREED, "you left it and the PR closed") if pred["kind"].startswith("hold")
                           else (INCONCLUSIVE, f"the PR {snap['state'].lower()} before you acted"))
            elif pred["kind"] == "reapprove" and pred.get("head") and snap.get("head") != pred["head"]:
                verdict = INCONCLUSIVE, "the author pushed again before you acted"
            elif now - _ts(pred["at"]) >= SHADOW_DAYS * 86400:
                verdict = ((MATCH, f"you didn't reply in {SHADOW_DAYS} days") if pred["kind"] == "ack"
                           else (AGREED, f"you left it for {SHADOW_DAYS} days")
                           if pred["kind"].startswith("hold")
                           else (INCONCLUSIVE, f"no action from you in {SHADOW_DAYS} days"))
        if verdict:
            resolve(key, verdict[0], verdict[1], folder, now)
            done.append((key, *verdict))
    return done


def _when(item: dict) -> str:
    import status_report
    return f"at {status_report.local(item.get('submitted_at') or item.get('created_at'))}"


def _clip(text: str | None, n: int = 140) -> str:
    one = " ".join((text or "").replace("Drafted with Claude 🤖", "").split())
    return one if len(one) <= n else one[:n - 1] + "…"


# --- the report ---------------------------------------------------------------------------

KIND_WORDS = {"reapprove": "Re-approve someone's PR", "autofix": "Auto-fix a comment on your PR",
              "ack": "Clear a reviewer's acknowledgement", "hold_reapprove": "Held a re-approval for you",
              "hold_autofix": "Held an auto-fix for you"}


def report(folder: Path | None = None) -> str:
    import status_report
    folder = folder or DIR
    entries = ledger(folder)
    preds = {e["key"]: e for e in entries if e["event"] == PREDICTED}
    results = [e for e in entries if e["event"] == RESOLVED]
    opened = load_open(folder)
    lines = [f"# Shadow ledger, {status_report.local(time.time())}", "",
             "What pr-digest would have done on its own, against what you did.", "",
             "| Would have | Predicted | Match | Partial | Mismatch | Missed | Agreed (held) | Inconclusive | Waiting |",
             "|---|---|---|---|---|---|---|---|---|"]
    for kind, word in KIND_WORDS.items():
        n = sum(1 for p in preds.values() if p["kind"] == kind)
        if not n:
            continue
        by = {o: sum(1 for r in results if r["kind"] == kind and r["outcome"] == o)
              for o in (MATCH, PARTIAL, MISMATCH, MISSED, AGREED, INCONCLUSIVE)}
        waiting = sum(1 for p in opened.values() if p["kind"] == kind)
        lines.append(f"| {word} | {n} | {by[MATCH]} | {by[PARTIAL]} | {by[MISMATCH]} | "
                     f"{by[MISSED]} | {by[AGREED]} | {by[INCONCLUSIVE]} | {waiting} |")
    worth = [r for r in results if r["outcome"] in (MISMATCH, PARTIAL, MISSED)]
    lines += ["", f"## Where you and the automation differed ({len(worth)})", ""]
    for r in sorted(worth, key=lambda r: r["at"]):
        p = preds.get(r["key"], {})
        pr = r["pr"]
        lines += [f"### {r['outcome'].upper()} · {KIND_WORDS.get(r['kind'], r['kind'])} · "
                  f"{pr.get('repo')}#{pr.get('number')} — {pr.get('title') or ''}",
                  "", f"🔗 {p.get('link') or pr.get('url')}", "",
                  f"- **Would have:** {p.get('would') or ''}",
                  f"- **You:** {r['what_you_did']}",
                  f"- Predicted {status_report.local(r['predicted_at'])}, settled "
                  f"{status_report.local(r['at'])}", ""]
    skips = [e for e in entries if e["event"] == SKIPPED]
    if skips:
        lines += [f"## Never judged: stopped before the assessment ({len(skips)})", ""]
        for e in sorted(skips, key=lambda e: e["at"]):
            pr = e["pr"]
            lines.append(f"- {pr.get('repo')}#{pr.get('number')} · {status_report.local(e['at'])}"
                         f" · {e.get('reason') or ''} · 🔗 {e.get('link') or pr.get('url')}")
        lines.append("")
    lines += [f"## Still waiting ({len(opened)})", ""]
    for p in sorted(opened.values(), key=lambda p: p["at"]):
        pr = p["pr"]
        lines.append(f"- {KIND_WORDS.get(p['kind'], p['kind'])} · {pr.get('repo')}#{pr.get('number')}"
                     f" · since {status_report.local(p['at'])}: {p.get('would') or ''}")
    return "\n".join(lines) + "\n"


def write_report(folder: Path | None = None) -> Path:
    folder = folder or DIR
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / "report.md"
    out.write_text(report(folder))
    return out

"""Story rollups: one page for a Jira story whose PRs you're reviewing, saying whether
the PRs agree with each other where they meet, then each PR's brief.

    .venv/bin/python review/story_rollup.py --open <KEY>    assemble the page and open it
    .venv/bin/python review/story_rollup.py --rerun <KEY>   run the contract check again

A group is what the menu folds under one 📘 row (triage/jira.py): a sub-task's parent
story, or one ticket whose PRs span repos. `schedule` (called by every auto_draft pass)
looks at the PRs you owe a review on, by group. Once a group has two or more PRs whose
drafts cover their current heads, and none of its PRs is still being drafted, one
headless Claude run (`run`, `python -m watcher rollup-run <KEY>`) reads the drafts and
both sides of every boundary between the PRs, and writes a contract verdict: the PRs
agree, disagree, or it can't tell. It doesn't review the PRs again; each PR's own draft
stays the place its review is approved and posted from.

The check is keyed by the members and their heads (`signature`): a new push (a draft
updating), a PR joining or leaving the group, or a PR's draft failing starts a fresh
check once the drafts are current again. A PR whose draft failed is listed on the page
as not covered rather than holding the check back.

State lives in state/rollups/<KEY>.json: the members and their heads, the run
(`status` idle | running | done | failed, `pid`, `error`) and the last result (`verdict`,
`body`, `heads`, `generated_at`, `cost_usd`). The page is
<drafts_dir>/<KEY>-rollup.md, assembled when it's opened (`assemble`): the verdict and
the check's details first, then one section per PR holding that PR's brief
(review/brief.py), built from its draft at that moment, with a link to the PR's own
draft page. A group the check hasn't covered at its current heads says so at the top.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402
from review import record as rec_mod  # noqa: E402
from triage import priority  # noqa: E402

STATE = settings.STATE_DIR / "rollups"
SUFFIX = "-rollup.md"
# A group that has left the reviews you owe for this long loses its state.
PRUNE_AFTER_S = 24 * 3600
TIMEOUT_S = 20 * 60

AGREE, DISAGREE, UNCLEAR = "agree", "disagree", "unclear"
VERDICTS = (AGREE, DISAGREE, UNCLEAR)
HEADLINE = {AGREE: "✅ The PRs agree with each other",
            DISAGREE: "❌ The PRs disagree with each other",
            UNCLEAR: "❔ Can't tell whether the PRs agree"}
BADGE = {AGREE: "contract ✅", DISAGREE: "contract ❌", UNCLEAR: "contract ❔"}

_CONTRACT_LINE = re.compile(r"^\s*CONTRACT:\s*(\w+)\s*$", re.M | re.I)


# --- state ---------------------------------------------------------------------------


def state_path(key: str, state_dir: Path | None = None) -> Path:
    return (state_dir or STATE) / f"{key}.json"


def load(key: str, state_dir: Path | None = None) -> dict | None:
    try:
        return json.loads(state_path(key, state_dir).read_text())
    except (OSError, ValueError):
        return None


def save(st: dict, state_dir: Path | None = None) -> None:
    path = state_path(st["key"], state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2) + "\n")
    os.replace(tmp, path)


def all_states(state_dir: Path | None = None) -> dict[str, dict]:
    folder = state_dir or STATE
    out = {}
    for p in sorted(folder.glob("*.json")) if folder.exists() else []:
        try:
            st = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        out[st.get("key") or p.stem] = st
    return out


def _alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def running(st: dict | None) -> bool:
    return bool(st) and st.get("status") == "running" and _alive(st.get("pid"))


def page_path(key: str, cfg: dict | None = None) -> Path:
    cfg = cfg or settings.load()
    return settings.path_of(cfg["review"]["drafts_dir"]) / f"{key}{SUFFIX}"


def is_rollup(path: Path) -> bool:
    return path.name.endswith(SUFFIX)


def signature(members: list[dict], left_out: list[dict]) -> str:
    """What one check covers: each drafted PR at its head, and the PRs left out."""
    return "|".join(sorted(f"{m['pr']}@{m['head']}" for m in members)
                    + sorted(f"-{m['pr']}" for m in left_out))


# --- which groups get a check ----------------------------------------------------------


def group_key(title: str, url: str, groups: dict[str, dict]) -> str:
    """The menu's group for a PR (swiftbar_plugin._group_key)."""
    t = priority.ticket(title or "", url)
    return (groups.get(t) or {}).get("key") or t


def plan(urls: list[str], sts: dict[str, dict], groups: dict[str, dict],
         jobs: dict[str, dict], recs: dict[str, dict | None], heads: dict[str, str]) -> list[dict]:
    """The groups among `urls` (the PRs you owe a draft on) with two or more PRs, each
    {key, summary, type, members, left_out, drafting, ready, signature}. Pure.

    A PR is a member when its draft covers its head (`heads[url]`), drafting when it
    doesn't and its draft job hasn't failed, and left out when its job failed. A group
    is ready for a check when it has two or more members and nothing drafting."""
    by_group: dict[str, list[str]] = {}
    for url in urls:
        st = sts.get(url) or {}
        by_group.setdefault(group_key(st.get("title") or "", url, groups), []).append(url)
    out = []
    for key, members_urls in by_group.items():
        if len(members_urls) < 2:
            continue
        members, left_out, drafting = [], [], []
        info = {}
        for url in members_urls:
            st = sts.get(url) or {}
            pr = _pr_key(url)
            ticket = priority.ticket(st.get("title") or "", url)
            info = info or (groups.get(ticket) or {})
            rec, job, head = recs.get(pr), jobs.get(pr) or {}, heads.get(url) or ""
            entry = {"pr": pr, "url": url, "head": head, "ticket": ticket,
                     "title": st.get("title") or "", "author": st.get("author") or ""}
            if rec and head and rec.get("head") == head and rec.get("draft"):
                members.append({**entry, "draft": rec["draft"], "notes": rec.get("notes") or "",
                                "severity": rec.get("severity") or "",
                                "counts": rec.get("counts") or {}})
            elif job.get("status") == "failed":
                left_out.append({**entry, "reason": "its draft failed"})
            else:
                drafting.append(entry)
        out.append({"key": key, "summary": info.get("summary") or "",
                    "type": info.get("type") or "", "members": members,
                    "left_out": left_out, "drafting": drafting,
                    "ready": len(members) >= 2 and not drafting,
                    "signature": signature(members, left_out)})
    return out


def _pr_key(url: str) -> str:
    parts = url.rstrip("/").split("/")
    return f"{parts[-3]}#{parts[-1]}"


def schedule(urls: list[str], sts: dict[str, dict], groups: dict[str, dict],
             jobs: dict[str, dict], recs: dict[str, dict | None], heads: dict[str, str],
             cfg: dict, now: float, *, dry_run: bool = False, log=print,
             state_dir: Path | None = None, popen=None) -> list[str]:
    """Start a check for every ready group whose last check covered something else.
    Returns the keys started. Groups that have left the reviews you owe are forgotten
    after PRUNE_AFTER_S."""
    started = []
    planned = plan(urls, sts, groups, jobs, recs, heads)
    states = all_states(state_dir)
    for g in planned:
        st = states.get(g["key"]) or {"key": g["key"], "status": "idle"}
        st.pop("gone_at", None)
        st.update(summary=g["summary"] or st.get("summary") or "", type=g["type"],
                  members=g["members"], left_out=g["left_out"], drafting=g["drafting"])
        if st.get("status") == "running" and not _alive(st.get("pid")):
            st.update(status="failed", error="the check process died", finished_at=int(now))
        due = (g["ready"] and not running(st)
               and st.get("run_signature") != g["signature"])
        if due and dry_run:
            log(f"rollups: would check {g['key']} ({len(g['members'])} PRs)")
        elif due:
            start(st, g["signature"], now, state_dir, popen)
            started.append(g["key"])
            log(f"rollups: started the contract check of {g['key']} ({len(g['members'])} PRs)")
            continue
        if not dry_run:
            save(st, state_dir)
    if not dry_run:
        _prune(states, {g["key"] for g in planned}, now, log, state_dir)
    return started


def _prune(states: dict[str, dict], live: set[str], now: float, log, state_dir: Path | None) -> None:
    for key, st in states.items():
        if key in live or running(st):
            continue
        if not st.get("gone_at"):
            st["gone_at"] = int(now)
            save(st, state_dir)
        elif now - st["gone_at"] >= PRUNE_AFTER_S:
            state_path(key, state_dir).unlink(missing_ok=True)
            log(f"rollups: forgot {key}, no longer a story you're reviewing")


def start(st: dict, sig: str, now: float, state_dir: Path | None = None, popen=None) -> None:
    """Start `python -m watcher rollup-run <KEY>` detached, recorded in the state."""
    popen = popen or subprocess.Popen
    st.update(status="running", run_signature=sig, started_at=int(now), error="",
              finished_at=None)
    save(st, state_dir)
    from review import auto_draft
    proc = popen([sys.executable, "-m", "watcher", "rollup-run", st["key"]],
                 cwd=settings.REPO_DIR, start_new_session=True, env=auto_draft._env(),
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    st["pid"] = proc.pid
    save(st, state_dir)


# --- the check ---------------------------------------------------------------------------


def build_prompt(st: dict, clones: dict[str, Path]) -> str:
    def pr_line(m: dict) -> str:
        repo, num = m["pr"].split("#")
        return (f"- avetta/{repo}#{num}, {m['title']} (https://github.com/avetta/{repo}/pull/{num}), "
                f"at head {m['head']}. Its review draft: {m['draft']}. The reviewer's evidence, "
                f"which lists the related tickets and their PRs: {m.get('notes') or 'none'}. "
                f"Clone: {clones.get(repo, 'none')}.")

    members = "\n".join(pr_line(m) for m in st["members"])
    left = "\n".join(f"- avetta/{m['pr']}, {m['title']}: {m['reason']}." for m in st.get("left_out") or [])
    return f"""You are checking whether the pull requests below, which belong to one Jira {st.get('type') or 'ticket'}, {st['key']} ({st.get('summary') or 'no summary'}), agree with each other where they meet. Each PR already has its own review draft, written by a reviewer that also looked at its sibling PRs. Don't review the PRs again, and don't repeat findings the drafts already make about one PR's own code. Your job is the boundary between the PRs.

The PRs:
{members}
{('PRs under the same ticket left out of this check:' + chr(10) + left) if left else ''}

Steps:
1. Read each draft and its evidence file. Read the ticket: `acli jira workitem view {st['key']} --fields summary,description,subtasks,issuelinks --json`.
2. List every place where these PRs meet: a value one PR produces and another consumes (an endpoint's path and method, query parameters, request and response fields and their types, header names, enum wire values, sort and tie-break order, null or absent fields, paging), something one PR removes that another still uses, and something one PR adds that another must call. Read both sides from the PRs' own diffs (`gh pr diff <n> --repo avetta/<repo>`), and from the clones at the PRs' heads (`git -C <clone> show <head>:<path>`, `git -C <clone> grep <pattern> <head>`) when the diff doesn't show enough. When a head isn't in the clone, work from the diff.
3. Decide each one: they agree, they disagree, or you can't tell. Can't tell is for a side you couldn't read; say which and why. A dependency on code outside these PRs is out of scope: the PR's own draft covers it.
4. Work out the land order the boundaries need (which PR has to deploy first, and what breaks if they go the other way).

Write for an engineer who will read this before approving the PRs. Plain words, short sentences. Name a PR as avetta/<repo>#<n> with its link the first time. Give a ticket key its short title. Cite file:line on both sides of every boundary.

Output exactly this Markdown, nothing before it:

<One or two sentences: do the PRs agree, and the one thing that matters most.>

### Where the PRs meet
- ✅ / ❌ / ❔ <the boundary in plain words>: <producer PR> `path:line` → <consumer PR> `path:line`. <One sentence on what you compared.>
(one bullet per boundary)

### Mismatches
<Only when a boundary disagrees: for each, what breaks and when, on which PR to raise it, and the fix. Leave this section out when there are none.>

### Land order
<One line, or "Any order: nothing here depends on deploy order.">

### Not covered
<PRs left out, sub-tasks of the ticket with no open PR, and any side you couldn't read. "Nothing." when there's nothing.>

CONTRACT: agree | disagree | unclear   (the last line, exactly one of the three: disagree when any boundary disagrees, unclear when none does but one can't be told)
"""


def parse_result(text: str) -> tuple[str, str]:
    """(verdict, body) from the check's output: the body with its CONTRACT line taken
    off. A missing or unknown verdict reads as unclear."""
    found = _CONTRACT_LINE.findall(text or "")
    verdict = found[-1].lower() if found else UNCLEAR
    if verdict not in VERDICTS:
        verdict = UNCLEAR
    body = _CONTRACT_LINE.sub("", text or "").strip()
    return verdict, body


def _claude(prompt: str, cfg: dict, clones: dict[str, Path], timeout: int) -> dict:
    from review import review_pr
    model = (cfg.get("models") or {}).get("rollup") or "sonnet"
    git = [f"Bash(git -C {c} {verb}:*)" for c in clones.values()
           for verb in ("show", "grep", "log", "diff", "cat-file")]
    argv = ["claude", "-p", "--model", model, "--output-format", "json",
            "--permission-mode", "dontAsk",
            "--allowedTools", "Read", "Grep", "Glob", *git,
            "Bash(gh pr view:*)", "Bash(gh pr diff:*)", "Bash(acli jira workitem view:*)",
            "--disallowedTools", "Write", "Edit", "NotebookEdit", "Bash(gh api:*)",
            "Bash(gh pr comment:*)", "Bash(gh pr review:*)", "Bash(gh pr merge:*)",
            "Bash(gh pr edit:*)", "Bash(curl:*)", "Bash(git push:*)", "WebFetch", "WebSearch",
            "Agent"]
    try:
        proc = subprocess.run(argv, input=prompt, capture_output=True, text=True,
                              cwd=settings.workspace(cfg), env=review_pr._env(), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"the contract check timed out after {timeout // 60} min")
    try:
        envelope = json.loads(proc.stdout or "{}")
    except ValueError:
        raise RuntimeError(f"the contract check returned no JSON (exit {proc.returncode})")
    envelope = review_pr.final_answer(envelope, lambda text: bool(_CONTRACT_LINE.search(text)))
    if envelope.get("is_error") or not envelope.get("result"):
        raise RuntimeError(f"the contract check failed: {str(envelope.get('result') or proc.stderr)[:200]}")
    return envelope


def run(key: str, cfg: dict, *, claude=None, state_dir: Path | None = None) -> int:
    """The detached run behind `python -m watcher rollup-run <KEY>`."""
    st = load(key, state_dir)
    if not st:
        print(f"no rollup {key}", file=sys.stderr)
        return 2
    started = time.time()
    clones = {}
    for m in st.get("members") or []:
        repo = m["pr"].split("#")[0]
        clone = settings.path_of(cfg["repos_root"]) / repo if cfg.get("repos_root") else None
        if clone and clone.exists():
            clones[repo] = clone
    try:
        prompt = build_prompt(st, clones)
        env = (claude or (lambda p: _claude(p, cfg, clones, TIMEOUT_S)))(prompt)
        verdict, body = parse_result(env.get("result") or "")
    except Exception as exc:  # noqa: BLE001 — every failure is recorded on the state
        st = load(key, state_dir) or st
        st.update(status="failed", error=str(exc)[:300], finished_at=int(time.time()))
        save(st, state_dir)
        print(f"rollup {key} failed: {exc}", file=sys.stderr)
        return 1
    st = load(key, state_dir) or st
    st.update(status="done", error="", finished_at=int(time.time()), result={
        "verdict": verdict, "body": body,
        "heads": {m["pr"]: m["head"] for m in st.get("members") or []},
        "left_out": [m["pr"] for m in st.get("left_out") or []],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cost_usd": env.get("total_cost_usd"), "duration_s": int(time.time() - started)})
    save(st, state_dir)
    try:
        assemble(key, cfg, state_dir=state_dir)
    except OSError:
        pass
    return 0


# --- the page ------------------------------------------------------------------------------


def _local(stamp: str | float | None) -> str:
    if not stamp:
        return ""
    try:
        dt = (datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, (int, float))
              else datetime.fromisoformat(str(stamp).replace("Z", "+00:00")))
    except (ValueError, OSError):
        return ""
    dt = dt.astimezone()
    return f"{dt:%b} {dt.day}, {dt:%H:%M %Z}"


def status_line(st: dict | None) -> str:
    """What the 📘 row adds after its label: the verdict, or where the check stands.
    "" when there's no check to speak of."""
    if not st:
        return ""
    res = st.get("result") or {}
    current = res and _covers(st)
    if running(st):
        return "contract check running"
    if current:
        return BADGE.get(res.get("verdict"), "")
    if st.get("status") == "failed" and st.get("run_signature") == _sig(st):
        return "contract check failed"
    if st.get("drafting") and len(st.get("members") or []) + len(st["drafting"]) >= 2:
        return "contract check waits for drafts"
    if res:
        return BADGE.get(res.get("verdict"), "") + " (older commits)"
    return ""


def _sig(st: dict) -> str:
    return signature(st.get("members") or [], st.get("left_out") or [])


def _covers(st: dict) -> bool:
    """The last result covers the group's current members at their current heads."""
    res = st.get("result") or {}
    heads = {m["pr"]: m["head"] for m in st.get("members") or []}
    return bool(res) and res.get("heads") == heads and not st.get("drafting")


def _demote(brief_md: str) -> tuple[str, str]:
    """(heading, body) of a brief: its `# ` title, and the rest one heading level down."""
    lines = brief_md.splitlines()
    heading = ""
    if lines and lines[0].startswith("# "):
        heading, lines = lines[0][2:].strip(), lines[1:]
    body = "\n".join(("#" + ln) if re.match(r"^#{1,5} ", ln) else ln for ln in lines)
    return heading, body.strip()


def pr_section(m: dict) -> str:
    from review import brief
    draft = Path(m.get("draft") or "")
    try:
        text = draft.read_text(errors="replace")
    except OSError:
        return f"## avetta/{m['pr']}, {m['title']}\n\nIts draft ({draft}) can't be read.\n"
    heading, body = _demote(brief.build(text, brief.record_for(draft)))
    try:
        from review import view_draft
        page = view_draft.render(draft).as_uri()
    except Exception:  # noqa: BLE001 — the rollup still shows the brief
        page = draft.as_uri()
    return (f"## {heading or 'avetta/' + m['pr']}\n\n"
            f"[Open this PR's own draft page]({page}) to approve it or post its review.\n\n"
            f"{body}\n")


def assemble(key: str, cfg: dict | None = None, *, state_dir: Path | None = None) -> Path:
    """Write <drafts_dir>/<KEY>-rollup.md from the state and each PR's current draft."""
    cfg = cfg or settings.load()
    st = load(key, state_dir) or {"key": key}
    res = st.get("result") or {}
    out = [f"# {key} ({st.get('summary') or 'no summary'}): the story's PRs together", ""]
    members = st.get("members") or []
    if res:
        out.append(f"**{HEADLINE.get(res.get('verdict'), HEADLINE[UNCLEAR])}**")
        out.append("")
        checked = ", ".join(f"avetta/{pr} at `{h[:7]}`" for pr, h in (res.get("heads") or {}).items())
        out.append(f"_Contract checked {_local(res.get('generated_at'))}: {checked}._")
        if not _covers(st):
            now_ = ", ".join(f"avetta/{m['pr']} at `{m['head'][:7]}`" for m in members)
            out.append("")
            out.append(f"⚠️ **The check is for older commits.** The PRs are now: {now_ or 'not drafted'}."
                       + (" A new check runs once their drafts are current." if not running(st) else
                          " A new check is running."))
        out += ["", "## Contract", "", res.get("body") or "", ""]
    elif running(st):
        out += ["⏳ **The contract check is running.** Reopen this page in a few minutes.", ""]
    elif st.get("status") == "failed":
        out += [f"⚠️ **The contract check failed:** {st.get('error') or 'no detail'}. "
                f"Re-run it from the story's row in the menu.", ""]
    else:
        out += ["⏳ **No contract check yet.** It runs once every PR here has a current draft.", ""]
    for m in st.get("drafting") or []:
        out.append(f"- avetta/{m['pr']}, {m['title']}: its draft is still being written.")
    for m in st.get("left_out") or []:
        out.append(f"- avetta/{m['pr']}, {m['title']}: left out, {m['reason']}.")
    if st.get("drafting") or st.get("left_out"):
        out.append("")
    for m in members:
        out.append(pr_section(m))
    path = page_path(key, cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    return path


def rerun(key: str, cfg: dict, *, state_dir: Path | None = None, popen=None) -> int:
    """Run the check again on the members as they stand (the menu's "Re-run")."""
    st = load(key, state_dir)
    if not st or len(st.get("members") or []) < 2:
        print(f"{key}: fewer than two drafted PRs, nothing to check", file=sys.stderr)
        return 2
    if running(st):
        return 0
    start(st, _sig(st), time.time(), state_dir, popen)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("--open", "--rerun"):
        print(__doc__, file=sys.stderr)
        return 2
    key = argv[1]
    if not re.fullmatch(r"[A-Za-z0-9._#-]+", key):
        print("refused: not a ticket key", file=sys.stderr)
        return 2
    cfg = settings.load()
    if argv[0] == "--rerun":
        return rerun(key, cfg)
    from review import view_draft
    page = view_draft.render(assemble(key, cfg))
    return subprocess.run(["/usr/bin/open", str(page)]).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

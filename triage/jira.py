"""Which Jira ticket each PR's ticket groups under, so the menu can show a ticket's PRs
together.

A sub-task groups under its parent; any other ticket (a story, a bug, an epic's child)
groups under itself, so an epic never collects its children. `groups(keys, cfg)`
returns {ticket key: {"key": group key, "summary": that ticket's summary, "type": its
issue type}}. It looks
each key up with the configured Jira CLI (`[jira] cli`, Atlassian's acli:
`acli jira workitem view <key> --fields issuetype,parent,summary --json`) and caches
the answer in state/jira.json for `[jira] cache_days`. A key the CLI can't read is
left out and isn't cached, so the next fetch asks again; callers group a key that's
missing under itself.

`statuses(keys, cfg)` reads each ticket's live status and issue type every time, and says
since when it has had that status: the first read that found it there, kept in
state/jira_status.json, so a status set before pr-digest first saw the ticket counts from
that first read.
"""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from triage import qa

CACHE = Path(__file__).resolve().parent.parent / "state" / "jira.json"
STATUS_CACHE = CACHE.with_name("jira_status.json")
WORKERS = 6
TIMEOUT = 20


def group_of(view: dict) -> dict:
    """{key, summary, type} of the ticket a `workitem view` result groups under, `type`
    being its issue type in lower case ("story", "bug"). Pure."""
    fields = view.get("fields") or {}
    parent = fields.get("parent") or {}
    if (fields.get("issuetype") or {}).get("subtask") and parent.get("key"):
        pf = parent.get("fields") or {}
        return {"key": parent["key"], "summary": pf.get("summary") or "",
                "type": ((pf.get("issuetype") or {}).get("name") or "").lower()}
    return {"key": view.get("key") or "", "summary": fields.get("summary") or "",
            "type": ((fields.get("issuetype") or {}).get("name") or "").lower()}


def _view(cli: str, key: str) -> dict | None:
    try:
        r = subprocess.run([cli, "jira", "workitem", "view", key, "--fields",
                            "issuetype,parent,summary", "--json"],
                           capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def groups(keys, cfg: dict, *, path: Path = CACHE, now: float | None = None,
           view=_view) -> dict[str, dict]:
    """The group of every key the CLI could read (see the module docstring); {} when
    `[jira] cli` is empty."""
    jira = cfg.get("jira") or {}
    cli = jira.get("cli") or ""
    if not cli:
        return {}
    now = time.time() if now is None else now
    max_age = float(jira.get("cache_days", 7)) * 86400
    cache = _load(path)
    # An entry without `type` predates it being recorded, so it's looked up again.
    fresh = {k: v for k, v in cache.items()
             if isinstance(v, dict) and "type" in v
             and now - float(v.get("at") or 0) < max_age}
    todo = sorted({k for k in keys if k} - set(fresh))
    if todo:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            views = list(pool.map(lambda k: view(cli, k), todo))
        for key, v in zip(todo, views):
            if v:
                fresh[key] = {**group_of(v), "at": now}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(fresh, indent=2, sort_keys=True) + "\n")
        except OSError:
            pass
    return {k: {"key": v["key"], "summary": v.get("summary") or "", "type": v.get("type") or ""}
            for k, v in fresh.items() if k in set(keys) and v.get("key")}


def statuses(keys, cfg: dict, *, path: Path | None = None, now: datetime | None = None,
             view=qa.read_status) -> dict[str, dict]:
    """{key: {"key", "status", "type", "test_steps", "since"}} for every key the CLI could read; {} when
    `[jira] cli` is empty."""
    cli = (cfg.get("jira") or {}).get("cli") or ""
    keys = sorted({k for k in keys if k})
    if not cli or not keys:
        return {}
    path = path or STATUS_CACHE
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    seen = _load(path)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        views = list(pool.map(lambda k: view(cli, k), keys))
    out = {}
    for key, v in zip(keys, views):
        if v:
            old = seen.get(key) or {}
            since = old.get("since") if old.get("status") == v["status"] else None
            out[key] = {"key": key, **v, "since": since or stamp}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**seen, **out}, indent=2, sort_keys=True) + "\n")
    except OSError:
        pass
    return out

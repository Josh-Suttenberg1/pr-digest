"""Check every `file:line` a review draft cites against the PR's head, before you read it.

A reviewer that misremembers a path or a line number puts a wrong anchor in front of a
coworker. `problems` reads each backticked `path:line` or `path:a-b` in one PR's part of
the draft and flags only what is certainly wrong at the PR's head commit:

  - a path with a folder in it that isn't a file at the head, when its first folder is
    one of the repo's own top-level folders (so it can't be another repo's path)
  - a line past the end of the file it names. A bare file name counts only when it
    matches exactly one file the PR changes.

Everything else is left alone: drafts cite other repos' files too
(`adminservice AccountService.scala:298`, `macrocodecs/CaseClassCodec.scala:562`), and a
bare name that happens to match a same-named file here mustn't be judged against it. `annotate` adds a "Reference check" section
to the draft for every PR with a problem, just above the verifier's details. GitHub reads
go through `gh api` (the tree once, then each cited file once); any failure skips the
check rather than holding the draft.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess

REF_RE = re.compile(r"`(?P<path>[\w./@+-]+\.[\w]+):(?P<a>\d+)(?:[-–](?P<b>\d+))?`")


def _gh(args: list[str]) -> str:
    from review import review_pr
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, env=review_pr._env(),
                          timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:200])
    return proc.stdout


def tree(owner: str, repo: str, head: str, gh=_gh) -> list[str]:
    """Every file path at `head`. A tree GitHub truncated (a huge repo) can't prove a
    path missing, so it raises and the check is skipped."""
    out = json.loads(gh(["api", f"repos/{owner}/{repo}/git/trees/{head}?recursive=1",
                         "--jq", '{truncated, paths: [.tree[] | select(.type == "blob") | .path]}'])
                     or "{}")
    if out.get("truncated"):
        raise RuntimeError("the repo's file tree is truncated")
    return out.get("paths") or []


def line_count(owner: str, repo: str, head: str, path: str, gh=_gh) -> int | None:
    """The file's line count, or None when GitHub doesn't send its content (files over
    1 MB come back empty), so nothing is judged against it."""
    content = gh(["api", f"repos/{owner}/{repo}/contents/{path}?ref={head}", "--jq", ".content"])
    if not content.strip():
        return None
    text = base64.b64decode(content.strip()).decode("utf-8", "replace")
    return len(text.splitlines())


_OTHER = re.compile(r"(?:\b(?P<repo>[a-z][a-z0-9]*(?:-[a-z0-9]+)*)|#\d+(?:'s)?)\s*$")


def elsewhere(before: str, repo: str) -> bool:
    """The reference is introduced as another repo's or another PR's file: the words
    just before it end in a repo name other than `repo` (a folder in the workspace) or
    in a PR number ("adminservice `X.scala:3`", "#882's `Y.scala:9`")."""
    m = _OTHER.search(before)
    if not m:
        return False
    if not m["repo"]:
        return True
    return m["repo"] != repo and m["repo"] in _workspace_repos()


def _workspace_repos() -> set[str]:
    try:
        import settings
        root = settings.workspace(settings.load())
        return {d.name for d in root.iterdir() if (d / ".git").exists()}
    except Exception:  # noqa: BLE001
        return set()


def changed(owner: str, repo: str, number: int, gh=_gh) -> list[str]:
    out = gh(["api", "--paginate", f"repos/{owner}/{repo}/pulls/{number}/files",
              "--jq", ".[].filename | @json"])
    return [json.loads(ln) for ln in (out or "").splitlines() if ln.strip()]


def resolve(path: str, files: list[str], pr_files: list[str]) -> str | None:
    """The file at the head `path` names: itself when it has a folder, else the one
    changed file it's the name of."""
    if "/" in path:
        return path if path in files else None
    tails = [f for f in pr_files if f.endswith("/" + path) or f == path]
    return tails[0] if len(tails) == 1 else None


def problems(body: str, owner: str, repo: str, head: str, gh=_gh,
             number: int | None = None) -> list[str]:
    """The certainly-wrong references in one PR's part of a draft, as sentences."""
    refs = []
    for m in REF_RE.finditer(body):
        ref = (m["path"], int(m["a"]), int(m["b"] or m["a"]))
        if ref not in refs and not elsewhere(body[max(0, m.start() - 40):m.start()], repo):
            refs.append(ref)
    if not refs:
        return []
    files = tree(owner, repo, head, gh)
    tops = {f.split("/", 1)[0] for f in files if "/" in f}
    pr_files = changed(owner, repo, number, gh) if number else []
    base = (gh(["api", f"repos/{owner}/{repo}/pulls/{number}", "--jq", ".base.ref"]).strip()
            if number else "")
    counts: dict[str, int] = {}
    out = []
    for path, a, b in refs:
        real = resolve(path, files, pr_files)
        if real is None:
            if "/" in path and path.split("/", 1)[0] in tops:
                out.append(f"`{path}:{a}` names no file at {head[:7]}.")
            continue
        if real not in counts:
            counts[real] = line_count(owner, repo, head, real, gh)
        if counts[real] is None:
            continue
        if max(a, b) > counts[real] and base:
            try:   # a draft may cite the base branch's version ("now on main")
                if max(a, b) <= (line_count(owner, repo, base, real, gh) or 0):
                    continue
            except Exception:  # noqa: BLE001 — not on the base either
                pass
        if max(a, b) > counts[real]:
            out.append(f"`{path}:{a}{f'-{b}' if b != a else ''}` is past the end of `{real}`, "
                       f"which has {counts[real]} lines at {head[:7]}.")
    return out


def annotate(text: str, owner: str, gh=_gh) -> str:
    """`text` (a whole review report) with a Reference check section when any PR's part
    cites a reference that's certainly wrong; unchanged otherwise or on any failure."""
    from review import review_pr
    try:
        found = []
        blocks = review_pr.split_pr_blocks(text)
        for block in blocks:
            for p in problems(block["body"], owner, block["repo"], block["head"], gh,
                              block["number"]):
                where = f"{block['repo']}#{block['number']}: " if len(blocks) > 1 else ""
                found.append(f"- {where}{p}")
    except Exception:  # noqa: BLE001 — the check must never hold a draft back
        return text
    if not found:
        return text
    section = ("### Reference check\n\nThese references don't match the PR at its head. "
               "Fix them before posting.\n\n" + "\n".join(found) + "\n\n")
    m = re.search(r"^<details><summary>Verification", text, flags=re.M)
    if m:
        return text[:m.start()] + section + text[m.start():]
    return text.rstrip() + "\n\n" + section

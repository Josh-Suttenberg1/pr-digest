# review-drafter

The review actions behind the digest menu's review rows. The menu
([swiftbar_plugin.py](../swiftbar_plugin.py)) and `/review-batch` run
[menubar.sh](menubar.sh); nothing here posts to GitHub.

| Command | What it does |
|---|---|
| `menubar.sh --review <repo>#<n>` | Starts `bin/review-pr` on that PR in the background. It writes the draft and its `state/reviews/` record, and notifies you. |
| `menubar.sh --cancel <repo>#<n>` | Kills that run. |
| `menubar.sh --open-claude <repo>#<n> [head]` | Opens a Claude session on the draft, saying so first when the draft is for an older commit than `head`. |

It needs `PR_REVIEW_ORG` set in `~/.config/pr-review-drafter/env` (override the folder
with `PR_REVIEW_HOME`), and a logged-in `claude` CLI (`claude auth status`; log in with
`claude auth login`).

Run with no arguments, menubar.sh prints the standalone review list it was built as.
Nothing loads that list.

## State files

| File | Purpose |
|---|---|
| `state/inflight-<key>` | PID of a running review. |
| `state/phase-<key>` | The step a running review is on, written by `bin/review-pr`. |
| `state/fail-<key>` | Why the last attempt on a PR failed; cleared by the next one that works. |
| `state/engine.log` | Output of the runs. |

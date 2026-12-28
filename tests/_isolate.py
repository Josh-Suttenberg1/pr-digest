"""Keep every test away from the live machine's notification state: popups, FYIs, the
shadow ledger and story rollups record to a temporary folder, and the alert app counts as not installed whatever is in
~/Applications. Idempotent; imported by tests/__init__.py (package runs) and by
tests/test__isolation.py, which `discover -s tests` imports before every other test
module because the loader imports modules in sorted order before running any test."""

import tempfile
from pathlib import Path

import notify
from review import story_rollup
from watcher import fyi, history, popups, shadow

if not getattr(notify, "_TEST_ISOLATED", False):
    _TMP = Path(tempfile.mkdtemp(prefix="pr-digest-tests-"))
    popups.PATH = _TMP / "popups.json"
    fyi.PATH = _TMP / "fyi.json"
    notify.ALERT_APP = _TMP / "no-alert-app.app"
    shadow.DIR = _TMP / "shadow"
    history.DIR = _TMP / "history"
    story_rollup.STATE = _TMP / "rollups"
    notify._TEST_ISOLATED = True

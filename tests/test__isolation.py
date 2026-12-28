"""Imported first by `discover -s tests` (sorted module order), so the isolation in
tests/_isolate.py is in place before any other test module loads; its test checks it."""

import unittest

try:
    import _isolate  # noqa: F401  (discover -s tests puts tests/ on sys.path)
except ImportError:
    from tests import _isolate  # noqa: F401

import notify
from review import story_rollup
from watcher import fyi, popups, shadow
import settings


class IsolationTest(unittest.TestCase):
    def test_no_test_touches_the_live_state(self):
        live = settings.STATE_DIR.resolve()
        out = (settings.REPO_DIR / "output").resolve()
        for path in (popups.PATH, fyi.PATH, shadow.DIR, story_rollup.STATE):
            self.assertNotIn(live, path.resolve().parents, path)
            self.assertNotIn(out, path.resolve().parents, path)
        self.assertFalse(notify.ALERT_APP.exists())


if __name__ == "__main__":
    unittest.main()

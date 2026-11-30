from __future__ import annotations

import unittest
from unittest import mock

from review import review_pr


class FailedBannerTest(unittest.TestCase):
    def run_main(self, review):
        sent, withdrawn = [], []
        with mock.patch.object(review_pr, "review", review), \
                mock.patch.object(review_pr.settings, "load", return_value={}), \
                mock.patch.object(review_pr, "announce"), \
                mock.patch.object(review_pr.notify, "banner",
                                  lambda *a, **k: sent.append((a, k))), \
                mock.patch.object(review_pr.notify, "withdraw", withdrawn.append):
            rc = review_pr.main(["processservice#892", "--notify"])
        return rc, sent, withdrawn

    def test_a_failure_banner_is_grouped_and_a_later_success_withdraws_it(self):
        def boom(*a, **k):
            raise review_pr.ReviewError("API down", 3)
        rc, sent, _ = self.run_main(boom)
        self.assertEqual(rc, 3)
        [(args, kw)] = sent
        self.assertEqual(args[0], "⚠️ Review failed")
        self.assertEqual(kw["group"], "review-failed-processservice#892")
        rc, sent, withdrawn = self.run_main(lambda *a, **k: [])
        self.assertEqual((rc, sent), (0, []))
        self.assertEqual(withdrawn, ["review-failed-processservice#892"])


if __name__ == "__main__":
    unittest.main()

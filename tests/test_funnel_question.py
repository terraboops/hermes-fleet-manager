"""A page for a session's question shows the question, not the head of its report."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import funnel  # noqa: E402

REPORT = """Three milestones are live and observed on production.

**The #1 bug is fixed and live.**
- **The bug:** an untracked merge was reported as shipped.
""" + ("- detail line that pads the report well past five hundred characters.\n" * 12) + """
**Question for the operator:** when a change is merged but production cannot be observed, should the client's Slack message still get the done reaction, or no reaction and only the worded status?

NEEDS-INPUT-sess-1700000000-1"""


class TheQuestion(unittest.TestCase):
    def test_a_long_report_shows_its_last_question(self):
        q = funnel.the_question(REPORT)
        self.assertTrue(q.startswith("**Question for the operator:**"), q)
        self.assertIn("done reaction", q)

    def test_the_marker_is_never_the_question(self):
        self.assertNotIn("NEEDS-INPUT", funnel.the_question(REPORT))

    def test_no_question_falls_back_to_the_head(self):
        self.assertEqual(funnel.the_question("Blocked on the deploy.\n\nMore detail."), "Blocked on the deploy.")

    def test_a_long_question_is_cut_with_an_ellipsis(self):
        q = funnel.the_question("Should we " + "really " * 200 + "do it?", limit=100)
        self.assertEqual(len(q), 100)
        self.assertTrue(q.endswith("…"))

    def test_empty_ask_is_empty(self):
        self.assertEqual(funnel.the_question(""), "")


if __name__ == "__main__":
    unittest.main()

"""fleet_model: idle detection and the switch guards, without a live session."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fleet_model as fm  # noqa: E402

IDLE = """⏺ Done.
────────────────
❯ 
────────────────
  ⏵⏵ auto mode on (shift+tab to cycle)"""

DRAFT = IDLE.replace("❯ ", "❯ half typed thing")
BUSY = """✻ Pondering… (12s · esc to interrupt)
────────────────
❯ 
────────────────"""


SPIN = """✢ Embellishing… (2m 9s · ↓ 3.9k tokens)
────────────────
❯ 
────────────────"""


class Idle(unittest.TestCase):
    def test_a_spinner_without_esc_hint_is_busy(self):
        self.assertFalse(fm.idle(SPIN))

    def test_empty_prompt_is_idle(self):
        self.assertTrue(fm.idle(IDLE))

    def test_a_draft_in_the_composer_is_not_idle(self):
        self.assertFalse(fm.idle(DRAFT))

    def test_a_running_turn_is_not_idle(self):
        self.assertFalse(fm.idle(BUSY))

    def test_no_prompt_marker_is_not_idle(self):
        self.assertFalse(fm.idle("just some output"))

    def test_busy_detection_is_the_one_shared_pane_helper(self):
        # The state monitor and the model switcher must read a spinner the same way.
        import fleet_input
        self.assertIs(fm.pane_busy, fleet_input.pane_busy)


class RestoreDefault(unittest.TestCase):
    def test_restores_absent_and_present(self):
        import json, tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "settings.json")
        json.dump({"a": 1, "model": "opus"}, open(p, "w"))
        fm._restore_default(p, None)
        self.assertNotIn("model", json.load(open(p)))
        fm._restore_default(p, "sonnet")
        self.assertEqual(json.load(open(p)), {"a": 1, "model": "sonnet"})


if __name__ == "__main__":
    unittest.main()

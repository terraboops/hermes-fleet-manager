import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[1] / 'scripts/fleet_activity.py'


def event(kind, content=None, timestamp=100, **extra):
    return {'type': kind, 'timestamp': timestamp, 'message': {'content': content or []}, **extra}


def tool(uid):
    return {'type': 'tool_use', 'id': uid, 'name': 'Bash', 'input': {}}


def result(uid):
    return {'type': 'tool_result', 'tool_use_id': uid, 'content': 'ok'}


class ActivityTests(unittest.TestCase):
    def load(self):
        self.assertTrue(PATH.exists(), 'native activity reducer missing')
        spec = importlib.util.spec_from_file_location('fleet_activity', PATH)
        assert spec and spec.loader
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_long_tool_and_parallel_unmatched_are_never_idle(self):
        m = self.load()
        records = [event('assistant', [tool('a'), tool('b')]), event('user', [result('a')], 101)]
        r = m.classify(records, now=2000, alive=True, supervised=True)
        self.assertEqual(r['state'], 'WAITING_TOOL')
        self.assertEqual(r['pending_tools'], ['b'])
        self.assertFalse(r['idle_eligible'])
        self.assertTrue(r['stale_observation'])

    def test_completed_turn_clock_ignores_housekeeping_and_scope(self):
        m = self.load()
        records = [event('assistant', [{'type': 'text', 'text': 'done'}])]
        records[0]['message']['stop_reason'] = 'end_turn'
        records.append(event('system', timestamp=399, subtype='progress'))
        self.assertFalse(m.classify(records, now=399, alive=True, supervised=True)['idle_eligible'])
        r = m.classify(records, now=400, alive=True, supervised=True)
        self.assertTrue(r['idle_eligible'])
        self.assertEqual(r['last_meaningful_at'], 100)
        self.assertFalse(m.classify(records, now=400, alive=True, supervised=False)['idle_eligible'])

    def test_background_completion_and_owner_hold(self):
        m = self.load()
        records = [event('assistant', [tool('a')]), event('user', [result('a')], toolUseResult={'backgroundTaskId': 'bg'})]
        r = m.classify(records, now=500, alive=True, supervised=True)
        self.assertEqual(r['state'], 'WAITING_TOOL')
        records += [event('user', '<task-notification><task-id>bg</task-id><status>completed</status></task-notification>', 200), event('assistant', timestamp=201)]
        records[-1]['message']['stop_reason'] = 'end_turn'
        self.assertTrue(m.classify(records, now=501, alive=True, supervised=True)['idle_eligible'])
        self.assertEqual(m.classify(records, now=501, alive=True, approval=True)['state'], 'NEEDS_INPUT')
        records[2] = {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': 200, 'content': '<task-notification><task-id>bg</task-id><status>completed</status></task-notification>'}
        self.assertTrue(m.classify(records, now=501, alive=True, supervised=True)['idle_eligible'])
        records.append({'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': 500, 'content': 'new real instruction'})
        self.assertFalse(m.classify(records, now=501, alive=True, supervised=True)['idle_eligible'])

    def test_dead_truncated_and_live_child_fail_closed(self):
        m = self.load()
        records = [event('assistant')]
        records[0]['message']['stop_reason'] = 'end_turn'
        self.assertEqual(m.classify(records, now=500, alive=False)['state'], 'DEAD')
        self.assertEqual(m.classify(records, now=500, alive=True, truncated=True)['state'], 'UNKNOWN')
        self.assertEqual(m.classify(records, now=500, alive=True, child_pids=[42])['state'], 'WAITING_TOOL')
        old = [event('assistant', [tool('a')]), event('user', [result('a')], toolUseResult={'backgroundTaskId': 'old'})]
        self.assertEqual(m.classify(old, now=500, alive=True, process_started_at=200)['state'], 'UNKNOWN')


    # --- a turn that ended without a completion token ---------------------
    # Claude Code can end a turn with no end_turn stop_reason (an interrupted turn, a
    # compaction after a question). Read from the transcript alone, that turn never
    # completes, so the session read WORKING forever and the change-gated overwatch
    # never woke. The pane settles it: no spinner plus a quiet transcript is idle.
    BARE_PANE = '\n'.join([
        '⏺ Opened the pull request and armed a watch on its checks.',
        '',
        '─' * 60,
        '❯ ',
        '─' * 60,
        '   [━─────────] 19%         ▲ 194.1k ▼ 579',
        '  ⏵⏵ auto mode on · 1 shell',
        '', '',
    ])
    # Newer builds render the spinner with no "esc to interrupt" hint.
    SPINNER_PANE = '\n'.join([
        '⏺ Running the suite.',
        '',
        '✢ Embellishing… (2m 9s · ↓ 3.9k tokens)',
        '                                        ✔ Update installed · Restart to update',
        '─' * 60,
        '❯ ',
        '─' * 60,
        '  ⏵⏵ auto mode on · 1 shell',
    ])

    def unfinished_turn(self, at=100):
        # An assistant text turn with no end_turn stop_reason and no open tools.
        return [event('user', 'do the thing', at - 10),
                event('assistant', [{'type': 'text', 'text': 'working on it'}], at)]

    def pane_busy(self, text):
        import sys
        sys.path.insert(0, str(PATH.parent))
        import fleet_input
        return fleet_input.pane_busy(text)

    def test_pane_busy_reads_the_spinner_shape_without_the_interrupt_hint(self):
        self.assertTrue(self.pane_busy(self.SPINNER_PANE))
        self.assertTrue(self.pane_busy('✻ Pondering… (12s · esc to interrupt)\n❯ '))
        self.assertFalse(self.pane_busy(self.BARE_PANE))
        self.assertFalse(self.pane_busy('✻ Worked for 2m 9s\n─────\n❯ \n─────'))

    def test_bare_prompt_and_quiet_transcript_is_not_working(self):
        m = self.load()
        r = m.classify(self.unfinished_turn(at=100), now=100 + 18 * 86400, alive=True,
                       supervised=True, pane_busy=self.pane_busy(self.BARE_PANE), quiet_after=180)
        self.assertEqual(r['state'], 'IDLE')
        self.assertIn('no completion', r['reason'])
        self.assertEqual(r['idle_since'], 100)
        self.assertTrue(r['idle_eligible'])

    def test_spinner_and_quiet_transcript_stays_working(self):
        m = self.load()
        r = m.classify(self.unfinished_turn(at=100), now=100 + 3600, alive=True,
                       pane_busy=self.pane_busy(self.SPINNER_PANE), quiet_after=180)
        self.assertEqual(r['state'], 'BUSY')

    def test_bare_prompt_and_fresh_transcript_is_working_until_the_window_passes(self):
        m = self.load()
        busy = self.pane_busy(self.BARE_PANE)
        records = self.unfinished_turn(at=100)
        self.assertEqual(m.classify(records, now=279, alive=True, pane_busy=busy, quiet_after=180)['state'], 'BUSY')
        self.assertEqual(m.classify(records, now=280, alive=True, pane_busy=busy, quiet_after=180)['state'], 'IDLE')

    def test_unreadable_pane_keeps_an_unfinished_turn_working(self):
        # No pane evidence must never invent idleness.
        m = self.load()
        r = m.classify(self.unfinished_turn(at=100), now=100 + 86400, alive=True, quiet_after=180)
        self.assertEqual(r['state'], 'BUSY')

    def test_inspect_entry_feeds_the_pane_spinner_to_the_classifier(self):
        import json, sys, tempfile
        from pathlib import Path as P
        from unittest.mock import patch
        from types import SimpleNamespace
        sys.path.insert(0, str(PATH.parent))
        import fleet_activity, fleet_input, fleet_reset
        with tempfile.TemporaryDirectory() as tmp:
            path = P(tmp) / 't.jsonl'
            path.write_text(''.join(json.dumps(dict(r, timestamp=1000.0)) + '\n' for r in self.unfinished_turn()))
            entry = {'name': 'sess-a', 'uuid': 'u-1', 'profile': 'work', 'config_dir': '~/.claude-work'}
            for pane, want in ((self.BARE_PANE, 'IDLE'), (self.SPINNER_PANE, 'BUSY')):
                rows = pane.rstrip('\n').split('\n')
                cursor = str(rows.index('❯ '))
                with patch.object(fleet_reset, 'native_sessions', return_value=[{'sessionId': 'u-1', 'pid': 1, 'startedAt': 0}]), \
                     patch.object(fleet_reset, 'run', return_value=SimpleNamespace(stdout='')), \
                     patch.object(fleet_input, 'run', side_effect=lambda *a: SimpleNamespace(stdout=cursor if a[0] == 'display-message' else '\n'.join(rows))), \
                     patch.object(fleet_activity.time, 'time', return_value=1000.0 + 86400):
                    self.assertEqual(fleet_activity.inspect_entry(entry, path, P(tmp))['state'], want)

    def test_native_status_is_used_by_monitor_and_has_no_heartbeat(self):
        import sys
        sys.path.insert(0, str(PATH.parent))
        import fleet_state
        from unittest.mock import patch
        from types import SimpleNamespace
        m = self.load()
        observed = {'state': 'WAITING_TOOL', 'reason': 'unmatched tool', 'last_meaningful_at': 100, 'idle_eligible': False}
        with patch.object(fleet_state, 'transcript_entry', return_value={'profile': 'work', 'provider': 'claude', 'uuid': 'u'}), patch.object(fleet_state, 'transcript_of', return_value='/fixture'), patch.object(fleet_state, 'sh', return_value=''), patch.object(fleet_state.subprocess, 'run', return_value=SimpleNamespace(returncode=0)), patch('fleet_activity.inspect_entry', return_value=observed):
            value = fleet_state.fingerprint('test')
            self.assertTrue(value.startswith('WORKING|native|'), value)
            self.assertIn('unmatched tool', value)
            self.assertNotIn('hb=', value)


if __name__ == '__main__':
    unittest.main()

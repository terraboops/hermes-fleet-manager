"""Dispatch receipt protocol and completion-watch integration tests."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
import fleet_ack


class DispatchReceiptTests(unittest.TestCase):
    def run_dispatch(self, stdout, returncode, stderr=''):
        with tempfile.TemporaryDirectory() as directory:
            payload = os.path.join(directory, 'payload')
            with open(payload, 'w') as f:
                f.write('Do the task.\nDONE TOKEN: DONE-test')
            result = SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)
            calls = []
            def watch(kind, *args, **kwargs):
                calls.append((kind, args, kwargs))
                return 'abcd'
            with mock.patch.object(sys, 'argv', ['fleet_ack.py', 'agent', payload]), \
                 mock.patch.object(fleet_ack, 'read_slug', return_value='fw12345678'), \
                 mock.patch.object(fleet_ack, 'resolve', return_value=('agent', None, 'agent')), \
                 mock.patch.object(fleet_ack, 'watch', side_effect=watch), \
                 mock.patch.object(fleet_ack.subprocess, 'run', return_value=result) as run, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as exit_result:
                    fleet_ack.main()
            return exit_result.exception.code, calls, run.call_args_list, output.getvalue()

    def test_definite_miss_cancels_ack_without_completion_watch(self):
        code, watches, commands, output = self.run_dispatch('NOT-LANDED-AFTER-RETRY-DISPATCH-agent-1234567890123\n', 4)
        self.assertEqual(code, 1)
        self.assertEqual([w[0] for w in watches], ['ack'])
        self.assertIn('ack-cancel', commands[-1].args[0])
        self.assertIn('NOT-DELIVERED', output)

    def test_success_receipts_arm_completion_watch(self):
        for receipt in ('LANDED', 'LANDED-RETRY', 'LANDED-PARKED-COMMITTED',
                        'LANDED DISPATCH-agent-name-1234567890123'):
            with self.subTest(receipt=receipt):
                code, watches, commands, output = self.run_dispatch(receipt + '\n', 0, 'diagnostic\n')
                self.assertEqual(code, 0)
                self.assertEqual([w[0] for w in watches], ['ack', 'add'])
                self.assertEqual(watches[1][1][1], 'DONE-test')
                self.assertIn('WATCH-ARMED', output)
                self.assertEqual(len(commands), 1)

    def test_bad_receipts_and_nonzero_exit_are_not_success(self):
        for stdout, stderr, code in [
            ('NOT-SUBMITTED-AFTER-RETRY-DISPATCH-agent-1234567890123', '', 2),
            ('LANDED', '', 1),
            ('LANDED-RETRY', '', 4),
            ('LANDED DISPATCH-agent-1234567890123', '', 1),
            ('LANDED DISPATCH-agent-123', '', 0),
            ('NOT-LANDED', '', 0),
            ('not a receipt', 'LANDED', 0),
            ('prefix LANDED', '', 0),
            ('LANDED-UNKNOWN', '', 0),
        ]:
            with self.subTest(stdout=stdout, stderr=stderr, code=code):
                result, watches, commands, _ = self.run_dispatch(stdout, code, stderr)
                self.assertEqual(result, 1)
                self.assertEqual([w[0] for w in watches], ['ack'])
                self.assertIn('ack-cancel', commands[-1].args[0])

    def test_uncertain_preserves_watches_without_retry(self):
        for stdout, stderr in [('UNCERTAIN-NO-TRANSCRIPT-DISPATCH-agent-1234567890123', ''),
                               ('', 'UNCERTAIN: transcript receipt pending')]:
            with self.subTest(stdout=stdout, stderr=stderr):
                code, watches, commands, output = self.run_dispatch(stdout, 3, stderr)
                self.assertEqual(code, 0)
                self.assertEqual([w[0] for w in watches], ['ack', 'add'])
                self.assertEqual(len(commands), 1)
                self.assertIn('WATCH-ARMED', output)

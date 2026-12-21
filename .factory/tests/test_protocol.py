"""Wire-level contracts and offline subprocess exercise of multipart ranking."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import campaign, protocol, recovery
from loop.plan_parser import Task
import campaign_fixture as fixture
from submission_fixture import HEADER


class ResponseContracts(unittest.TestCase):
    def test_one_object_and_no_ambiguous_values(self):
        good = '{"assessment":"A β regression test is present."}'
        self.assertEqual(protocol.assessment(' \n' + good + '\n', 32), 'A β regression test is present.')
        for bad in ('', 'REVIEW: ok', '```json\n' + good + '\n```', good + good,
                    good + ' trailing', '[]', 'null', '{"assessment":false}',
                    '{"assessment":""}', '{"assessment":"  "}', '{"assessment":"a\\u001bb"}',
                    '{"assessment":"\\udfff"}', '{"assessment":NaN}', '{"assessment":Infinity}',
                    '{"assessment":"a","assessment":"b"}', '{"assessment":"ok","other":2}',
                    '[' * 2000 + ']' * 2000, '{"assessment":' + '8' * 5000 + '}'):
            with self.subTest(bad=bad[:30]), self.assertRaises(protocol.ProtocolError):
                protocol.assessment(bad, 32)

    def test_explicit_incomplete_with_unsolicited_explanation_is_still_terminal(self):
        with self.assertRaises(protocol.IncompleteReview) as error:
            protocol.findings('{"complete":false,"reason":"private information"}')
        self.assertNotIn('private', str(error.exception))

    def test_invalid_provider_bytes_stop_judging_but_advice_is_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            harness = Path(directory) / 'fixture'
            harness.write_text('#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\n'
                               'sys.stdout.buffer.write(bytes([255]))\n')
            harness.chmod(0o700)
            args = fixture.run_args()
            root = Path(directory)
            roles = fixture.roles(root)
            config = fixture.config()
            config['harness']['command'] = str(harness)
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                advice = campaign._recovery_advice(recovery.Progress(escalated=True), roles, config,
                    args, Task(1, 'Fixture', 'pending'), root, 'one objective', 1)
                self.assertEqual(advice, '')
                with self.assertRaisesRegex(campaign.JudgeError, 'exit 125'):
                    campaign._rank_patches({'c': ({}, b'patch')}, 'one objective', 'fixture',
                                           roles['implementation'], args, root, str(harness))
            self.assertIn('using all objectives in order', log.getvalue())
            self.assertNotIn('retrying', log.getvalue())

    def test_duplicate_key_in_finding_cannot_overwrite_a_blocker(self):
        bad = ('{"complete":true,"findings":[{"severity":"BLOCKER","sever\\u0069ty":"INFO",'
               '"path":"src/task.py","problem":"Records lost"}]}')
        with self.assertRaisesRegex(protocol.ProtocolError, 'duplicate JSON key'):
            protocol.findings(bad)

    def test_oversize_diagnostic_is_bounded_and_does_not_quote_text(self):
        text = 'sensitive content' * 20
        self.assertEqual(protocol.assessment(json.dumps({'assessment': text}), len(text)), text)
        with self.assertRaisesRegex(protocol.ProtocolError, 'compress to at most 128') as error:
            protocol.assessment(json.dumps({'assessment': text}), 128)
        self.assertNotIn('sensitive', str(error.exception))

    def test_real_judge_budget_includes_prompt_and_separator_before_selecting_direct_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            harness = root / 'fixture'
            harness.write_text(HEADER + '''
text = sys.stdin.read()
assert len(text) <= 7500
if 'large proposal inspection' in text:
    submit({'assessment':'Checked this part'})
else:
    assert text.count('Checked this part') == 2
    submit({'ranking':['approach-b']})
''')
            harness.chmod(0o700)
            args = fixture.run_args()
            cfg = fixture.roles(root)['implementation']
            cfg['judge_context_chars'] = 7500
            with contextlib.redirect_stderr(io.StringIO()):
                order = campaign._rank_patches({'b': ({}, b'x' * 6200)}, 'synthetic task',
                                               'fixture', cfg, args, root, str(harness))
            self.assertEqual(order, ['b'])

    def test_real_subprocess_corrects_malformed_part_without_relaunch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            harness = root / 'fixture'
            harness.write_text(HEADER + '''
assert {'--print', '--no-session', '--no-builtin-tools'} <= set(sys.argv)
assert '--approve' not in sys.argv
text = sys.stdin.read()
assert len(text) <= 7500
assert 'Call factory_submit alone' in text
assert 'private rejection' not in text
if 'large proposal inspection' in text:
    assert '"assessment"' in text
    if 'part 2/2' in text:
        submit({'assessment':'checked second'}, rejected={'bad':'private rejection'})
    else:
        submit({'assessment':'checked first'})
else:
    assert '"ranking"' in text and 'checked first' in text and 'checked second' in text
    submit({'ranking': ['approach-c']})
''')
            harness.chmod(0o700)
            cfg = fixture.roles(root)['implementation']
            cfg['judge_context_chars'] = 7500
            args = fixture.run_args()
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                order = campaign._rank_patches({'c': ({}, b'x' * 9000)}, 'synthetic task',
                                               'fixture', cfg, args, root, str(harness))
            self.assertEqual(order, ['c'])
            self.assertEqual(log.getvalue().count('finished (exit 0)'), 3)
            self.assertEqual(log.getvalue().count('corrected in session'), 1)
            self.assertNotIn('private rejection', log.getvalue())

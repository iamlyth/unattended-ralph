"""Offline audit prevention, authoritative validation and field-only correction."""
import io
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop import protocol
from loop.protocol import Issue


AUDIT = {'kind': 'audit'}
FINDING = {'severity': 'BLOCKER', 'path': 'src/é.py:2-8', 'problem': '  Lost writes: Δ.  '}


def report(*items):
    return json.dumps({'complete': True, 'findings': items})


def check(answer, **history):
    request = json.dumps({'contract': AUDIT, 'answer': answer, **history})
    with patch.object(sys, 'stdin', io.StringIO(request)):
        return protocol._check_tool_call()


class AuditSchema(unittest.TestCase):
    def test_closed_record_is_fresh_down_to_descriptions_and_enum(self):
        first = protocol.finding_schema()
        first['properties']['severity']['enum'].clear()
        first['properties']['path']['description'] = ''
        first['required'].clear()
        schema = protocol.finding_schema()
        self.assertEqual(schema['type'], 'object')
        self.assertIs(schema['additionalProperties'], False)
        self.assertEqual(schema['required'], ['severity', 'path', 'problem'])
        fields = schema['properties']
        self.assertEqual(set(fields), set(schema['required']))
        self.assertEqual(fields['severity']['enum'], ['BLOCKER', 'WARN', 'INFO'])
        for field in fields.values():
            self.assertEqual(field['type'], 'string')
            self.assertTrue(field['description'])
        for key, limit in [('path', 512), ('problem', 2000)]:
            self.assertEqual((fields[key]['minLength'], fields[key]['maxLength']), (1, limit))
            self.assertIn(str(limit), fields[key]['description'])
            self.assertIn(fields[key]['description'], protocol.AUDIT_CONTRACT)

    def test_patterns_preserve_valid_unicode_and_reject_common_format_errors(self):
        fields = protocol.finding_schema()['properties']
        for key, values in [
            ('path', ['a', 'a-b_+/.hidden', '.../..x:2', '源/𐐀.py:٢-٤', 'β' * 512]),
            ('problem', ['ß', '  `123` → 数据丢失  ', '𐐀' * 2000, ' ' * 1999 + 'x']),
        ]:
            for value in values:
                item = {**FINDING, key: value}
                with self.subTest(key=key, value=value[:30]):
                    self.assertRegex(value, fields[key]['pattern'])
                    self.assertEqual(protocol.findings(report(item)), [item])

        bad_text = ['', ' ', 'a\nb', 'a\rb', 'a\tb', 'a\x00b', 'a\x85b', 'a\u2028b', 'a\u2029b']
        for key, values in [
            ('path', ['.', '..', '/abs', 'C:/abs', r'a\b', '../x', 'a/./b', 'a/..:1', 'a/../b', 'a//b',
                      'a/', '`a`', 'a,b', 'a;b', 'a b', 'a:1,b:2', 'a:1:2', 'a:1-', 'a:b', 'a:1-2-3']),
            ('problem', ['123', '...!!!']),
        ]:
            for value in bad_text + values:
                with self.subTest(key=key, value=value):
                    self.assertIsNone(re.fullmatch(fields[key]['pattern'], value))
                    with self.assertRaises(protocol.ProtocolError):
                        protocol.findings(report({**FINDING, key: value}))

    def test_authoritative_errors_identify_exact_slot_without_echoing_values(self):
        for key, value, issue in [
            ('severity', 'private', Issue.SEVERITY), ('path', 'private/☃', Issue.PATH),
            ('path', 'private:β', Issue.PATH), ('path', 'p' * 513, Issue.LENGTH),
            ('problem', 'α' * 2001, Issue.LENGTH), ('problem', 'private\ntext', Issue.TEXT),
            ('problem', '**No issues were found.**', Issue.PROBLEM), ('problem', '☃', Issue.PROBLEM),
        ]:
            with self.subTest(key=key, issue=issue):
                with self.assertRaises(protocol.ProtocolError) as error:
                    protocol.findings(report(FINDING, {**FINDING, key: value}))
                self.assertIs(error.exception.issue, issue)
                self.assertEqual(error.exception.field, f'finding_2_{key}')
                self.assertNotIn('private', str(error.exception))

    def test_single_patch_corrects_all_and_only_invalid_slots(self):
        self.assertEqual(protocol.FORMAT_ATTEMPTS, 2)
        draft = json.dumps({'findings': [FINDING, {'severity': 'private', 'path': '../private',
                                                    'problem': 'none'}]})
        result = check(draft)
        self.assertEqual(set(result), {'status', 'fields', 'error'})
        self.assertEqual(result['status'], 'retry')
        self.assertEqual(result['fields'], {'complete': 'complete', 'finding_2_path': 'path',
                         'finding_2_problem': 'problem', 'finding_2_severity': 'severity'})
        for hint in ('JSON boolean', 'invalid relative path', ':start-end', 'BLOCKER', 'one letter'):
            self.assertIn(hint, result['error'])
        self.assertNotIn('private', result['error'])
        replacement = {'severity': 'WARN', 'path': 'src/δ:4', 'problem': 'Missing check'}
        changes = {'complete': True, **{f'finding_2_{k}': v for k, v in replacement.items()}}
        fixed = protocol.validate_submission(AUDIT, json.dumps(changes), draft)
        self.assertEqual(protocol.findings(fixed), [FINDING, replacement])
        for invalid, issue, field in [
            ({**changes, 'finding_1_severity': 'INFO'}, Issue.STRUCTURE, None),
            ({**changes, 'finding_2_path': '/abs'}, Issue.PATH, 'finding_2_path'),
            ({**changes, 'complete': 1}, Issue.FIELD, 'complete'),
            ({k: v for k, v in changes.items() if k != 'finding_2_path'}, Issue.STRUCTURE, 'finding_2_path'),
        ]:
            with self.subTest(issue=issue, field=field):
                with self.assertRaises(protocol.ProtocolError) as error:
                    protocol.validate_submission(AUDIT, json.dumps(invalid), draft)
                self.assertEqual((error.exception.issue, error.exception.field), (issue, field))
        self.assertEqual(check(json.dumps({'complete': False}), previous=draft), {'status': 'incomplete'})

    def test_hint_limit_does_not_drop_required_corrections(self):
        result = check(report(*[{**FINDING, 'path': 'private' * 100}] * 100))
        self.assertLessEqual(len(result['error']), 1024)
        self.assertIn('compress to at most 512', result['error'])
        self.assertNotIn('private', result['error'])
        self.assertEqual(result['fields'], {f'finding_{i}_path': 'path' for i in range(1, 101)})

    def test_incomplete_ambiguous_and_preserved_findings_cannot_be_cleared(self):
        incomplete = '{"complete":false,"findings":[]}'
        self.assertEqual(check(incomplete), {'status': 'incomplete'})
        with self.assertRaises(protocol.IncompleteReview):
            protocol.validate_submission(AUDIT, report(), incomplete)
        for draft, issue in [
            (report({'nested': FINDING}), Issue.AMBIGUOUS),
            ('{"complete":true,"findings":[],"findings":[]}', Issue.DUPLICATE),
        ]:
            with self.subTest(issue=issue):
                self.assertEqual(check(draft), {'status': 'ambiguous'})
                with self.assertRaises(protocol.ProtocolError) as error:
                    protocol.validate_submission(AUDIT, report(), draft)
                self.assertIs(error.exception.issue, issue)

        draft = json.dumps({'complete': True, 'findings': [FINDING], 'private': 1})
        result = check(draft)
        self.assertEqual(result['status'], 'retry')
        self.assertNotIn('private', result['error'])
        for changed, field in [(report(), 'findings'), (report({**FINDING, 'severity': 'INFO'}),
                                                        'finding_1_severity')]:
            with self.assertRaises(protocol.ProtocolError) as error:
                protocol.validate_submission(AUDIT, changed, draft)
            self.assertIs(error.exception.issue, Issue.PRESERVATION)
            self.assertEqual(error.exception.field, field)

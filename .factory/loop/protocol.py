"""Strict final-answer contracts. Provider event streams are not model answers."""
from __future__ import annotations

from collections.abc import Collection
from enum import Enum
import json
import re
import sys

FORMAT_ATTEMPTS = 2
_FINDING_FIELDS = ('severity', 'path', 'problem')
_SEVERITIES = ('BLOCKER', 'WARN', 'INFO')
_PATH_LIMIT = 512
_PROBLEM_LIMIT = 2000
_SEVERITY_HINT = 'Use BLOCKER for required fixes, WARN for nonblocking improvements, INFO for observations.'
_PATH_HINT = (
    f'Give one repository-relative path (1-{_PATH_LIMIT} characters), e.g. src/file.py:42. '
    'Use letters, numbers, _ . + - and / between components; optional :line or :start-end. '
    'No absolute paths, . or .. components, spaces, backticks or lists.'
)
_PROBLEM_HINT = (
    f'Describe the defect, evidence and expected behavior on one printable line (1-{_PROBLEM_LIMIT} '
    'characters). Include at least one letter; no tabs, line breaks or placeholders like "no findings".'
)
JSON_ONLY = ('Call factory_submit alone. Never print an answer. Correct errors in this session '
             'without changing decisions or dropping findings.')
AUDIT_CONTRACT = (
    JSON_ONLY + '\nFor a completed review with no findings: {"complete":true,"findings":[]}\n'
    'Otherwise include every finding in the array, for example: '
    '{"complete":true,"findings":[{"severity":"BLOCKER","path":"src/file.py:42",'
    '"problem":"Concrete defect, evidence and expected behavior"}]}\n'
    f'{_SEVERITY_HINT} {_PATH_HINT} {_PROBLEM_HINT} '
    'If unable to complete the review, set complete to false; never claim a clean review. '
    'If asked for field corrections, submit only the requested fields using the new tool schema.'
)


class Issue(str, Enum):
    INVALID = 'invalid'
    FIELD = 'field'
    PATH = 'path'
    LENGTH = 'length'
    TEXT = 'text'
    SEVERITY = 'severity'
    PROBLEM = 'problem'
    STRUCTURE = 'structure'
    AMBIGUOUS = 'ambiguous'
    DUPLICATE = 'duplicate'
    PRESERVATION = 'preservation'


class ProtocolError(ValueError):
    """Safe structural diagnostic. Never include text or keys from a response."""

    def __init__(self, message: str, issue: Issue = Issue.INVALID, field: str | None = None):
        super().__init__(message)
        self.issue = issue
        self.field = field


class IncompleteReview(ValueError):
    """An explicit inability to complete a review is not a formatting defect."""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError('duplicate JSON key', Issue.DUPLICATE)
        result[key] = value
    return result


def _invalid_number(_):
    raise ProtocolError('only integer JSON numbers are supported', Issue.STRUCTURE)


def _fields(value, location: str, *fields: str, slot_prefix: str = '') -> dict:
    if not isinstance(value, dict) or value.keys() != set(fields):
        missing = set(fields) - value.keys() if isinstance(value, dict) else set()
        field = slot_prefix + missing.pop() if len(missing) == 1 else None
        raise ProtocolError(f'{location}: expected exactly {", ".join(fields)}', Issue.STRUCTURE, field)
    return value


def _decode(answer: str):
    try:
        return json.loads(answer, object_pairs_hook=_unique, parse_constant=_invalid_number,
                          parse_float=_invalid_number)
    except ProtocolError:
        raise
    except json.JSONDecodeError as exc:
        raise ProtocolError(f'expected one valid JSON object (line {exc.lineno}, column {exc.colno})',
                            Issue.STRUCTURE) from None
    except (ValueError, RecursionError):
        raise ProtocolError('expected one valid JSON object', Issue.STRUCTURE) from None


def _object(answer: str, *fields: str) -> dict:
    return _fields(_decode(answer), 'response', *fields)


def _text(value, name: str, limit: int, field: str | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ProtocolError(f'{name}: expected nonempty printable single-line text', Issue.TEXT, field)
    if len(value) > limit:
        raise ProtocolError(f'{name}: {len(value)} characters exceeds {limit}; '
                            f'compress to at most {limit} characters without losing essential evidence',
                            Issue.LENGTH, field)
    return value


def ranking(answer: str, available: Collection[str]) -> list[str]:
    order = _object(answer, 'ranking')['ranking']
    if (not isinstance(order, list) or not order or len(order) != len(available)
            or not all(isinstance(item, str) for item in order) or set(order) != set(available)):
        raise ProtocolError('ranking must list every available ID exactly once, best first')
    return order


def assessment(answer: str, limit: int) -> str:
    return _text(_object(answer, 'assessment')['assessment'], 'assessment', limit)


def groups(answer: str, count: int, strategies: Collection[str]) -> list[dict]:
    items = _object(answer, 'groups')['groups']
    if not isinstance(items, list) or not items:
        raise ProtocolError('groups must be a nonempty array')
    indices = []
    for i, item in enumerate(items, 1):
        _fields(item, f'group {i}', 'strategy', 'objectives')
        strategy, group = item['strategy'], item['objectives']
        if not isinstance(strategy, str) or strategy not in strategies:
            raise ProtocolError(f'group {i}: unsupported strategy')
        if not isinstance(group, list) or not group or not all(type(n) is int for n in group):
            raise ProtocolError(f'group {i}: expected a nonempty array of integer objective IDs')
        indices.extend(group)
    if sorted(indices) != list(range(1, count + 1)):
        raise ProtocolError('groups must cover each current objective exactly once')
    return items


def _path_pattern(name_char: str, digit: str) -> str:
    # Consume each slash with the next component's required start: a non-dot
    # after zero to two dots, or three dots. This excludes empty, . and ..
    # components without lookaround or nested runs of arbitrary length.
    start = rf'(?:(?:\.\.?)?{name_char}|\.\.\.)'
    rest = rf'(?:{name_char}|\.|/{start}){{0,{_PATH_LIMIT - 1}}}'
    number = rf'{digit}{{1,{_PATH_LIMIT}}}'
    return rf'^{start}{rest}(?::{number}(?:-{number})?)?$'


# ECMA-262 \w and \d are ASCII-only. Admit non-ASCII candidates in the
# schema; Python enforces Unicode categories, printability and actual lengths.
_NON_ASCII = r'[^\x00-\xa0\s]'
_SCHEMA_PATH = _path_pattern(rf'(?:[a-zA-Z0-9_+-]|{_NON_ASCII})', rf'(?:[0-9]|{_NON_ASCII})')
# Require a possible letter. The prefix consumes only printable ASCII nonletters.
_SCHEMA_PROBLEM = (
    rf'^[\x20-\x40\x5b-\x60\x7b-\x7e]{{0,{_PROBLEM_LIMIT - 1}}}(?:[A-Za-z]|{_NON_ASCII})'
    rf'[^\x00-\x1f\x7f-\x9f\u2028\u2029]{{0,{_PROBLEM_LIMIT - 1}}}$'
)


def finding_schema() -> dict:
    """A fresh, closed finding record for submission and field-only corrections."""
    return {
        'type': 'object', 'required': list(_FINDING_FIELDS), 'additionalProperties': False,
        'properties': {
            'severity': {'type': 'string', 'enum': list(_SEVERITIES), 'description': _SEVERITY_HINT},
            'path': {'type': 'string', 'minLength': 1, 'maxLength': _PATH_LIMIT,
                     'pattern': _SCHEMA_PATH, 'description': _PATH_HINT},
            'problem': {'type': 'string', 'minLength': 1, 'maxLength': _PROBLEM_LIMIT,
                        'pattern': _SCHEMA_PROBLEM, 'description': _PROBLEM_HINT},
        },
    }


_PATH = re.compile(_path_pattern(r'[\w+-]', r'\d'))
_EMPTY_PROBLEM = re.compile(r'(?:none|n/a|no (?:findings|issues)(?: (?:were )?found| to report)?)\.?', re.I)


def _audit_history(answer: str) -> dict:
    # Recognition only, never acceptance. An unsupported numeric field must
    # not hide an explicit refusal or erase otherwise valid submitted findings.
    try:
        record = json.loads(answer, object_pairs_hook=_unique, parse_int=float)
    except ProtocolError:
        raise
    except json.JSONDecodeError:
        return {}  # Prose cannot be accepted directly.
    except (RecursionError, ValueError) as exc:
        raise ProtocolError('ambiguous audit record', Issue.AMBIGUOUS) from exc
    if not isinstance(record, dict):
        raise ProtocolError('ambiguous audit record', Issue.AMBIGUOUS)
    if record.get('complete') is False:
        raise IncompleteReview('specialist explicitly reported an incomplete review')
    # A misplaced or nested finding has no stable slot. Never treat it as an
    # empty draft that a later full submission can replace with a clean verdict.
    items = record.get('findings', [])
    if (not isinstance(items, list) or any(not isinstance(item, dict) for item in items)
            or record.keys() & set(_FINDING_FIELDS)
            or any(isinstance(v, (dict, list)) for k, v in record.items() if k != 'findings')
            or any(isinstance(v, (dict, list)) for item in items for v in item.values())):
        raise ProtocolError('ambiguous findings: expected an array of flat finding objects',
                            Issue.AMBIGUOUS, 'findings')
    return record


def _check_field(index: int, key: str, value) -> None:
    field = f'finding_{index}_{key}'
    if key == 'severity':
        if value not in _SEVERITIES:
            raise ProtocolError(f'finding {index}: invalid severity; {_SEVERITY_HINT}', Issue.SEVERITY, field)
    elif key == 'path':
        path = _text(value, f'finding {index} path', _PATH_LIMIT, field)
        if not _PATH.fullmatch(path):
            raise ProtocolError(f'finding {index}: invalid relative path; {_PATH_HINT}', Issue.PATH, field)
    elif key == 'problem':
        problem = _text(value, f'finding {index} problem', _PROBLEM_LIMIT, field)
        if not any(c.isalpha() for c in problem) or _EMPTY_PROBLEM.fullmatch(problem.strip(' *_`')):
            raise ProtocolError(f'finding {index}: missing or contradictory problem; {_PROBLEM_HINT}',
                                Issue.PROBLEM, field)


def findings(answer: str) -> list[dict]:
    _audit_history(answer)
    report = _decode(answer)
    _fields(report, 'response', 'complete', 'findings')
    if report['complete'] is not True:
        raise ProtocolError('complete must be a JSON boolean', Issue.FIELD, 'complete')
    items = report['findings']
    if not isinstance(items, list):
        raise ProtocolError('findings must be an array', Issue.STRUCTURE, 'findings')
    for i, item in enumerate(items, 1):
        _fields(item, f'finding {i}', *_FINDING_FIELDS, slot_prefix=f'finding_{i}_')
        for key in _FINDING_FIELDS:
            _check_field(i, key, item[key])
    return items


def _corrections(report: dict) -> dict:
    """Derive every editable slot from the original draft, never from the patch."""
    items = report.get('findings')
    if report.keys() - {'complete', 'findings'} or not isinstance(items, list):
        return {}
    slots = {}
    if report.get('complete') is not True:  # Explicit false already stopped in _audit_history.
        slots['complete'] = (report, 'complete', 'expected an explicit JSON boolean: true only if the '
                             'review is complete, false otherwise')
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict) or item.keys() - set(_FINDING_FIELDS):
            return {}  # Structural error: never silently strip unexpected fields.
        for key in _FINDING_FIELDS:
            try:
                _check_field(i, key, item.get(key))
            except ProtocolError as error:
                slots[error.field] = (item, key, str(error))
    return slots


def _preserve_findings(prior: list[dict], current: list[dict]) -> None:
    """A correction may fix invalid fields, never replace a valid finding."""
    if len(current) != len(prior):
        raise ProtocolError('correction changed the number of findings', Issue.PRESERVATION, 'findings')
    for index, (old, new) in enumerate(zip(prior, current), 1):
        for key in _FINDING_FIELDS:
            if key not in old or old[key] == new[key]:
                continue
            try:
                _check_field(index, key, old[key])
            except ProtocolError:
                continue
            raise ProtocolError(f'correction changed valid {key} of finding {index}',
                                Issue.PRESERVATION, f'finding_{index}_{key}')


def validate_submission(contract: dict, answer: str, previous: str | None = None) -> str:
    """Resolve and validate the decision both inside Pi and outside its trust boundary."""
    kind = contract['kind']
    if kind == 'audit':
        draft = _audit_history(previous) if previous else {}
        slots = _corrections(draft)
        if slots:
            _audit_history(answer)  # Explicit incomplete reviews remain terminal.
            changes = _object(answer, *slots)
            for name, (target, key, _) in slots.items():
                target[key] = changes[name]
            answer = json.dumps(draft)
        current = findings(answer)
        if 'findings' in draft and not slots:
            _preserve_findings(draft['findings'], current)
    elif kind == 'ranking':
        ranking(answer, contract['available'])
    elif kind == 'assessment':
        assessment(answer, contract['limit'])
    elif kind == 'groups':
        groups(answer, contract['count'], contract['strategies'])
    else:
        raise ValueError('unknown submission contract')
    return answer


def _bounded_hint(message: str) -> str:
    # Keep every required slot in fields, even if the diagnostic is too long.
    if len(message) > 1024:
        return message[:960] + '... Correct all requested fields in the updated schema.'
    return message


def _check_tool_call():
    # Invoked by the protected Pi extension in isolated Python. No payload in argv,
    # files or diagnostics. Only a structural error may go back to the same agent.
    request = json.load(sys.stdin)
    contract = request['contract']
    answer = request['answer']
    try:
        validate_submission(contract, answer, request.get('previous'))
    except IncompleteReview:
        return {'status': 'incomplete'}
    except ProtocolError as error:
        if contract['kind'] == 'audit' and 'previous' not in request:
            try:
                slots = _corrections(_audit_history(answer))
            except ProtocolError:
                return {'status': 'ambiguous'}
            if slots:
                return {'status': 'retry', 'fields': {name: key for name, (_, key, _) in slots.items()},
                        'error': _bounded_hint('; '.join(f'{name}: {reason}'
                                                         for name, (_, _, reason) in slots.items()))}
        return {'status': 'retry', 'error': _bounded_hint(str(error))}
    return {'status': 'accepted'}


if __name__ == '__main__':
    print(json.dumps(_check_tool_call()))

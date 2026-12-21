"""Pi tool declarations and the trusted boundary for its JSONL event stream."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
import re

from . import protocol

TOOL = 'factory_submit'
EXTENSION = './.factory/loop/factory-submit.mjs'


def _record(**fields):
    return {'type': 'object', 'properties': fields, 'required': list(fields), 'additionalProperties': False}


def schema(contract: dict) -> dict:
    kind = contract['kind']
    if kind == 'audit':
        finding = protocol.finding_schema()
        return _record(complete={'type': 'boolean'}, findings={'type': 'array', 'items': finding})
    if kind == 'ranking':
        ids = contract['available']
        return _record(ranking={'type': 'array', 'items': {'type': 'string', 'enum': ids},
                                'minItems': len(ids), 'maxItems': len(ids), 'uniqueItems': True})
    if kind == 'assessment':
        return _record(assessment={'type': 'string', 'minLength': 1, 'maxLength': contract['limit']})
    if kind == 'groups':
        group = _record(strategy={'type': 'string', 'enum': contract['strategies']},
                        objectives={'type': 'array', 'minItems': 1,
                                    'items': {'type': 'integer', 'minimum': 1, 'maximum': contract['count']}})
        return _record(groups={'type': 'array', 'items': group, 'minItems': 1})
    raise ValueError('unknown submission contract')


def options(contract: dict) -> list[str]:
    # Use a path relative to the checkout, not a host path outside the Pi2 mount.
    settings = {'contract': contract, 'schema': schema(contract), 'attempts': protocol.FORMAT_ATTEMPTS}
    args = ['--mode', 'json', '--extension', EXTENSION, '--factory-contract',
            json.dumps(settings, separators=(',', ':')), '--no-approve']
    if contract['kind'] != 'audit':
        args.extend(['--no-builtin-tools', '--no-mcp', '--tools', TOOL])
    return args


# Pi JSONL control records with no decision content. Unknown event shapes
# cannot establish that an interrupted review is safe to repeat.
_CONTROL_EVENTS = {
    'session', 'agent_start', 'turn_start', 'queue_update', 'entry_appended',
    'session_info_changed', 'thinking_level_changed', 'compaction_start', 'compaction_end',
    'auto_retry_start', 'auto_retry_end', 'summarization_retry_scheduled',
    'summarization_retry_attempt_start', 'summarization_retry_finished',
}


class ReplayState(Enum):
    """Fixed labels only. A stopped process never establishes acceptance."""
    INVESTIGATING = 'investigating'
    SUBMITTING = 'factory_submit started'
    CORRECTING = 'correction pending or in progress'
    SUBMITTED = 'submission result without clean process exit'
    TEXT = 'unfinished assistant text'
    TOOL = 'unidentified or inconsistent tool stream'
    UNRESOLVED = 'delayed tool identity not confirmed by a matching turn result'
    TRUNCATED = 'truncated or invalid JSONL'
    ABORTED = 'aborted session'
    AMBIGUOUS = 'unrecognized or malformed Pi event'


# Never infer tool permissions from a partial name or an unknown extension.
_INVESTIGATION_TOOLS = frozenset({'read', 'grep', 'find', 'ls', 'bash'})


_CORRECTION = 'factory-submission-required'


class _StreamBlocks:
    """Correlate Pi deltas with the final blocks of one assistant message."""

    def __init__(self):
        self.started: dict[int, tuple[str, str]] = {}
        self.delayed = False
        self.ended: set[int] = set()
        self.text: dict[int, str | None] = {}

    def __bool__(self):
        return bool(self.started or self.text)

    def text_update(self, index: int, update: dict) -> bool:
        if index in self.started:
            return False
        if update['type'] == 'text_start' and index not in self.text:
            self.text[index] = None
            return True
        if index not in self.text or self.text[index] is not None:
            return False
        if update['type'] == 'text_delta':
            return isinstance(update.get('delta'), str)
        if update['type'] == 'text_end' and isinstance(update.get('content'), str):
            self.text[index] = update['content']
            return True
        return False

    def tool_update(self, index: int, update: dict) -> bool:
        step = update['type']
        if step == 'toolcall_start':
            if index in self.started or index in self.text:
                return False
            self.started[index] = ('', '')
        elif index not in self.started or index in self.ended:
            return False
        if step == 'toolcall_delta' and not isinstance(update.get('delta'), str):
            return False
        if step not in ('toolcall_start', 'toolcall_delta', 'toolcall_end'):
            return False
        # Some streams supply name/id in a later chunk. Only fill blanks;
        # never repair contradictory metadata or guess from argument text.
        if step != 'toolcall_start' and (update.get('toolName') == '' or update.get('id') == ''):
            return False
        if not self._identify(index, update.get('toolName', ''), update.get('id', '')):
            return False
        if step == 'toolcall_end':
            call = update['toolCall']
            if (call['type'] != 'toolCall' or not call['name'] or not call['id']
                    or not self._identify(index, call['name'], call['id'])):
                return False
            self.ended.add(index)
            return True
        if not all(self.started[index]):
            self.delayed = True
        return 'toolCall' not in update

    def _identify(self, index: int, name: str, ident: str) -> bool:
        old_name, old_id = self.started[index]
        if not isinstance(name, str) or not isinstance(ident, str):
            return False
        if name and (name not in _INVESTIGATION_TOOLS or old_name and name != old_name):
            return False
        if ident and ((old_id and ident != old_id) or any(
                i != index and other == ident for i, (_, other) in self.started.items())):
            return False
        self.started[index] = (name or old_name, ident or old_id)
        return True

    def finish(self, msg: dict) -> ReplayState:
        if msg['role'] != 'assistant' or self.started.keys() != self.ended:
            return ReplayState.TOOL
        for index, expected in self.started.items():
            block = msg['content'][index]
            if block['type'] != 'toolCall' or (block['name'], block['id']) != expected:
                return ReplayState.TOOL
        for index, text in self.text.items():
            if text is None or msg['stopReason'] != 'toolUse':
                return ReplayState.TEXT
            block = msg['content'][index]
            if block['type'] != 'text' or block['text'] != text:
                return ReplayState.TEXT
        return ReplayState.INVESTIGATING


def _submission_result(msg: dict) -> ReplayState:
    if msg.get('isError') is True:
        return ReplayState.CORRECTING
    if msg.get('isError') is False:
        return ReplayState.SUBMITTED
    return ReplayState.SUBMITTING


def _message_state(msg: dict, errors: list[str], *, starting: bool = False) -> ReplayState:
    if msg.get('customType') == _CORRECTION:
        return ReplayState.CORRECTING
    if msg['role'] == 'toolResult':
        if msg['toolName'] == TOOL:
            return _submission_result(msg)
        return ReplayState.INVESTIGATING if msg['toolName'] in _INVESTIGATION_TOOLS else ReplayState.TOOL
    if msg['role'] in ('system', 'user', 'custom'):
        return ReplayState.INVESTIGATING
    if msg['role'] != 'assistant' or not isinstance(msg['content'], list):
        return ReplayState.AMBIGUOUS
    calls = [c for c in msg['content'] if c['type'] == 'toolCall']
    if any(c['name'] == TOOL for c in calls):
        return ReplayState.SUBMITTING
    if starting:
        return ReplayState.AMBIGUOUS if msg['content'] else ReplayState.INVESTIGATING
    if msg['stopReason'] == 'error':
        if isinstance(msg.get('errorMessage'), str):
            errors.append(msg['errorMessage'])
        if all(c['type'] == 'thinking' or (c['type'] == 'text' and not c.get('text')) for c in msg['content']):
            return ReplayState.INVESTIGATING
        return ReplayState.AMBIGUOUS
    if msg['stopReason'] == 'stop' and not calls:
        return ReplayState.CORRECTING  # Text-only replies consume the same correction allowance.
    if msg['stopReason'] == 'toolUse' and calls:
        if any(c['name'] not in _INVESTIGATION_TOOLS or not c.get('id') for c in calls):
            return ReplayState.TOOL
        return ReplayState.INVESTIGATING
    return ReplayState.AMBIGUOUS


def replay_state(stream: bytes, errors: list[str] | None = None) -> ReplayState:
    """Classify an interrupted Pi JSONL stream without inspecting tool arguments."""
    if errors is None:
        errors = []
    settled = False
    decision = ReplayState.INVESTIGATING
    blocks = _StreamBlocks()
    # A delayed identity is weaker evidence than a fully identified start.
    # Do not release it until the assistant call and turn results agree.
    awaiting: dict[str, str] = {}
    try:
        for line in stream.split(b'\n'):
            if not line:
                continue
            event = json.loads(line, object_pairs_hook=protocol._unique)
            if not isinstance(event, dict) or not isinstance(event.get('type'), str) or settled:
                return ReplayState.AMBIGUOUS
            kind = event['type']
            if event.get('aborted'):
                return ReplayState.ABORTED
            errors.extend(e for e in (event.get('errorMessage'), event.get('finalError')) if isinstance(e, str))
            if event.get('toolName') == TOOL:
                decision = _submission_result(event)
            if (event.get('entry', {}).get('customType') == _CORRECTION
                    or any(entry.get('customType') == _CORRECTION for entry in event.get('entries', []))):
                return ReplayState.CORRECTING
            if kind in _CONTROL_EVENTS:
                if (blocks or awaiting) and kind in ('turn_start', 'agent_start'):
                    return ReplayState.TOOL
                continue
            if kind == 'error':
                if not isinstance(event.get('errorMessage'), str) or event.keys() - {'type', 'errorMessage'}:
                    return ReplayState.AMBIGUOUS
            elif kind == 'agent_settled':
                if event['aborted'] is not False or blocks:
                    return ReplayState.AMBIGUOUS
                settled = True
            elif kind == 'agent_end':
                for msg in event['messages']:
                    state = _message_state(msg, errors)
                    if state is not ReplayState.INVESTIGATING:
                        decision = state
            elif kind == 'message_update':
                if awaiting:
                    return ReplayState.TOOL
                update = event['assistantMessageEvent']
                if 'message' in event or 'partial' in update or 'message' in update:
                    return ReplayState.AMBIGUOUS
                step = update['type']
                index = update.get('contentIndex')
                if update.get('toolName') == TOOL or update.get('toolCall', {}).get('name') == TOOL:
                    decision = ReplayState.SUBMITTING
                if decision is not ReplayState.INVESTIGATING:
                    continue  # Never reset a decision; later results may refine its label.
                if step == 'start':
                    continue
                if type(index) is not int or index < 0:
                    return ReplayState.TOOL
                if step.startswith('toolcall_'):
                    if not blocks.tool_update(index, update):
                        return ReplayState.TOOL
                elif step.startswith('text_'):
                    if not blocks.text_update(index, update):
                        return ReplayState.TEXT
                elif (step not in ('thinking_start', 'thinking_delta', 'thinking_end')
                      or index in blocks.started or index in blocks.text):
                    return ReplayState.AMBIGUOUS
            elif kind in ('tool_execution_start', 'tool_execution_update', 'tool_execution_end'):
                if blocks.delayed:
                    return ReplayState.TOOL  # Execution before a confirmed assistant message.
                if event.get('toolName') != TOOL:
                    if event.get('toolName') not in _INVESTIGATION_TOOLS:
                        return ReplayState.TOOL
                    if awaiting and awaiting.get(event.get('toolCallId')) != event['toolName']:
                        return ReplayState.TOOL
            elif kind in ('turn_end', 'message_end', 'message_start'):
                msg = event['message']
                state = _message_state(msg, errors, starting=kind == 'message_start')
                if state is not ReplayState.INVESTIGATING:
                    decision = state
                for result in event.get('toolResults', []):
                    if result['toolName'] == TOOL:
                        decision = _submission_result(result)
                if decision is not ReplayState.INVESTIGATING:
                    continue
                if awaiting and kind != 'turn_end':
                    if msg['role'] != 'toolResult' or awaiting.get(msg.get('toolCallId')) != msg['toolName']:
                        return ReplayState.TOOL
                if blocks:
                    if kind == 'message_start':
                        return ReplayState.AMBIGUOUS
                    state = blocks.finish(msg)
                    if state is not ReplayState.INVESTIGATING:
                        return state
                    if blocks.delayed:
                        if msg['stopReason'] != 'toolUse' or len(blocks.started) != sum(
                                c['type'] == 'toolCall' for c in msg['content']):
                            return ReplayState.TOOL
                        awaiting = {ident: name for name, ident in blocks.started.values()}
                    blocks = _StreamBlocks()
                if kind == 'turn_end':
                    if msg['role'] != 'assistant' or not isinstance(event['toolResults'], list):
                        return ReplayState.AMBIGUOUS
                    requests = [(c['id'], c['name']) for c in msg['content'] if c['type'] == 'toolCall']
                    results = [(r['toolCallId'], r['toolName']) for r in event['toolResults']]
                    if requests and not results:
                        return ReplayState.CORRECTING
                    if len(set(requests)) != len(requests) or sorted(requests) != sorted(results):
                        return ReplayState.TOOL
                    if awaiting and (sorted(awaiting.items()) != sorted(requests)
                                     or any(r.get('role') != 'toolResult' for r in event['toolResults'])):
                        return ReplayState.TOOL
                    awaiting = {}
            else:
                return ReplayState.AMBIGUOUS
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ReplayState.TRUNCATED
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return ReplayState.AMBIGUOUS
    if decision is ReplayState.INVESTIGATING and (blocks.delayed or awaiting):
        return ReplayState.UNRESOLVED
    if decision is ReplayState.INVESTIGATING and blocks.text:
        return ReplayState.TEXT
    return decision


def replay_safe(stream: bytes, errors: list[str] | None = None) -> bool:
    return replay_state(stream, errors) is ReplayState.INVESTIGATING


class SubmissionIssue(Enum):
    INCOMPLETE = 'explicitly_incomplete'
    ENCODING = 'invalid_utf8'
    STREAM = 'invalid_event_stream'
    ABORTED = 'aborted'
    TRUNCATED = 'truncated_turn'
    UNMATCHED = 'unmatched_call_or_result'
    MISSING = 'missing_submission'
    UNSETTLED = 'missing_settlement'
    UNEXECUTED = 'tool_not_executed'
    MISSING_CORRECTION = 'missing_correction'
    MISMATCH = 'tool_arguments_mismatch'
    UNEXPECTED = 'unexpected_turn_or_tool'


@dataclass
class AuditTrace:
    """Structural observations only. Never retain messages, arguments or tool IDs."""
    replay: ReplayState | None = None
    issue: SubmissionIssue | protocol.Issue | None = None
    field: str | None = None
    correction_attempted: bool | None = None

    def rejected(self, error: protocol.ProtocolError) -> None:
        self.issue = error.issue
        if error.field and re.fullmatch(r'complete|findings|finding_[1-9][0-9]{0,8}_(?:path|problem|severity)', error.field):
            self.field = error.field

    @property
    def label(self) -> str:
        if not self.issue:
            return ''
        stage = 'correction' if self.correction_attempted else 'submission'
        return f'{stage}: {self.issue.value}' + (f' ({self.field})' if self.field else '')


class ProviderError(RuntimeError):
    """For the bounded transport retry classifier only. Never log the raw message."""


def extract(stream: str, contract: dict, progress=None, *, trace: AuditTrace | None = None) -> str:
    """Accept only a single, final, successful submission, never assistant prose."""
    trace = trace or AuditTrace()

    def reject(issue: SubmissionIssue, message: str):
        trace.issue = issue
        raise protocol.ProtocolError(message)

    answer = previous = provider_error = None
    diagnostic = 'missing factory_submit call'
    settled = False
    try:
        for line in stream.split('\n'):
            if not line:
                continue
            event = json.loads(line, object_pairs_hook=protocol._unique)
            kind = event['type']
            if settled:
                reject(SubmissionIssue.UNEXPECTED, 'unexpected event after settlement')
            if kind == 'agent_settled':
                if event['aborted'] is not False:
                    reject(SubmissionIssue.ABORTED, f'submission aborted: {diagnostic}')
                settled = True
            if kind != 'turn_end':
                continue
            trace.correction_attempted = previous is not None
            if answer is not None:
                reject(SubmissionIssue.UNEXPECTED, 'turn after final submission')
            message, results = event['message'], event['toolResults']
            if message['role'] != 'assistant' or not isinstance(results, list):
                reject(SubmissionIssue.STREAM, 'invalid Pi turn')
            calls = [c for c in message['content'] if c['type'] == 'toolCall']
            submitted = any(c['name'] == TOOL for c in calls)
            if submitted != any(r['toolName'] == TOOL for r in results):
                reject(SubmissionIssue.UNMATCHED, 'unmatched submission request or result')
            if message['stopReason'] == 'error' and not submitted:
                provider_error = message.get('errorMessage')
                continue
            if message['stopReason'] in ('aborted', 'length'):
                reject(SubmissionIssue.ABORTED if message['stopReason'] == 'aborted' else SubmissionIssue.TRUNCATED,
                       'aborted or truncated Pi turn')
            if results and not any(r['toolName'] == TOOL for r in results):
                if contract['kind'] != 'audit' or previous is not None:
                    reject(SubmissionIssue.UNEXPECTED, 'unexpected tool during submission')
                continue
            if not results:
                if previous is not None:
                    reject(SubmissionIssue.MISSING_CORRECTION, 'missing corrected submission')
                previous = ''.join(c['text'] for c in message['content'] if c['type'] == 'text')
                continue
            if len(results) != 1 or message['stopReason'] != 'toolUse':
                reject(SubmissionIssue.UNEXPECTED, 'submission must be the only final action')
            result = results[0]
            if (len(calls) != 1 or calls[0]['name'] != TOOL or not result['toolCallId']
                    or calls[0]['id'] != result['toolCallId'] or result['role'] != 'toolResult'):
                reject(SubmissionIssue.UNMATCHED, 'unmatched submission result')
            args = json.dumps(calls[0]['arguments'])
            if result['isError'] is True:
                try:
                    protocol.validate_submission(contract, args, previous)
                except protocol.ProtocolError as error:
                    diagnostic = str(error)
                    if previous is not None:
                        raise protocol.ProtocolError(f'invalid correction: {diagnostic}',
                                                     error.issue, error.field) from error
                else:
                    reject(SubmissionIssue.UNEXECUTED, 'valid submission was not executed')
                previous = args
                continue
            answer = result['details']['answer']
            if result['isError'] is not False or not isinstance(answer, str):
                reject(SubmissionIssue.UNMATCHED, 'invalid submission result')
            # Match the actual wire arguments, then independently reconstruct the
            # original report from this invocation's draft and field-only patch.
            protocol.validate_submission(contract, args, previous)
            if protocol._decode(answer) != calls[0]['arguments']:
                reject(SubmissionIssue.MISMATCH, 'submission does not match tool arguments')
            answer = protocol.validate_submission(contract, answer, previous)
    except protocol.IncompleteReview:
        trace.issue = SubmissionIssue.INCOMPLETE
        raise
    except protocol.ProtocolError as error:
        if trace.issue is None:
            trace.rejected(error)
        raise
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as exc:
        trace.issue = SubmissionIssue.STREAM
        raise protocol.ProtocolError('invalid Pi submission event stream') from exc
    if settled and answer is None and previous is None and isinstance(provider_error, str):
        raise ProviderError(provider_error)
    if not settled or answer is None:
        issue = SubmissionIssue.MISSING if previous is None else SubmissionIssue.MISSING_CORRECTION
        reject(issue if settled else SubmissionIssue.UNSETTLED, 'no settled factory_submit result')
    if previous is not None and progress:
        progress(f'corrected in session: {diagnostic}')
    return answer

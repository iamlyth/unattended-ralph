"""Pi interruption points: tool identity is message-local, decisions are sticky."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loop.submission import ReplayState, TOOL, replay_state
from submission_fixture import turn


def update(step, index=0, **fields):
    return {'type': 'message_update', 'assistantMessageEvent': {
        'type': step, 'contentIndex': index, **fields}}


def start(name='read', index=0, ident='a'):
    return update('toolcall_start', index, toolName=name, id=ident)


def block(name='read', ident='a'):
    return {'type': 'toolCall', 'id': ident, 'name': name, 'arguments': {}}


def final(*blocks):
    return {'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'toolUse',
                                               'content': list(blocks)}}


def state(*events):
    return replay_state(b''.join(json.dumps(e).encode() + b'\n' for e in events))


class InterruptedAudit(unittest.TestCase):
    def test_investigation_is_replayable_at_each_valid_argument_boundary(self):
        for name in ('read', 'grep', 'find', 'ls', 'bash'):
            events = [start(name), update('toolcall_delta', delta='{"path":"factory_submit'),
                      update('toolcall_end', toolCall=block(name)), final(block(name))]
            for n in range(1, len(events) + 1):
                with self.subTest(name=name, count=n):
                    self.assertIs(state(*events[:n]), ReplayState.INVESTIGATING)

    def test_interleaved_calls_and_index_reuse_after_final_message(self):
        pair = [start(), start('grep', 1, 'b'), update('toolcall_delta', 1, delta='x'),
                update('toolcall_delta', delta='y'), update('toolcall_end', 1, toolCall=block('grep', 'b')),
                update('toolcall_end', toolCall=block()), final(block(), block('grep', 'b'))]
        self.assertIs(state(*pair, start('ls', 0, 'c')), ReplayState.INVESTIGATING)
        self.assertIs(state(*pair, update('toolcall_delta', delta='old index')), ReplayState.TOOL)
        self.assertIs(state(*pair[:2], start(TOOL, 2, 'c')), ReplayState.SUBMITTING)

    def test_unknown_unfinished_tools_and_inconsistent_streams_are_not_investigation(self):
        end = update('toolcall_end', toolCall=block())
        for events in [[start('extension')], [start('factory_sub')], [start(ident='')],
                       [start(index=True)], [start(index=-1)], [start(), start()],
                       [start(), update('toolcall_delta', 1, delta='x')],
                       [start(), update('toolcall_delta', id='b', delta='x')],
                       [start(), update('toolcall_end', toolCall=block('grep'))],
                       [start(), end, update('toolcall_delta', delta='late')],
                       [start(), end, final(block('find'))], [start(), {'type':'turn_start'}],
                       [start(), final(block())], [start(), {'type':'agent_settled', 'aborted':False}],
                       [update('text_delta', delta='draft'), start(index=1)]]:
            with self.subTest(events=events):
                self.assertIsNot(state(*events), ReplayState.INVESTIGATING)
        self.assertIs(state(start('extension'), update('toolcall_end', toolCall=block('extension')),
                            final(block('extension'))), ReplayState.TOOL)

    def test_delayed_identity_requires_a_matching_final_turn_and_results(self):
        end = update('toolcall_end', toolCall=block())
        done = final(block())
        result = {'role': 'toolResult', 'toolName': 'read', 'toolCallId': 'a'}
        turn_end = {**done, 'type': 'turn_end', 'toolResults': [result]}
        for initial in (start(ident=''), start(name=''), update('toolcall_start')):
            events = [initial, update('toolcall_delta', delta='{}'), end, done,
                      {'type':'tool_execution_start', 'toolName':'read', 'toolCallId':'a'},
                      {'type':'message_end', 'message':result}]
            for n in range(1, len(events) + 1):
                self.assertIs(state(*events[:n]), ReplayState.UNRESOLVED)
            self.assertIs(state(*events, turn_end), ReplayState.INVESTIGATING)
            self.assertIs(state(*events, turn_end, start(TOOL)), ReplayState.SUBMITTING)
            premature = {'type':'tool_execution_start', 'toolName':'bash', 'toolCallId':'b'}
            self.assertIs(state(initial, end, premature, done, turn_end), ReplayState.TOOL)
            for event in [start(), {'type':'turn_start'}, {**turn_end, 'toolResults': []},
                          {**turn_end, 'toolResults': [{**result, 'role':'assistant'}]},
                          {**turn_end, 'toolResults': [{**result, 'toolCallId': 'b'}]},
                          {'type':'tool_execution_end','toolName':'read','toolCallId':'b'},
                          {'type':'message_end','message':{**result,'toolName':'bash'}},
                          {**final(block('grep')), 'type':'turn_end', 'toolResults':[{**result,'toolName':'grep'}]}]:
                self.assertIsNot(state(*events, event), ReplayState.INVESTIGATING)

    def test_delayed_metadata_cannot_rewrite_identity_or_hide_a_decision(self):
        initial = update('toolcall_start')
        for events, last in [([start('factory_sub')], block()), ([start('extension')], block()),
                             ([start(ident='')], block('grep')),
                             ([initial, update('toolcall_delta', toolName='bash', delta='')], block()),
                             ([initial, update('toolcall_delta', id='b', delta='')], block()),
                             ([initial, start(index=1)], block()), ([initial], block(ident='')),
                             ([initial], block('writer')), ([initial], block(TOOL))]:
            with self.subTest(events=events, last=last):
                observed = state(*events, update('toolcall_end', toolCall=last), final(last))
                self.assertNotIn(observed, (ReplayState.INVESTIGATING, ReplayState.UNRESOLVED))

    def test_completed_narration_must_match_the_final_investigation_message(self):
        text = [update('text_start'), update('text_delta', delta='Checking'),
                update('text_end', content='Checking')]
        read = [start(index=1), update('toolcall_end', 1, toolCall=block())]
        final_read = final({'type':'text', 'text':'Checking'}, block())
        self.assertIs(state(*text, *read, final_read), ReplayState.INVESTIGATING)
        self.assertIs(state(*text[:-1], *read, final_read), ReplayState.TEXT)
        self.assertIs(state(*text, final(block())), ReplayState.TEXT)
        self.assertIs(state(*text, final({'type':'text', 'text':'Changed'}, block())), ReplayState.TEXT)

    def test_investigation_never_resets_submission_or_correction(self):
        for event, expected in [(start(TOOL), ReplayState.SUBMITTING),
                                (turn({'complete':False}, error=True), ReplayState.CORRECTING),
                                (turn({'complete':True, 'findings':[]}), ReplayState.SUBMITTED)]:
            with self.subTest(expected=expected):
                self.assertIs(state(event, start(), final(block())), expected)
        self.assertIs(state(start(), update('toolcall_end', toolCall=block(TOOL))), ReplayState.SUBMITTING)
        self.assertIs(state(final(block(TOOL)), {'type':'agent_settled', 'aborted':True}), ReplayState.ABORTED)
        self.assertIs(replay_state(json.dumps(start()).encode() + b'\n{"type":'), ReplayState.TRUNCATED)

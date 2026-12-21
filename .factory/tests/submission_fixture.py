"""Synthetic Pi events for Python transport tests; pi_submission_smoke exercises Pi itself."""
import json
from pathlib import Path
import sys


def turn(arguments, *, error=False, ident='call1'):
    call = {'type': 'toolCall', 'name': 'factory_submit', 'id': ident, 'arguments': arguments}
    result = {'role': 'toolResult', 'toolName': 'factory_submit', 'toolCallId': ident,
              'isError': error, 'details': {} if error else {'answer': json.dumps(arguments)}}
    return {'type': 'turn_end', 'message': {'role': 'assistant', 'stopReason': 'toolUse', 'content': [call]},
            'toolResults': [result]}


def transcript(*turns):
    events = [{'type': 'session'}, *turns, {'type': 'agent_settled', 'aborted': False}]
    return ''.join(json.dumps(event) + '\n' for event in events)


def corrected(contract, invalid, valid):
    from loop import submission
    return submission.extract(transcript(turn(invalid, error=True), turn(valid, ident='call2')), contract)


def submit(answer, *, rejected=None):
    assert '--extension' in sys.argv and '--no-session' in sys.argv and '--no-approve' in sys.argv
    assert sys.argv[sys.argv.index('--mode') + 1] == 'json'
    params = json.loads(sys.argv[sys.argv.index('--factory-contract') + 1])
    assert params['attempts'] == 2
    assert set(params['schema']['required']) == set(answer)
    if params['contract']['kind'] != 'audit':
        assert sys.argv[sys.argv.index('--tools') + 1] == 'factory_submit'
        assert '--no-mcp' in sys.argv and '--no-builtin-tools' in sys.argv
    events = [turn(rejected, error=True)] if rejected is not None else []
    print(transcript(*events, turn(answer, ident='last')), end='')


HEADER = ('#!/usr/bin/env python3\nimport sys\nsys.path.insert(0, ' + repr(str(Path(__file__).parent.resolve()))
          + ')\nfrom submission_fixture import submit\n')

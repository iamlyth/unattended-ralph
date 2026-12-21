"""Run separately with the installed Pi dist/cli.js. Synthetic loopback SSE only."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from threading import Thread

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.factory'))
from loop import parallel, protocol, submission


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(request)
        index = len(self.server.requests)
        answer = self.server.answers[index - 1] if index <= len(self.server.answers) else 'unexpected'
        if type(answer) is int:
            self.send_response(answer)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"synthetic provider rejection"}}')
            return
        if isinstance(answer, str):
            delta, finish = {'content': answer}, 'stop'
        else:
            name = submission.TOOL
            if answer is None:
                name, answer = 'read', {'path': str(self.server.fixture)}
            call = {'index': 0, 'id': f'call_{index}', 'type': 'function',
                    'function': {'name': name, 'arguments': json.dumps(answer)}}
            delta, finish = {'tool_calls': [call]}, 'tool_calls'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        chunks = [({'role': 'assistant', **delta}, None), ({}, finish)]
        if self.server.delayed and answer != 'unexpected' and index == 1:
            # Separate SSE frames so Pi really emits a start before the
            # missing identity arrives, rather than coalescing the two.
            later = {'index': 0, 'function': {'arguments': call['function'].pop('arguments')}}
            if self.server.delayed == 'name':
                later['function']['name'] = call['function'].pop('name')
            else:
                later['id'] = call.pop('id')
            chunks.insert(1, ({'tool_calls': [later]}, None))
        for n, (chunk, reason) in enumerate(chunks):
            event = {'id': 'demo', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'offline',
                     'choices': [{'index': 0, 'delta': chunk, 'finish_reason': reason}]}
            self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')
            if len(chunks) == 3 and n == 0:
                self.wfile.flush()
                time.sleep(0.45)
        self.wfile.write(b'data: [DONE]\n\n')


def exercise(cli, contract, answers, expected, hint='', *, slots=(), delayed=None):
    with tempfile.TemporaryDirectory() as directory, HTTPServer(('127.0.0.1', 0), Model) as server:
        server.requests, server.answers = [], answers
        server.delayed = delayed
        home = Path(directory)
        # Exercise the actual relative extension and validator paths without
        # discovering configuration or context in the invoking project.
        project = home / 'fixture'
        (project / '.factory/loop').mkdir(parents=True)
        for path in (submission.EXTENSION, '.factory/loop/protocol.py'):
            shutil.copyfile(ROOT / path, project / path)
        server.fixture = project / 'sample.txt'
        server.fixture.write_text('Synthetic observation from investigation')
        provider = {'baseUrl': f'http://127.0.0.1:{server.server_port}/v1', 'api': 'openai-completions',
                    'apiKey': 'fixture-only', 'models': [{'id': 'offline'}]}
        (home / 'models.json').write_text(json.dumps({'providers': {'fixture': provider}}))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cmd = ['node', cli, '--offline', '--no-session', '--print', '--agent-dir', directory,
               '--no-extensions', '--no-skills', '--no-context-files', '--provider', 'fixture',
               '--model', 'offline', *submission.options(contract)]
        try:
            result = subprocess.run(cmd, input='Synthetic decision. Submit now.', cwd=project,
                                    env={'HOME': directory, 'PATH': os.environ['PATH']},
                                    text=True, capture_output=True, timeout=25)
        finally:
            server.shutdown()
            thread.join()
        if type(answers[-1]) is int:
            assert result.returncode in (0, 1) and len(server.requests) == len(answers)
            errors = [result.stderr]
            if not submission.replay_safe(result.stdout.encode(), errors):
                raise AssertionError([json.loads(line)['type'] for line in result.stdout.splitlines()])
            if not result.returncode:
                try:
                    submission.extract(result.stdout, contract)
                except submission.ProviderError as exc:
                    errors.append(str(exc))
                else:
                    raise AssertionError('provider failure not recognized')
            category = parallel._failure_kind(1, '\n'.join(errors))
            assert category is expected, category
            print(contract['kind'], len(answers), 'turn(s):', category.value)
            return
        if result.returncode or len(server.requests) != len(answers):
            raise AssertionError((result.returncode, len(server.requests), result.stderr[:600], result.stdout[-600:]))
        if answers[0] is None:
            # Replay every interruption point from a real Pi read → submission
            # → correction. Completing a failed process is never approval.
            prefix = bytearray()
            saw_read = saw_submit = saw_delayed = False
            waiting_for_result = False
            for line in result.stdout.splitlines(keepends=True):
                event = json.loads(line)
                update = event.get('assistantMessageEvent', {})
                if update.get('type') == 'toolcall_start':
                    saw_submit |= update.get('toolName') == submission.TOOL
                    if not saw_submit and (not update.get('id') or not update.get('toolName')):
                        saw_delayed = waiting_for_result = True
                if event['type'] == 'turn_end' and not saw_submit:
                    saw_read = event['toolResults'][0]['toolName'] == 'read'
                    waiting_for_result = False
                prefix.extend(line.encode())
                state = submission.replay_state(bytes(prefix))
                if waiting_for_result:
                    assert state is submission.ReplayState.UNRESOLVED, (event['type'], state)
                else:
                    assert (state is submission.ReplayState.INVESTIGATING) == (not saw_submit), (event['type'], state)
            assert saw_read and saw_submit and saw_delayed == bool(delayed)
        tools = [t['function']['name'] for t in server.requests[0]['tools']]
        assert submission.TOOL in tools and (contract['kind'] == 'audit' or tools == [submission.TOOL]), tools
        if len(answers) > 1:
            # One fresh process, one retained context, no further investigation tools.
            final = server.requests[-1]
            assert [t['function']['name'] for t in final['tools']] == [submission.TOOL]
            if slots:
                params = final['tools'][0]['function']['parameters']
                assert set(params['required']) == set(params['properties']) == set(slots), params
                assert params['additionalProperties'] is False
                assert 'do not resend' in json.dumps(final['messages'])
                initial = next(t['function'] for t in server.requests[0]['tools'] if t['function']['name'] == submission.TOOL)
                fields = initial['parameters']['properties']['findings']['items']['properties']
                for slot, definition in params['properties'].items():
                    if slot.startswith('finding_'):
                        field = slot.split('_')[-1]
                        assert definition == fields[field]
                        if field in ('path', 'problem'):
                            assert definition.get('pattern') and definition.get('minLength') == 1
            assert 'Synthetic decision' in json.dumps(final['messages'])
            if answers[0] is None:
                assert 'Synthetic observation from investigation' in json.dumps(final['messages'])
                assert 'read' in tools
            if not isinstance(answers[0], str):
                assert any(m.get('role') == 'tool' and m.get('tool_call_id') == 'call_1'
                           for m in final['messages'])
        if hint:
            assert hint in json.dumps(server.requests[-1]['messages']), server.requests[-1]['messages'][-1]
        try:
            actual = json.loads(submission.extract(result.stdout, contract))
        except (protocol.IncompleteReview, protocol.ProtocolError):
            if expected is not None:
                print(result.stdout[-1200:], result.stderr[:500], file=sys.stderr)
                raise
            actual = None
        assert actual == expected, actual
        print(contract['kind'], len(answers), 'turn(s):', 'rejected' if actual is None else 'accepted')


if __name__ == '__main__':
    cli = str(Path(sys.argv[1]).resolve(strict=True))
    audit = {'kind': 'audit'}
    exercise(cli, audit, [None, 401], parallel.AuditFailure.AUTH)
    exercise(cli, audit, [None, 400], parallel.AuditFailure.EXIT_ONE)
    finding = {'severity': 'BLOCKER', 'path': 'src/example.py:2', 'problem': 'Drops two rows'}
    good = {'complete': True, 'findings': [finding]}
    bad = {'complete': True, 'findings': [{**finding, 'path': '../outside'}]}
    patch = {'finding_1_path': finding['path']}
    exercise(cli, audit, [None, bad, patch], good, 'invalid relative path', slots=patch)
    for delay in ('id', 'name'):
        exercise(cli, audit, [None, bad, patch], good, 'invalid relative path', slots=patch, delayed=delay)
    exercise(cli, audit, [bad, patch], good, 'invalid relative path', slots=patch)
    exercise(cli, audit, [json.dumps(bad), patch], good, 'invalid relative path', slots=patch)
    mixed = {'complete': True, 'findings': [finding, {'severity': 'INFO', 'path': '../a'},
                                          {**finding, 'severity': 'invalid'}]}
    changes = {'finding_2_path': 'doc', 'finding_2_problem': 'Unclear docs', 'finding_3_severity': 'WARN'}
    expected = {'complete': True, 'findings': [finding, {'severity': 'INFO', 'path': 'doc',
                'problem': 'Unclear docs'}, {**finding, 'severity': 'WARN'}]}
    exercise(cli, audit, [mixed, changes], expected, 'finding_3_severity', slots=changes)
    missing = {'findings': [finding]}
    exercise(cli, audit, [missing, {'complete': True}], good, slots=['complete'])
    exercise(cli, audit, [missing, {'complete': False}], None, slots=['complete'])
    exercise(cli, audit, [bad, good], None, slots=patch)
    exercise(cli, audit, [bad, {**patch, 'finding_1_severity': 'WARN'}], None, slots=patch)
    exercise(cli, audit, [bad, {'finding_1_path': '../still-invalid'}], None, slots=patch)
    exercise(cli, audit, [bad, bad], None)
    ambiguous = {'complete': True, 'findings': finding}
    exercise(cli, audit, [ambiguous], None)
    exercise(cli, audit, [json.dumps(ambiguous)], None)
    exercise(cli, audit, [{'complete': True, 'findings': [[finding]]}], None)
    exercise(cli, audit, [{'complete': False, 'findings': []}], None)
    exercise(cli, audit, [{'complete': False, 'confidence': 0.5}], None)
    exercise(cli, audit, [{**good, 'confidence': 0.5}, {'complete': True, 'findings': []}], None)
    exercise(cli, audit, [bad, {'complete': True, 'findings': []}], None)
    exercise(cli, audit, ['plain response', good], good, 'Use factory_submit')
    exercise(cli, audit, ['plain response', 'still plain'], None)
    exercise(cli, audit, [json.dumps({'complete': False, 'findings': []})], None)
    exercise(cli, audit, [bad, {'complete': True, 'findings': [{**finding, 'severity': 'WARN'}]}], None)
    exercise(cli, audit, [{**good, 'extra': 'bad'}, good], good, 'expected exactly')
    exercise(cli, {'kind': 'ranking', 'available': ['approach-a']}, [{'ranking': ['approach-a']}],
             {'ranking': ['approach-a']})
    exercise(cli, {'kind': 'assessment', 'limit': 8}, [{'assessment': 'too long!'}, {'assessment': 'tests'}],
             {'assessment': 'tests'}, 'compress')
    groups = {'groups': [{'strategy': 'ISOLATE', 'objectives': [1]}]}
    exercise(cli, {'kind': 'groups', 'count': 1, 'strategies': ['ISOLATE']},
             [{'groups': [{'strategy': 'ISOLATE', 'objectives': [True]}]}, groups], groups, 'integer')

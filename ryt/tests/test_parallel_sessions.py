"""Sessions of one review that run side by side read their own input and share out the time (RepairYourTech issue 4850)."""
import asyncio
import copy
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ryt.backend import ReviewBackend, sandbox_command
from ryt.common import load_json, sha256
from test_opencode import Stream, review
import test_sessions

PINNED = os.environ.get('RYT_OPENCODE_BIN')


def lane(backend):
    """What a caller hands each session it runs beside others: the same review, its own evidence and provider pool."""
    own = copy.copy(backend)
    own.evidence = {**backend.evidence, 'mirrobot_sessions': []}
    own.__dict__.pop('provider_pool', None)
    return own


class ParallelSessionContract(unittest.TestCase):
    def test_two_sessions_at_once_each_read_their_own_diff_over_the_same_snapshots(self):
        both_running = threading.Barrier(2, timeout=10)
        seen = {}

        def execute(binary, data, session, key, count, policy, seconds, *, snapshots, **_):
            both_running.wait()  # neither can finish, or read, before the other has written its input
            diffs = load_json((data / 'diffs.json').read_text())
            [(path, diff)] = diffs.items()
            seen[path] = (snapshots, load_json((data / 'context.json').read_text())['required_files'])
            self.assertTrue((data / 'head').is_dir() and (data / 'base').is_dir(), 'the mount points exist')
            return ({'review': {'path': path},
                     'coverage': {path: {'sha256': sha256(diff), 'lines': 1, 'delivered_lines': 1}}},
                    {'provider_requests': [{}], 'tool_events': []})

        with tempfile.TemporaryDirectory() as temp:
            backend = test_sessions.FailedSessionContract().backend(Path(temp))
            backend.chunks = [[('a.ts', 'first\n')], [('b.ts', 'second\n')]]
            lanes = [lane(backend) for _ in backend.chunks]

            async def run():
                return await asyncio.gather(*(own.predict(i, c) for i, (own, c) in enumerate(zip(lanes, backend.chunks))))

            with patch.dict(os.environ, {'OPENAI_KEY': 'SYNTHETIC-CREDENTIAL'}), \
                    patch('ryt.backend.execute_agent', side_effect=execute):
                answers = asyncio.run(run())
            self.assertEqual([json.loads(a)['review']['path'] for a in answers], ['a.ts', 'b.ts'])
            self.assertEqual(seen, {'a.ts': (backend.data, ['a.ts']), 'b.ts': (backend.data, ['b.ts'])})
            self.assertEqual([own.evidence['mirrobot_sessions'][0]['chunk_index'] for own in lanes], [1, 2])
            self.assertEqual(list(backend.data.iterdir()), [], 'nothing is written beside the snapshots')

    def test_lanes_share_out_the_time_that_is_left(self):
        granted = {}

        def execute(binary, data, session, key, count, policy, seconds, **_):
            granted[len(granted)] = seconds
            raise ValueError('synthetic end')

        with tempfile.TemporaryDirectory() as temp:
            backend = test_sessions.FailedSessionContract().backend(Path(temp))
            backend.chunks = [[(f'{i}.ts', 'diff\n')] for i in range(7)]
            backend.deadline = time.monotonic() + 2100
            for index, lanes in ((0, 1), (1, 3), (6, 3)):
                backend.lanes = lanes
                with patch('ryt.backend.execute_agent', side_effect=execute), self.assertRaises(ValueError):
                    asyncio.run(backend.predict(index, backend.chunks[index]))
        # Seven in turn get a seventh each; of six left by three, two rounds; the last one has all of it, up to the cap.
        for actual, expected in zip(granted.values(), (300, 1050, 1800), strict=True):
            self.assertAlmostEqual(actual, expected, delta=3)

    def test_one_session_at_a_time_is_the_default(self):
        self.assertEqual(ReviewBackend.lanes, 1)

    def test_the_sandbox_sees_the_snapshots_read_only_and_after_the_input_they_are_mounted_in(self):
        paths = [Path('/tmp') / name for name in ('opencode', 'input', 'work', 'out', 'bridge/provider.sock')]
        command = ' '.join(sandbox_command(*paths, snapshots=Path('/tmp/shared')))
        order = [command.index(part) for part in ('--ro-bind /tmp/input /data ', '--ro-bind /tmp/shared/head /data/head ',
                                                  '--ro-bind /tmp/shared/base /data/base ', ' -- ')]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('/data/head', ' '.join(sandbox_command(*paths)))


@unittest.skipUnless(PINNED, 'explicit pinned binary required')
class ParallelEngineIntegration(unittest.TestCase):
    def test_three_real_engines_at_once_deliver_and_submit_only_their_own_files(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(prefix='ryt-parallel-') as temp:
            root = Path(temp)
            backend = test_sessions.FailedSessionContract().backend(root)
            for revision in ('head', 'base'):
                (backend.data / revision).mkdir()
                (backend.data / revision / 'policy.mjs').write_text('export const role = "admin";\n')
            backend.binary = Path(PINNED)
            backend.inventory = {'files': {'policy.mjs': {}}, 'unavailable': []}
            backend.reviewer.token_handler = SimpleNamespace(count_tokens=lambda text: len(text) // 4)
            backend.chunks = [[(f'file-{i}.py', f'+line of {i}\n' * 5)] for i in range(3)]
            backend.lanes = 3
            turns, together, lock = {}, threading.Barrier(3, timeout=60), threading.Lock()

            def response(request, timeout):
                payload = load_json(request.data)
                text = '\n'.join(m['content'] for m in payload['messages']
                                 if m['role'] == 'user' and isinstance(m.get('content'), str))
                match = re.search(r'RYT_REVIEW_PACKET_BEGIN_([a-f0-9]+)\n(.*?)\nRYT_REVIEW_PACKET_END_\1', text, re.S)
                nonce, [path] = match[1], list(load_json(match[2])['diffs'])
                with lock:
                    turn = turns[nonce] = turns.get(nonce, -1) + 1
                if turn == 0:
                    together.wait()  # all three engines have a request open at this moment
                call = [('ryt_read_file', {'path': 'policy.mjs'}),
                        ('ryt_read_diff', {'path': path}),
                        ('ryt_submit_review', {'files': [{'path': path, 'analysis': f'Checked the full diff of {path} against its '
                            'shared policy contract; the role constant and its reader still agree.'}],
                            'review': review()['review']})]
                name, args = call[turn] if turn < len(call) else (None, None)
                delta = {'role': 'assistant', 'content': 'Done.'} if name is None else {
                    'role': 'assistant', 'tool_calls': [{'index': 0, 'id': nonce + str(turn), 'type': 'function',
                                                         'function': {'name': name, 'arguments': json.dumps(args)}}]}
                lines = ['data: ' + json.dumps({'id': 'test', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'glm-5.3-flash',
                                                'choices': [choice]}) + '\n\n'
                         for choice in ({'index': 0, 'delta': delta, 'finish_reason': None},
                                        {'index': 0, 'delta': {}, 'finish_reason': 'stop' if name is None else 'tool_calls'})]
                lines.append('data: ' + json.dumps({'choices': [], 'usage': {
                    'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150}}) + '\n\n')
                return Stream((''.join(lines) + 'data: [DONE]\n\n').encode())

            lanes = [lane(backend) for _ in backend.chunks]

            async def run():
                await asyncio.gather(*(own.predict(i, c) for i, (own, c) in enumerate(zip(lanes, backend.chunks))))

            with patch.dict(os.environ, {'OPENAI_KEY': 'SYNTHETIC-CREDENTIAL'}), \
                    patch('ryt.bridge.open_provider', side_effect=response):
                asyncio.run(run())
            for index, own in enumerate(lanes):
                [session] = own.evidence['mirrobot_sessions']
                self.assertEqual(session['chunk_index'], index + 1)
                self.assertEqual(list(session['delivery']), [f'file-{index}.py'])
                self.assertEqual([e['status'] for e in session['tool_events']], ['success'] * 3)


if __name__ == '__main__':
    unittest.main()

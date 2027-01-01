"""Provider-independent reserves; real engine transport uses synthetic responses."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ryt.bridge import ProviderBridge
from ryt.backend import execute_agent
from ryt.tool_server import RepositoryTools
from test_assurance import fixture, review
from test_opencode import Stream


class FinalizationContracts(unittest.TestCase):
    def test_the_reading_tools_close_after_a_warning(self):
        # RYT issue 5186: they used to close at 63488 tokens without one, and GLM asked for its next file through the
        # submission. Now it hears of it from 56000 on, and they close at 72000. The budget is the same.
        for tokens, warned, finalizing in [(55999, False, False), (56000, True, False), (71999, True, False),
                                           (72000, False, True), (88194, False, True), (97280, False, True)]:
            with self.subTest(tokens=tokens), ProviderBridge('synthetic', lambda text: tokens) as bridge:
                payload = {'model': 'glm-5.3-flash', 'stream': True,
                    'messages': [{'role': 'user', 'content': 'complete immutable assigned diffs'},
                        {'role': 'assistant', 'content': 'Prior supported finding must be retained.'}],
                    'tools': [{'type': 'function', 'function': {'name': name}}
                        for name in ('ryt_read_file', 'ryt_submit_review')]}
                messages = copy.deepcopy(payload['messages'])
                record = bridge.validate(payload)
                notice = payload['messages'][-1]['content']
                self.assertEqual(record['finalization_only'], finalizing)
                self.assertEqual(payload['messages'][:-1], messages)
                self.assertEqual(payload['max_tokens'], 32768)
                self.assertEqual(record['remaining_input_tokens'], 97280 - tokens)
                self.assertEqual('WRAP UP' in notice, warned)
                self.assertEqual('FINALIZATION PHASE' in notice, finalizing)
                if warned:
                    self.assertIn(f'in about {72000 - tokens} more input tokens', notice)
                self.assertEqual(len(payload['tools']), 2)
                self.assertNotIn('tool_choice', payload)
                if finalizing:
                    self.assertIn('never invent a clean result', notice)
                    self.assertIn('cannot read a file', notice)
                    bridge.count_tokens = lambda text: 100
                    self.assertTrue(bridge.validate(payload)['finalization_only'])

    def test_the_last_calls_are_announced_too(self):
        with ProviderBridge('synthetic', lambda text: 100, max_calls=14) as bridge:
            payload = {'model': 'glm-5.3-flash', 'stream': True, 'messages': [],
                'tools': [{'type': 'function', 'function': {'name': 'ryt_submit_review'}}]}
            seen = []
            for _ in range(7):
                sent = copy.deepcopy(payload)
                record = bridge.validate(sent)
                seen.append('closed' if record['finalization_only'] else
                            'warned' if 'WRAP UP' in sent['messages'][-1]['content'] else 'open')
            self.assertEqual(seen, ['open', 'warned', 'warned', 'warned', 'warned', 'closed', 'closed'])

    def test_glm_reserves_calls_and_still_enforces_hard_limits(self):
        with ProviderBridge('synthetic', lambda text: 100, max_calls=9) as bridge:
            payload = {'model': 'glm-5.3-flash', 'stream': True, 'messages': [],
                'tools': [{'type': 'function', 'function': {'name': 'ryt_submit_review'}}]}
            self.assertTrue(bridge.validate(copy.deepcopy(payload))['finalization_only'])
            for _ in range(8):
                bridge.validate(copy.deepcopy(payload))
            with self.assertRaisesRegex(ValueError, 'call_limit'):
                bridge.validate(copy.deepcopy(payload))
        with ProviderBridge('synthetic', lambda text: 97281) as bridge:
            with self.assertRaisesRegex(ValueError, 'context_limit'):
                bridge.validate(copy.deepcopy(payload))

    def conversation(self, calls):
        tools = [{'type': 'function', 'function': {'name': name}} for name in ('ryt_read_file', 'ryt_submit_review')]
        messages = [{'role': 'system', 'content': 'policy'}, {'role': 'user', 'content': 'assigned diffs'}]
        for call in range(calls):
            yield {'model': 'glm-5.3-flash', 'stream': True, 'messages': copy.deepcopy(messages),
                'tools': copy.deepcopy(tools), 'tool_choice': 'auto'}
            messages += [{'role': 'assistant', 'content': f'read {call}'}, {'role': 'tool', 'content': f'file {call}'}]

    def test_each_request_starts_with_the_whole_one_before_it(self):
        # RYT issue 5338: the provider reuses only what is the same from the start on, the tools included.
        with tempfile.TemporaryDirectory() as temp, ProviderBridge('synthetic', len, max_calls=14,
                closing_path=Path(temp) / 'closing') as bridge:
            sent, closed = [], []
            for payload in self.conversation(14):
                record = bridge.validate(payload)
                closed.append(record['finalization_only'])
                self.assertEqual((Path(temp) / 'closing').exists(), closed[-1])
                sent.append(payload)
            self.assertEqual(closed, [False] * 5 + [True] * 9)
            for before, after in zip(sent, sent[1:]):
                self.assertEqual((after['tools'], after['tool_choice']), (before['tools'], 'auto'))
                self.assertEqual(after['messages'][:len(before['messages'])], before['messages'])
                self.assertEqual(len(after['messages']), len(before['messages']) + 3)
            notices = [m['content'] for m in sent[-1]['messages'] if 'RYT SESSION CONTEXT' in m['content']]
            self.assertEqual(len(notices), 14)
            self.assertIn('at most 0 provider requests remain', notices[-1])
            self.assertEqual(['Never invent a clean result' in notice for notice in notices], [True] + [False] * 13)

    def test_the_tool_server_refuses_reading_once_the_bridge_closed_it(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = RepositoryTools(fixture(Path(temp)), Path(temp) / 'out')
            self.assertIn('admin', tools.call('read_file', {'path': 'policy.mjs'})['text'])
            for offset in (0, 240):
                tools.call('read_diff', {'path': 'auth.mjs', 'offset': offset})
            (Path(temp) / 'out' / 'closing').touch()
            for name, arguments in [('read_file', {'path': 'policy.mjs'}), ('read_diff', {'path': 'auth.mjs'}),
                                    ('search', {'query': 'admin'}), ('review_context', {})]:
                with self.assertRaisesRegex(ValueError, 'reading tools are closed'):
                    tools.call(name, arguments)
            self.assertFalse(tools.fatal)
            self.assertTrue(tools.call('submit_review', review())['accepted'])
            # Nothing but its stop ends the session, and no tool opens again until then.
            for name, arguments in [('read_file', {'path': 'policy.mjs'}), ('submit_review', review())]:
                with self.assertRaisesRegex(ValueError, 'already finalized'):
                    tools.call(name, arguments)

    def test_a_notice_returns_only_to_the_conversation_it_stood_in(self):
        with ProviderBridge('synthetic', len) as bridge:
            first, second = self.conversation(2)
            bridge.validate(first)
            second['messages'][1]['content'] = 'another conversation'
            bridge.validate(second)
            self.assertEqual(sum('RYT SESSION CONTEXT' in m['content'] for m in second['messages']), 1)
            self.assertIn('Never invent a clean result', second['messages'][-1]['content'])


@unittest.skipUnless(os.environ.get('RYT_OPENCODE_BIN'), 'explicit pinned binary required')
class GlmFinalizationIntegration(unittest.TestCase):
    def test_glm_submits_findings_then_receives_acknowledgment_with_investigation_closed(self):
        with tempfile.TemporaryDirectory(prefix='ryt-glm-finalization-') as temp:
            root = Path(temp)
            data = fixture(root)
            session = root / 'session'
            session.mkdir()
            requests = []
            # The second read comes after the reading tools closed: it is refused, and the review goes on.
            actions = [('ryt_read_file', {'path': 'policy.mjs'}), ('ryt_read_file', {'path': 'auth.mjs'}),
                       ('ryt_submit_review', review())]

            def response(request, timeout):
                payload = json.loads(request.data)
                requests.append(payload)
                self.assertEqual(payload['model'], 'glm-5.3-flash')
                self.assertEqual(payload['reasoning_effort'], 'max')
                index = len(requests) - 1
                if index < len(actions):
                    name, arguments = actions[index]
                    delta = {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': f'call-{index}',
                        'type': 'function', 'function': {'name': name, 'arguments': json.dumps(arguments)}}]}
                    finish = 'tool_calls'
                else:
                    delta = {'role': 'assistant', 'content': 'Review submitted.'}
                    finish = 'stop'
                choices = [{'index': 0, 'delta': delta, 'finish_reason': None},
                    {'index': 0, 'delta': {}, 'finish_reason': finish}]
                return Stream((''.join('data: ' + json.dumps({'model': payload['model'],
                    'choices': [choice]}) + '\n\n' for choice in choices) + 'data: [DONE]\n\n').encode())

            with patch('ryt.bridge.open_provider', side_effect=response):
                result, evidence = execute_agent(Path(os.environ['RYT_OPENCODE_BIN']), data, session,
                    'SYNTHETIC', lambda text: len(text) // 4, timeout_seconds=30, max_calls=10)
            self.assertEqual(len(requests), 4)
            self.assertEqual([(event['tool'], event['status']) for event in evidence['tool_events']],
                [('read_file', 'success'), ('read_file', 'failed'), ('submit_review', 'success')])
            self.assertIn('reading tools are closed', json.dumps(requests[2]['messages']))
            self.assertEqual(set(result['coverage']), {'auth.mjs'})
            self.assertEqual(result['review'], review()['review'])
            self.assertEqual([r['finalization_only'] for r in evidence['provider_requests']], [False, True, True, True])
            self.assertIn('ryt_read_file', [t['function']['name'] for t in requests[0]['tools']])
            # The tools stand in front of the conversation: one list for the whole session, or the provider reads it all anew.
            self.assertEqual(requests[1]['tools'], requests[0]['tools'])
            for before, after in zip(requests, requests[1:]):
                self.assertEqual(after['messages'][:len(before['messages'])], before['messages'])
            self.assertEqual(requests[3]['tools'], requests[0]['tools'])
            self.assertEqual([request['tool_choice'] for request in requests], ['auto'] * 4)
            self.assertTrue(any(m['role'] == 'tool' for m in requests[3]['messages']))

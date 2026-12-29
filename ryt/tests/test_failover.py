"""Fresh-session, complete-input and aggregate-budget failover tests."""
import json
from pathlib import Path
import tempfile
import unittest

from ryt.common import write_json
from ryt.failover import execute_with_pool
from ryt.providers import ProviderPool, Route, routes


def two_glm_keys():
    # Deployment configures one GLM route. The pool stays generic, so its cross-attempt budget
    # and fresh-session invariants are still proven with two keys on the same fixed profile.
    return ProviderPool([Route('zai-01', 'zai', 'glm'), Route('zai-02', 'zai', 'glm-reserve')])


class FailoverExecution(unittest.TestCase):
    def test_glm_availability_failure_restarts_on_baidu_and_keeps_primary_preferred(self):
        pool = ProviderPool(routes({'OPENAI_KEY': 'glm', 'OPENROUTER_KEY': 'router'}))
        calls = []
        def execute(binary, data, session, key, count_tokens, policy, timeout_seconds, **options):
            calls.append((session, key, options))
            if key == 'glm':
                write_json(session / 'progress.json', {'failure_code': 'HTTP_429',
                    'provider_requests': [{'model': 'glm-5.3-flash'}], 'tool_events': [{}]})
                raise ValueError('provider unavailable')
            return {'complete': True}, {'provider_requests': [{'model': 'deepseek/deepseek-v4.1-flash-1214'}],
                'tool_events': [{}]}
        with tempfile.TemporaryDirectory() as temp:
            result, telemetry = execute_with_pool(execute, None, None, Path(temp), pool, len, '', 60)
        self.assertTrue(result['complete'])
        self.assertNotEqual(calls[0][0], calls[1][0])
        self.assertEqual(calls[0][2]['profile_id'], 'zai')
        self.assertEqual(calls[1][2]['profile_id'], 'openrouter-baidu')
        self.assertEqual(calls[1][2]['max_calls'], 63)
        self.assertEqual(telemetry['route'], 'openrouter-baidu-01')
        self.assertEqual([a['status'] for a in telemetry['attempts']], ['failed', 'complete'])
        self.assertEqual(pool.next().alias, 'zai-01')

    def test_unrecognized_progress_code_cannot_leak_as_a_diagnostic(self):
        pool = ProviderPool(routes({'OPENAI_KEY': 'glm'}))
        def execute(binary, data, session, *args, **kwargs):
            write_json(session / 'progress.json', {'failure_code': 'PRIVATE-PROVIDER-MESSAGE'})
            raise ValueError('private exception')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(ValueError):
                execute_with_pool(execute, None, None, root, pool, len, '', 60)
            progress = json.loads((root / 'progress.json').read_text())
        self.assertEqual(progress['failure_code'], 'non_retryable_session_failure')
        self.assertNotIn('PRIVATE', json.dumps(progress))

    def test_terminal_failure_preserves_specific_diagnostic_and_tool_validation(self):
        pool = ProviderPool(routes({'OPENAI_KEY': 'glm'}))
        tool = {'tool': 'submit_review', 'status': 'failed',
                'validation': {'code': 'finding_line_invalid',
                               'field': 'review.key_issues_to_review[0].end_line'}}
        def execute(binary, data, session, *args, **kwargs):
            write_json(session / 'progress.json', {'failure_code': 'finish_length',
                'provider_requests': [{'finish_reasons': ['length']}], 'tool_events': [tool]})
            raise ValueError('private provider text must never be copied')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(ValueError):
                execute_with_pool(execute, None, None, root, pool, len, '', 60)
            progress = json.loads((root / 'progress.json').read_text())
        self.assertEqual(progress['failure_code'], 'finish_length')
        self.assertEqual(progress['attempts'][0]['failure_code'], 'finish_length')
        self.assertFalse(progress['attempts'][0]['retryable'])
        self.assertEqual(progress['tool_events'], [tool])
        self.assertNotIn('private provider text', json.dumps(progress))

    def test_rate_limit_restarts_in_fresh_session_with_same_snapshot_and_remaining_budget(self):
        pool = two_glm_keys()
        calls = []
        def execute(binary, data, session, key, count_tokens, policy, timeout_seconds, **options):
            calls.append((session, key, options))
            self.assertEqual(data, Path('/same-snapshot'))
            self.assertEqual(policy, 'trusted-policy')
            if key == 'glm':
                write_json(session / 'progress.json', {'failure_code': 'HTTP_429',
                    'provider_requests': [{'model': 'glm-5.3-flash'}], 'tool_events': [{}]})
                raise ValueError('arbitrary text must not enter evidence')
            return {'complete': True}, {'provider_requests': [{'model': 'glm-5.3-flash'}], 'tool_events': [{}]}
        with tempfile.TemporaryDirectory() as temp:
            result, telemetry = execute_with_pool(execute, Path('/binary'), Path('/same-snapshot'),
                Path(temp), pool, len, 'trusted-policy', 60)
        self.assertTrue(result['complete'])
        self.assertNotEqual(calls[0][0], calls[1][0])
        self.assertEqual(calls[0][2], {'profile_id': 'zai', 'max_calls': 64, 'max_tools': 384})
        self.assertEqual(calls[1][2], {'profile_id': 'zai', 'max_calls': 63, 'max_tools': 383})
        self.assertEqual(telemetry['route'], 'zai-02')
        self.assertEqual([a['status'] for a in telemetry['attempts']], ['failed', 'complete'])
        self.assertNotIn('arbitrary', json.dumps(telemetry))
        # A rate limit is not an outage: the next chunk starts on the primary key again (issue 2710).
        self.assertEqual(pool.next().alias, 'zai-01')
        self.assertEqual(telemetry['pool_tool_count'], 2)

    def test_assurance_failure_is_not_hidden_by_trying_another_model(self):
        pool = ProviderPool(routes({'OPENAI_KEY': 'glm'}))
        seen = []
        def execute(binary, data, session, *args, **kwargs):
            seen.append(session)
            write_json(session / 'progress.json', {'failure_code': 'finish_length', 'provider_requests': [{}]})
            raise ValueError('truncated response')
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(ValueError):
            execute_with_pool(execute, None, None, Path(temp), pool, len, '', 60)
        self.assertEqual(len(seen), 1)

    def test_full_call_budget_cannot_be_reset_by_changing_credentials(self):
        pool = two_glm_keys()
        seen = []
        def execute(binary, data, session, *args, **kwargs):
            seen.append(session)
            write_json(session / 'progress.json', {'failure_code': 'HTTP_429', 'provider_requests': [{}] * 64})
            raise ValueError('unavailable')
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(ValueError, 'budget'):
            execute_with_pool(execute, None, None, Path(temp), pool, len, '', 60)
        self.assertEqual(len(seen), 1)

    def test_full_tool_budget_cannot_be_reset_by_changing_credentials(self):
        pool = two_glm_keys()
        seen = []
        def execute(binary, data, session, *args, **kwargs):
            seen.append(session)
            write_json(session / 'progress.json', {'failure_code': 'HTTP_429',
                'provider_requests': [{}], 'tool_events': [{}] * 384})
            raise ValueError('unavailable')
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(ValueError, 'budget'):
            execute_with_pool(execute, None, None, Path(temp), pool, len, '', 60)
        self.assertEqual(len(seen), 1)


if __name__ == '__main__':
    unittest.main()

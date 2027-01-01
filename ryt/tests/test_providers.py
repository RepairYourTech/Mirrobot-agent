"""Provider profile and bounded credential-failover contracts."""
import json
import unittest
import urllib.request

from ryt.bridge import ProviderBridge
from ryt.providers import profile, routes, ProviderPool, Route


class ProviderContracts(unittest.TestCase):
    def test_review_model_pin_is_one_value_across_profile_lock_and_agent_config(self):
        from ryt import backend
        selected = profile('zai')
        self.assertEqual(selected.model, 'glm-5.3-flash')
        self.assertEqual(backend.LOCK['model'], 'openai/glm-5.3-flash')
        self.assertEqual(backend.MODEL, 'openai/glm-5.3-flash')
        config = backend.agent_config('http://127.0.0.1:1', 'synthetic')
        self.assertEqual(config['model'], 'openai/glm-5.3-flash')
        self.assertEqual(list(config['provider']['openai']['models']), ['glm-5.3-flash'])
        self.assertEqual(selected.reasoning_effort, 'max')
        self.assertTrue(selected.thinking_enabled)

    def test_glm_reserves_context_for_submission_without_dropping_input(self):
        import copy
        def payload():
            return {'model': 'glm-5.3-flash', 'stream': True,
                'messages': [{'role': 'user', 'content': 'complete immutable review packet'}],
                'tools': [{'type': 'function', 'function': {'name': name}} for name in
                          ('ryt_read_file', 'ryt_search', 'ryt_submit_review')]}
        with ProviderBridge('synthetic', lambda text: 40000) as bridge:
            initial = payload()
            bridge.validate(initial)
            self.assertEqual(len(initial['tools']), 3)
            bridge.count_tokens = lambda text: 72000
            full = payload()
            messages = copy.deepcopy(full['messages'])
            bridge.validate(full)
            self.assertEqual(full['tools'], initial['tools'])
            self.assertEqual(full['tool_choice'], {'type': 'function', 'function': {'name': 'ryt_submit_review'}})
            self.assertEqual([m for m in full['messages'] if m['role'] != 'system'], messages)
            self.assertIn('FINALIZATION', full['messages'][-1]['content'])
            # A smaller subsequent packet must not reopen investigation after finalization.
            bridge.count_tokens = lambda text: 40000
            final = payload()
            bridge.validate(final)
            self.assertEqual(final['tools'], initial['tools'])
            self.assertIn('FINALIZATION', final['messages'][-1]['content'])
            self.assertEqual(final['tool_choice'], full['tool_choice'])

    def test_glm_uses_remaining_call_allocation_to_reserve_submission_turns(self):
        with ProviderBridge('synthetic', lambda text: 100, max_calls=9) as bridge:
            payload = {'model': 'glm-5.3-flash', 'stream': True, 'messages': [],
                'tools': [{'type': 'function', 'function': {'name': name}} for name in
                          ('ryt_read_file', 'ryt_submit_review')]}
            bridge.validate(payload)
            self.assertEqual(payload['tool_choice'], {'type': 'function', 'function': {'name': 'ryt_submit_review'}})
            self.assertIn('8 provider requests remain', payload['messages'][-1]['content'])

    def test_only_the_pinned_glm_and_baidu_routes_are_admitted(self):
        for name in ['https://attacker.invalid', 'bai-qwen']:
            with self.assertRaises(ValueError):
                profile(name)
        configured = routes({'OPENAI_KEY': 'glm-secret', 'PR_REVIEW_BAI_01': 'bai-secret',
            'OPENROUTER_KEY': 'router-secret', 'OPENAI_API_BASE': 'https://attacker.invalid'})
        self.assertEqual([(route.alias, route.profile) for route in configured],
            [('zai-01', 'zai'), ('openrouter-baidu-01', 'openrouter-baidu')])
        self.assertNotIn('secret', repr(configured))
        with self.assertRaises(ValueError):
            routes({'PR_REVIEW_BAI_01': 'bai-only'})
        with self.assertRaises(ValueError):
            routes({'OPENROUTER_KEY': 'router-only'})

    def test_deepseek_request_is_pinned_to_baidu_without_provider_fallback(self):
        from ryt import backend
        selected = profile('openrouter-baidu')
        self.assertEqual(selected.model, 'deepseek/deepseek-v4.1-flash-1214')
        self.assertEqual(selected.endpoint, 'https://openrouter.ai/api/v1/chat/completions')
        self.assertEqual((backend.LOCK['fallback_model'], backend.LOCK['fallback_endpoint'],
            backend.LOCK['fallback_provider']), (selected.model, selected.endpoint, selected.provider_only))
        config = backend.agent_config('http://127.0.0.1:1', 'synthetic', profile_id='openrouter-baidu')
        self.assertEqual(config['model'], 'openai/deepseek/deepseek-v4.1-flash-1214')
        with ProviderBridge('synthetic', lambda text: 100, profile_id='openrouter-baidu') as bridge:
            payload = {'model': selected.model, 'messages': [], 'stream': True,
                'provider': {'only': ['attacker'], 'allow_fallbacks': True},
                'reasoning_effort': 'none'}
            record = bridge.validate(payload)
            expected = {'only': ['baidu'], 'allow_fallbacks': False}
            self.assertEqual(payload['provider'], expected)
            self.assertEqual(record['provider_routing'], expected)
            self.assertEqual(payload['reasoning_effort'], 'max')
            self.assertEqual(record['model'], selected.model)
            with self.assertRaises(ValueError):
                bridge.observe(record, ('data: ' + json.dumps({'model': 'another-model'})).encode())
        with self.assertRaises(ValueError):
            ProviderBridge('synthetic', len, profile_id='openrouter-baidu', endpoint='https://attacker.invalid')

    def test_glm_profile_forces_maximum_reasoning_and_preserves_budgets(self):
        with ProviderBridge('synthetic', lambda text: 100) as bridge:
            payload = {'model': 'glm-5.3-flash', 'messages': [], 'stream': True,
                'enable_thinking': False, 'reasoning_effort': 'none', 'max_tokens': 99999}
            record = bridge.validate(payload)
            self.assertNotIn('enable_thinking', payload)
            self.assertEqual(payload['reasoning_effort'], 'max')
            self.assertEqual(payload['max_tokens'], 32768)
            self.assertEqual((record['provider'], record['reasoning_effort']), ('zai', 'max'))
            self.assertIs(record['thinking_enabled'], True)
            self.assertEqual(record['remaining_input_tokens'], 131072 - 32768 - 1024 - 100)
            with self.assertRaises(ValueError):
                bridge.observe(record, ('data: ' + json.dumps({'model': 'qwen3.8-flash'})).encode())

    def test_glm_cannot_override_its_fixed_destination(self):
        with self.assertRaises(ValueError):
            ProviderBridge('synthetic', len, profile_id='zai', endpoint='https://attacker.invalid')
        from ryt.bridge import NoProviderRedirect
        handler = NoProviderRedirect()
        with self.assertRaises(ValueError):
            handler.redirect_request(urllib.request.Request(profile('zai').endpoint),
                None, 307, '', {}, 'https://attacker.invalid')

    def test_outages_retire_rate_limits_rotate_and_assurance_errors_do_not(self):
        pool = ProviderPool([Route('zai-01', 'zai', 'secret-a'), Route('zai-02', 'zai', 'secret-b')])
        first = pool.next()
        self.assertFalse(pool.fail(first, 'reported_model'))
        self.assertFalse(pool.fail(first, 'finish_length'))
        self.assertFalse(pool.fail(first, 'HTTP_401'))
        self.assertTrue(pool.fail(first, 'HTTP_429'))
        self.assertEqual(pool.next().alias, 'zai-01')
        self.assertTrue(pool.fail(first, 'HTTP_502'))
        second = pool.next()
        self.assertEqual(second.alias, 'zai-02')
        self.assertTrue(pool.fail(second, 'HTTP_504'))
        with self.assertRaises(ValueError):
            pool.next()
        self.assertNotIn('secret', json.dumps(pool.audit()))
        self.assertEqual([f['failure_code'] for f in pool.audit()], ['HTTP_429', 'HTTP_502', 'HTTP_504'])


if __name__ == '__main__':
    unittest.main()

"""Trusted inference profiles and a bounded per-review credential pool."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Profile:
    provider: str
    model: str
    endpoint: str
    reasoning_effort: str
    thinking_enabled: bool
    provider_only: str | None = None


PROFILES = {
    'zai': Profile('zai', 'glm-5.3-flash', 'https://api.z.ai/api/coding/paas/v4/chat/completions', 'max', True),
    'openrouter-baidu': Profile('openrouter', 'deepseek/deepseek-v4.1-flash-1214',
        'https://openrouter.ai/api/v1/chat/completions', 'max', True, 'baidu'),
}
RETRYABLE = frozenset({'HTTP_429', 'HTTP_500', 'HTTP_502', 'HTTP_503', 'HTTP_504',
                       'TimeoutError', 'ConnectionError', 'transport_URLError'})
RATE_LIMITED = frozenset({'HTTP_429'})


def profile(name):
    if name not in PROFILES:
        raise ValueError('unapproved inference profile')
    return PROFILES[name]


@dataclass(frozen=True)
class Route:
    alias: str
    profile: str
    key: str = field(repr=False)


def routes(environment):
    names = [('OPENAI_KEY', 'zai-01', 'zai'),
             ('OPENROUTER_KEY', 'openrouter-baidu-01', 'openrouter-baidu')]
    result = []
    seen = set()
    for variable, alias, selected in names:
        key = environment.get(variable, '')
        if not isinstance(key, str) or key.strip() != key:
            raise ValueError('invalid inference credential configuration')
        if key and key not in seen:
            result.append(Route(alias, selected, key))
            seen.add(key)
    if not result or result[0].alias != 'zai-01':
        raise ValueError('primary GLM credential not configured')
    return result


class ProviderPool:
    """Rotate away from a failing route.

    A rate limit (the bridge has already backed off and resent on that route) rotates only for
    the current chunk: the next chunk starts on the preferred route again, because a busy
    provider is not an outage. Any other availability failure retires the route for this review,
    so a dead route is never paid for on every chunk.
    """
    def __init__(self, configured):
        self.routes = tuple(configured)
        self.failures = []
        self.disabled = set()

    def next(self, exclude=frozenset()):
        for route in self.routes:
            if route.alias not in self.disabled and route.alias not in exclude:
                return route
        raise ValueError('all configured inference routes unavailable')

    def fail(self, route, code):
        if route not in self.routes or code not in RETRYABLE:
            return False
        self.failures.append({'route': route.alias, 'failure_code': code})
        if code not in RATE_LIMITED:
            self.disabled.add(route.alias)
        return True

    def audit(self):
        return [dict(failure) for failure in self.failures]

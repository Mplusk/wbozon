import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from content_factory_catalog_run import run


class FakeAtomic:
    def __init__(self, keys=None, reject=False):
        self.keys = keys or {}; self.reject = reject; self.claims = []; self.finished = []
    def claim(self, provider, day, *, ttl):
        self.claims.append((provider, day, ttl))
        if self.reject: raise RuntimeError('synthetic-key-must-not-leak')
        return SimpleNamespace(api_key=self.keys[provider]) if provider in self.keys else None
    def finish(self, claim, ids): self.finished.append((claim, ids)); return True
    def fail(self, claim): return True


class FakeMonotonic:
    def __init__(self, tick=100): self.tick = tick
    def __call__(self): return self.tick


class RunTests(unittest.TestCase):
    def setUp(self):
        self.mono = FakeMonotonic()
        self.noon = datetime(2026, 11, 28, 9, tzinfo=timezone.utc).timestamp()
    def invoke(self, atomic, provider_fetch, instant=None):
        return run(atomic, clock=lambda: self.noon if instant is None else instant,
                   monotonic=self.mono, provider_fetch=provider_fetch)
    def test_no_work_before_three_moscow(self):
        atomic = FakeAtomic({'openai': 'synthetic-key'})
        result = self.invoke(atomic, lambda *a, **k: self.fail('unexpected request'),
                             datetime(2026, 11, 27, 23, 59, tzinfo=timezone.utc).timestamp())
        self.assertEqual(result['status'], 'not_due'); self.assertEqual(atomic.claims, [])
    def test_valid_keys_are_fetched_with_bounded_time(self):
        atomic = FakeAtomic({'openai': 'synthetic-key', 'gemini': 'synthetic-other'})
        calls = []
        def fetch(provider, key, *, timeout):
            calls.append((provider, timeout)); self.mono.tick += 4; return ['gpt-test']
        result = self.invoke(atomic, fetch)
        self.assertEqual(result['providers'], {'openai': 'refreshed', 'gemini': 'refreshed'})
        self.assertEqual(calls, [('openai', 20.0), ('gemini', 20.0)])
        self.assertEqual([x[:2] for x in atomic.claims], [('openai', '2026-11-28'), ('gemini', '2026-11-28')])
    def test_no_key_and_bad_invocation_do_not_call_provider(self):
        for atomic in (FakeAtomic(), FakeAtomic({'openai': 'synthetic-key'}, reject=True)):
            result = self.invoke(atomic, lambda *a, **k: self.fail('unexpected request'))
            self.assertNotIn('synthetic-key', str(result)); self.assertFalse(atomic.finished)
    def test_no_second_claim_when_deadline_exhausted(self):
        atomic = FakeAtomic({'openai': 'synthetic-key', 'gemini': 'synthetic-other'})
        def fetch(provider, key, *, timeout): self.mono.tick += 23.5; return ['gpt-test']
        result = self.invoke(atomic, fetch)
        self.assertEqual(result['providers'], {'openai': 'refreshed', 'gemini': 'deadline'})
        self.assertEqual(len(atomic.claims), 1)
    def test_provider_exception_is_sanitized_and_old_cache_untouched(self):
        atomic = FakeAtomic({'openai': 'synthetic-key'})
        def fetch(*a, **k): raise ValueError('synthetic-key-must-not-leak')
        result = self.invoke(atomic, fetch)
        self.assertNotIn('synthetic-key', str(result)); self.assertFalse(atomic.finished)
    def test_late_provider_result_is_not_committed(self):
        atomic = FakeAtomic({'openai': 'synthetic-key'})
        def fetch(*a, **k): self.mono.tick += 24; return ['gpt-test']
        self.assertEqual(self.invoke(atomic, fetch)['providers']['openai'], 'deadline')
        self.assertFalse(atomic.finished)


if __name__ == '__main__': unittest.main()

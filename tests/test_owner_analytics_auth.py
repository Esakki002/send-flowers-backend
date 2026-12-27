import asyncio
import unittest
from owner_analytics_auth import OwnerChallenge, TTL_SECONDS
class OwnerAnalyticsAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_time_code_consumed(self):
        store = OwnerChallenge()
        challenge, code = await store.issue(1000)
        self.assertEqual(len(challenge), 32)
        self.assertEqual(len(code), 8)
        self.assertNotIn(code, repr(store.pending))
        self.assertFalse(await store.verify("x"*32, code, 1001))
        self.assertTrue(await store.verify(challenge, code, 1001))
        self.assertFalse(await store.verify(challenge, code, 1001))
    async def test_expiry_attempts_and_limits(self):
        store = OwnerChallenge()
        challenge, code = await store.issue(1000)
        self.assertIsNone(await store.issue(1001))
        wrong = "00000000" if code != "00000000" else "11111111"
        for _ in range(5):
            self.assertFalse(await store.verify(challenge, wrong, 1002))
        self.assertFalse(await store.verify(challenge, code, 1002))
        challenge2, code2 = await store.issue(1100)
        self.assertFalse(await store.verify(challenge2, code2, 1100+TTL_SECONDS))
        self.assertIsNotNone(await store.issue(1200))
        self.assertIsNone(await store.issue(1300))

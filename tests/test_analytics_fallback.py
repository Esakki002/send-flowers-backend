import os
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_KEY"] = ""
import main
import rate_limiter

class AnalyticsFallbackTests(unittest.TestCase):
    def setUp(self):
        self.endpoint="/api/analytics/event"
        self.headers={"Origin":"https://sendflowers.site"}
        self.event={"event":"visit","source":"instagram"}
        self.limiter=rate_limiter.SlidingWindowRateLimiter()
        self.patches=[
            patch.object(main,"APP_ENV","prod"),
            patch.object(rate_limiter,"limiter",self.limiter),
            patch.object(self.limiter,"_get_client_ip",side_effect=AssertionError("Analytics must not extract IP")),
            patch.object(main.database,"save_order",side_effect=AssertionError("Analytics must not write orders")),
        ]
        for p in self.patches: p.start(); self.addCleanup(p.stop)
        self.client=TestClient(main.app)
        self.addCleanup(self.client.close)

    def test_aggregate_fields_and_internal_test(self):
        with self.assertLogs("sendflowers.browser_analytics",level="INFO") as logs:
            for source in ("instagram","pinterest","internal_test"):
                response=self.client.post(self.endpoint,json=self.event | {"source":source},headers=self.headers)
                self.assertEqual(response.status_code,204)
                self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertEqual(len(logs.output),3)
        self.assertIn('"collector":"render_fallback","internal_test":false,"count":1',logs.output[0])
        self.assertIn('"source":"pinterest","collector":"render_fallback","internal_test":false',logs.output[1])
        self.assertIn('"source":"internal_test","collector":"render_fallback","internal_test":true',logs.output[2])
        self.assertNotIn("https://",str(logs.output))

    def test_reject_bad_input_without_logging_raw_data(self):
        invalid=[{"source":"person@example.test"},{"deviceId":"private-id"},{"event":"paid_verified"},{"source":[]},{"event":"x"*300}]
        with self.assertNoLogs("sendflowers.browser_analytics",level="INFO"):
            for extra in invalid:
                r=self.client.post(self.endpoint,json=self.event | extra,headers=self.headers)
                self.assertIn(r.status_code,(400,413))
                self.assertNotIn("person@example.test",r.text)
                self.assertNotIn("private-id",r.text)
            self.assertEqual(self.client.post(self.endpoint,json=self.event,headers={"Origin":"https://other.test"}).status_code,403)
            self.assertEqual(self.client.post(self.endpoint,json=self.event).status_code,403)
            self.assertEqual(self.client.post(self.endpoint+"?private=1",json=self.event,headers=self.headers).status_code,403)

    def test_privacy_and_test_environment(self):
        with self.assertNoLogs("sendflowers.browser_analytics",level="INFO"):
            for hdr in ("DNT","Sec-GPC"):
                self.assertEqual(self.client.post(self.endpoint,json=self.event | {"source":"pinterest"},headers=self.headers | {hdr:"1"}).status_code,204)
            with patch.object(main,"APP_ENV","test"):
                self.assertEqual(self.client.post(self.endpoint,json=self.event,headers=self.headers).status_code,204)

    def test_global_rate_limit_no_ip(self):
        self.assertEqual(self.limiter._get_route_bucket(self.endpoint),("browser_analytics",180,60))
        with patch.object(self.limiter,"_get_route_bucket",return_value=("browser_analytics",1,60)):
            self.assertEqual(self.client.post(self.endpoint,json=self.event,headers=self.headers).status_code,204)
            self.assertEqual(self.client.post(self.endpoint,json=self.event,headers=self.headers).status_code,429)
        self.assertEqual(list(self.limiter._history),["aggregate:browser_analytics"])

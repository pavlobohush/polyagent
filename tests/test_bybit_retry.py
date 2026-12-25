"""Bybit REST: лимит IP (retCode 10006, HTTP 403/429) повторяется с паузой, а не роняет запрос; прочие ошибки — сразу."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent.market import bybit as bb  # noqa: E402


class FakeResp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self.payload


LIMIT = {"retCode": 10006, "retMsg": "Too many visits. Exceeded the API Rate Limit."}
OK = {"retCode": 0, "result": {"list": [1]}}


class RateLimitRetry(unittest.TestCase):
    def setUp(self):
        self.api = bb.Bybit()
        self.sleeps = []

    def _run(self, answers):
        with mock.patch.object(self.api.s, "get", side_effect=answers) as g, \
                mock.patch.object(bb.time, "sleep", self.sleeps.append):
            return self.api._get("/v5/market/kline", symbol="X"), g.call_count

    def test_10006_then_ok(self):
        result, calls = self._run([FakeResp(LIMIT), FakeResp(OK)])
        self.assertEqual(result, {"list": [1]})
        self.assertEqual((calls, len(self.sleeps)), (2, 1))

    def test_http_429_then_ok(self):
        result, calls = self._run([FakeResp({}, 429), FakeResp(OK)])
        self.assertEqual(result, {"list": [1]})
        self.assertEqual(calls, 2)

    def test_gives_up_after_three(self):
        with self.assertRaises(RuntimeError):
            self._run([FakeResp(LIMIT)] * 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_other_error_not_retried(self):
        with self.assertRaises(RuntimeError):
            self._run([FakeResp({"retCode": 10001, "retMsg": "bad param"})])
        self.assertEqual(self.sleeps, [])


if __name__ == "__main__":
    unittest.main()

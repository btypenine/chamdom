"""바이낸스 엔진 서버 시각 맞춤 시험 (-1021 '요청 시각이 서버보다 1초 넘게 앞섬' 대응)

- 네트워크 없음: requests.request 와 시각 조회(get)를 가짜로 바꿔 실제 Live.call 을 그대로 돌림
- 실행: python -m unittest tests/test_binance_clock.py -v   (저장소 최상위에서)
"""
import os
import sys
import time
import unittest
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "bot"))
import binance_bot as bb  # noqa: E402


class Resp:
    def __init__(self, code, data):
        self.status_code, self._d = code, data

    def json(self):
        return self._d


class FakeExchange:
    """서버 시각 = PC 시각 + skew_ms. 요청 시각이 서버보다 1000ms 넘게 앞서면 -1021 로 거절"""
    def __init__(self, skew_ms):
        self.skew_ms, self.calls, self.time_calls = skew_ms, [], 0

    def server_ms(self):
        return int(time.time() * 1000) + self.skew_ms

    def get(self, path, params=None):
        assert path == "/fapi/v1/time"
        self.time_calls += 1
        return {"serverTime": self.server_ms()}

    def request(self, method, url, headers=None, timeout=None):
        q = parse_qs(urlparse(url).query)
        ts = int(q["timestamp"][0])
        self.calls.append((method, urlparse(url).path, ts))
        if ts - self.server_ms() > 1000:
            return Resp(400, {"code": -1021, "msg": "Timestamp for this request was 1000ms ahead of the server's time."})
        return Resp(200, {"ok": True})


class ClockTest(unittest.TestCase):
    def setUp(self):
        self._keep = (bb.get, bb.requests.request, bb.log)
        self.logs = []
        bb.log = lambda m: self.logs.append(m)

    def tearDown(self):
        bb.get, bb.requests.request, bb.log = self._keep

    def wire(self, skew_ms):
        ex = FakeExchange(skew_ms)
        bb.get, bb.requests.request = ex.get, ex.request
        live = bb.Live("k", "s")
        return ex, live

    def test_drift_after_start_is_fixed_by_one_retry(self):
        ex, live = self.wire(0)
        live.sync()                                   # 시작할 때 맞춤
        ex.skew_ms = -1500                            # 그 뒤 PC 시계가 1.5초 앞서감(= 서버가 1.5초 뒤)
        out = live.call("POST", "/fapi/v1/order", {"symbol": "XPLUSDT"})
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(ex.calls), 2)            # 거절 1번 + 다시 보낸 1번
        self.assertTrue(any("다시 맞춤" in m for m in self.logs))

    def test_retry_only_once(self):
        ex, live = self.wire(0)
        live.sync()
        ex.skew_ms = -1500
        real_sync = live.sync
        live.sync = lambda: None                      # 다시 재도 고쳐지지 않는 경우(시각 조회가 엉뚱한 값)
        live.synced_at = time.time()
        with self.assertRaises(RuntimeError) as cm:
            live.call("GET", "/fapi/v2/positionRisk")
        self.assertIn("-1021", str(cm.exception))
        self.assertEqual(len(ex.calls), 2)            # 무한 반복 없이 두 번에서 멈춤
        live.sync = real_sync

    def test_resync_on_schedule_avoids_rejection(self):
        ex, live = self.wire(0)
        live.sync()
        ex.skew_ms = -1500
        live.synced_at -= bb.CLOCK_RESYNC_SEC + 1     # 10분이 지난 것으로
        out = live.call("GET", "/fapi/v2/positionRisk")
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(ex.calls), 1)            # 미리 다시 재서 거절 없이 한 번에 통과

    def test_time_lookup_failure_keeps_previous_offset(self):
        ex, live = self.wire(0)
        live.sync()
        live.synced_at -= bb.CLOCK_RESYNC_SEC + 1
        bb.get = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("잠깐 끊김"))
        out = live.call("GET", "/fapi/v2/balance")   # 시각 조회 실패해도 직전 값으로 요청은 나감
        self.assertEqual(out, {"ok": True})

    def test_other_errors_not_retried(self):
        ex, live = self.wire(0)
        live.sync()
        ex.request = lambda *a, **k: (ex.calls.append(a), Resp(400, {"code": -2019, "msg": "Margin is insufficient."}))[1]
        bb.requests.request = ex.request
        with self.assertRaises(RuntimeError):
            live.call("POST", "/fapi/v1/order", {"symbol": "X"})
        self.assertEqual(len(ex.calls), 1)


if __name__ == "__main__":
    unittest.main()

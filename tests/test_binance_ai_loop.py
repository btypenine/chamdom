"""AI 판단 거래를 엔진 반복문째 돌려 보기 (네트워크 없이): 가짜 거래소 + 가짜 AI 응답

확인하는 것
- 설정(BINANCE_AI_MODE=on)과 키가 있으면 실제 run() 반복문에서 AI 판단 → 실주문 진입 + 거래소 바깥 손절
- 다음 판단에서 정리 → 실제 장부 기록 함수(book_live)가 AI 포지션을 오류 없이 처리
- 판단 장부(binance_ai_*.jsonl)·거래 장부·화면용 상태(ai)에 남는지
- 실행: python -m unittest tests/test_binance_ai_loop.py -v   (저장소 최상위에서)
"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "bot"))
import binance_bot as bb  # noqa: E402
import chamdom_bot as cb  # noqa: E402
from test_binance_smoke import BAR, Clock, Done, Resp, SYMS, World  # noqa: E402


class AiWorld(World):
    def __init__(self, clock):
        super().__init__(clock)
        self.ai_calls = []

    def public(self, path, params):
        if path == "/fapi/v1/klines" and params.get("interval") == "1h":
            p = self.px.get(params["symbol"]) or self.closes[params["symbol"]][-1]
            return [[i, str(p), str(p * 1.01), str(p * 0.99), str(p), "1", i + 1, "1000"] for i in range(169)]
        if path == "/fapi/v1/ticker/price":
            return [{"symbol": s, "price": str(p)} for s, p in self.px.items()] + [{"symbol": "BTCUSDT", "price": str(self.closes["BTCUSDT"][-1])}]
        return super().public(path, params)

    def post(self, url, data=None, json=None, headers=None, timeout=None):
        if "api.anthropic.com" in url:
            self.ai_calls.append({"key": headers.get("x-api-key"), "model": json["model"], "user": json["messages"][0]["content"]})
            n = len(self.ai_calls)
            ans = ({"view": "B가 약하다고 봄", "notes": "B 숏 진입, 다음에 확인",
                    "actions": [{"do": "open", "symbol": SYMS[1], "side": "short", "usdt": 50, "why": "약세 지속"}]} if n == 1 else
                   {"view": "정리", "notes": "B 숏 정리함", "actions": [{"do": "close", "symbol": SYMS[1], "why": "목표 도달"}]} if n == 2 else
                   {"view": "관망", "notes": "쉼", "actions": []})
            return Resp({"content": [{"type": "text", "text": __import__("json").dumps(ans, ensure_ascii=False)}],
                         "usage": {"input_tokens": 3000, "output_tokens": 300}})
        return super().post(url, data=data, json=json, headers=headers, timeout=timeout)


class AiLoopTest(unittest.TestCase):
    def test_ai_mode_in_real_loop(self):
        tmp = tempfile.TemporaryDirectory()
        d = tmp.name
        clock = Clock(limit=2100)
        w = AiWorld(clock)
        keep = {(m, k): getattr(m, k) for m, k in [
            (bb, "STATE_FILE"), (bb, "LOG_FILE"), (bb, "BASE_DIR"), (bb, "HERE"), (bb, "time"), (bb, "TOP_N"), (bb, "_OWNER"),
            (bb, "check_update"), (bb, "AI_MODE"), (bb, "AI_EVERY_MIN"), (bb, "AI_GUARD_PCT"), (bb, "AI_STOP_PCT"), (bb, "AI_MODEL"),
            (cb, "CONFIG_FILE"), (cb, "SETTINGS_FILE"), (cb, "STATE_FILE"), (cb, "LOG_FILE"), (cb, "REPORT_DIR"), (cb, "time"),
            (cb, "BT_TRIALS"), (bb.requests, "get"), (bb.requests, "post"), (bb.requests, "patch"), (bb.requests, "request")]}
        try:
            bb.STATE_FILE, bb.LOG_FILE = os.path.join(d, "binance_state.json"), os.path.join(d, "binance.log")
            bb.BASE_DIR = bb.HERE = d
            cb.CONFIG_FILE, cb.SETTINGS_FILE = os.path.join(d, "bot_config.env"), os.path.join(d, "bot_settings.json")
            cb.STATE_FILE, cb.LOG_FILE = os.path.join(d, "bot_state.json"), os.path.join(d, "bot.log")
            with open(cb.CONFIG_FILE, "w", encoding="utf-8") as f:
                f.write("UPBIT_ACCESS_KEY=x\nUPBIT_SECRET_KEY=x\nFIREBASE_LINK_CODE=x\nBINANCE_API_KEY=k\nBINANCE_SECRET_KEY=s\n"
                        "BINANCE_TRADE_MODE=live\nBINANCE_ORDER_USDT=20\nBINANCE_DAILY_LOSS_USDT=50\nBINANCE_MAX_LIVE=5\n"
                        "ANTHROPIC_API_KEY=test-key\nBINANCE_AI_MODE=on\nBINANCE_AI_EVERY_MIN=15\n")
            bb.time = cb.time = clock
            bb.TOP_N, cb.BT_TRIALS, bb._OWNER = 3, 15, None
            bb.check_update = lambda: False                                    # 시험에서는 새 버전 확인을 하지 않음
            bb.requests.get, bb.requests.post, bb.requests.patch, bb.requests.request = w.get, w.post, w.patch, w.request
            eng = bb.Engine()
            cb.REPORT_DIR = os.path.join(d, "report")
            self.assertTrue(bb.AI_MODE)
            self.assertEqual(bb.AI_EVERY_MIN, 15)
            with self.assertRaises(Done):
                eng.run()
            st = eng.state
            with open(bb.LOG_FILE, encoding="utf-8") as f:
                log = f.read()
            self.assertNotIn("Traceback", log)
            self.assertNotIn("Error:", log.replace("RuntimeError: 바이낸스", ""), log[-3000:])
            self.assertNotIn("이번 판단 실패", log, log[-3000:])
            self.assertGreaterEqual(len(w.ai_calls), 2)
            self.assertEqual(w.ai_calls[0]["key"], "test-key")
            self.assertEqual(w.ai_calls[0]["model"], "claude-sonnet-5-5")
            self.assertIn("시세 표", w.ai_calls[0]["user"])
            sym = SYMS[1]
            mine = [o for o in w.orders if o[0] == sym]
            self.assertEqual([(o[1], o[3]) for o in mine], [("SELL", False), ("BUY", True)])       # 숏 진입 → 정리
            stop = [a for a in w.algo if a[0] == sym][0]
            self.assertEqual(stop[1], "BUY")
            self.assertAlmostEqual(stop[2] / w.px[sym], 1.105, places=2)                           # 바깥 손절 -10% + 여유 0.5%p
            self.assertFalse([s for s, p in st["positions"].items() if p.get("live")])
            self.assertEqual(st["ai"]["stat"]["n"], 1)
            self.assertEqual(st["ai"]["hist"][-1]["symbol"], sym)
            self.assertIn("AI 정리", st["ai"]["hist"][-1]["out"])
            self.assertEqual(st["tradeLog"][-1]["exit"] if st["tradeLog"][-1].get("live") else
                             [t for t in st["tradeLog"] if t.get("live")][-1]["exit"], "AI 정리")
            self.assertEqual(st["liveLedger"]["trades"], 1)
            self.assertEqual(st["guard"].get("streak", 0), 0)                                      # AI 거래는 '연속 손실 쉼'에 세지 않음
            self.assertFalse(st["guard"].get("restUntil"))
            self.assertFalse(any(o[0] != sym and not o[3] for o in w.orders))                      # 규칙 신호는 실주문으로 나가지 않음
            files = os.listdir(cb.REPORT_DIR)
            ai_rows = []
            for n in files:
                if n.startswith("binance_ai_"):
                    with open(os.path.join(cb.REPORT_DIR, n), encoding="utf-8") as f:
                        ai_rows += [json.loads(x) for x in f if x.strip()]
            self.assertGreaterEqual(len([r for r in ai_rows if r["kind"] == "decision"]), 2)
            self.assertTrue(any(n.startswith("binance_trades_") for n in files))
            ai = [x for x in w.patches if "ai" in x][-1]["ai"]                                  # 화면용 상태에 실린 값
            self.assertTrue(ai["on"])
            self.assertEqual(ai["stat"]["n"], 1)
        finally:
            for (m, k), v in keep.items():
                setattr(m, k, v)
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()

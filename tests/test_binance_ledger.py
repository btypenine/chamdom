"""바이낸스 엔진 '거래 장부·채점 기록' 오프라인 시험 (기록 전용 기능 — 주문·판정에는 안 씀)

- 네트워크 없음: 실제 엔진 코드(bot/binance_bot.py)의 기록 함수만 가짜 상태로 불러 시험
- 실행: python -m unittest tests/test_binance_ledger.py -v   (저장소 최상위에서)
"""
import json
import os
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "bot"))
import binance_bot as bb  # noqa: E402
import chamdom_bot as cb  # noqa: E402

E = bb.Engine
NAMES = ["note_skip", "trial_note", "score_book", "mkt_now", "mkt_tick", "mkt_mark", "day_roll", "ledger_trade",
         "income_day", "income_tick"]


def fake(state, live=None):
    o = types.SimpleNamespace(state=state, live=live, score_zero=E.score_zero)
    for n in NAMES:
        setattr(o, n, types.MethodType(getattr(E, n), o))
    return o


def base_state():
    return {"positions": {}, "strategies": {s: {} for s in ("AAAUSDT", "BBBUSDT", "CCCUSDT")}, "ruleBook": {},
            "liveLedger": {"trades": 0, "pnlUsdt": 0.0}}


class Clock:
    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t

    def __getattr__(self, name):
        import time as real
        return getattr(real, name)


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.keep = (cb.REPORT_DIR, bb.get, bb.time, bb.save_state, bb.LOG_FILE)
        cb.REPORT_DIR = os.path.join(self.tmp.name, "report")
        bb.LOG_FILE = os.path.join(self.tmp.name, "binance.log")
        bb.save_state = lambda s: None
        self.clock = Clock(1_800_000_000.0)
        bb.time = self.clock
        self.px = {"AAAUSDT": 10.0, "BBBUSDT": 20.0, "CCCUSDT": 5.0, "BTCUSDT": 50000.0}
        bb.get = lambda path, params=None: [{"symbol": s, "price": str(p)} for s, p in self.px.items()]

    def tearDown(self):
        cb.REPORT_DIR, bb.get, bb.time, bb.save_state, bb.LOG_FILE = self.keep
        self.tmp.cleanup()

    def rows(self, prefix):
        out = []
        for n in sorted(os.listdir(cb.REPORT_DIR)):
            if n.startswith(prefix):
                with open(os.path.join(cb.REPORT_DIR, n), encoding="utf-8") as f:
                    out += [json.loads(x) for x in f if x.strip()]
        return out

    def test_market_index_chains_average_move(self):
        o = fake(base_state())
        o.mkt_tick()
        self.assertEqual(o.state["mkt"]["idx"], 100.0)                 # 첫 번째는 기준만 잡음
        self.assertEqual(o.state["mkt"]["btc"], 50000.0)
        self.px.update({"AAAUSDT": 10.1, "BBBUSDT": 20.0, "CCCUSDT": 4.95, "BTCUSDT": 49000.0})   # +1%, 0%, -1% → 평균 0%
        self.clock.t += 61
        o.mkt_tick()
        self.assertAlmostEqual(o.state["mkt"]["idx"], 100.0, places=4)
        self.px.update({"AAAUSDT": 10.1 * 1.03, "BBBUSDT": 20.0 * 1.03, "CCCUSDT": 4.95 * 1.03})   # 모두 +3%
        self.clock.t += 61
        o.mkt_tick()
        self.assertAlmostEqual(o.state["mkt"]["idx"], 103.0, places=3)
        self.clock.t += 10                                             # 1분 안에는 다시 안 읽음
        self.px["AAAUSDT"] = 99
        o.mkt_tick()
        self.assertAlmostEqual(o.state["mkt"]["idx"], 103.0, places=3)

    def test_trade_row_and_market_share(self):
        o = fake(base_state())
        o.mkt_tick()
        o.state["positions"]["AAAUSDT"] = {"side": "short", "live": True, "entry": 10.0, "usdt": 100.0, "qty": 10,
                                           "at": int(self.clock.t * 1000), "rid": "r1", "desc": "숏 시험", "p": 0.8,
                                           "fundPct": -0.05}
        o.mkt_mark("AAAUSDT")
        p = o.state["positions"].pop("AAAUSDT")
        self.assertEqual((p["btcIn"], p["mktIn"]), (50000.0, 100.0))
        # 시장이 내림: BTC -2%, 거래 대상 평균 -1% → 숏 100 USDT 의 시장 몫은 +2 / +1 USDT
        self.px.update({"AAAUSDT": 9.7, "BBBUSDT": 20.0, "CCCUSDT": 5.0, "BTCUSDT": 49000.0})
        self.clock.t += 3600
        o.mkt_tick()
        o.ledger_trade("AAAUSDT", p, 9.7, 2.9, 2.9, "익절", True)
        r = self.rows("binance_trades_")[0]
        self.assertTrue(r["live"])
        self.assertEqual((r["symbol"], r["side"], r["reason"], r["rid"]), ("AAAUSDT", "short", "익절", "r1"))
        self.assertAlmostEqual(r["mktBtc"], 2.0, places=3)
        self.assertAlmostEqual(r["mktIdx"], 1.0, places=3)
        self.assertAlmostEqual(r["fee"], 0.1, places=4)                # 왕복 0.10%
        self.assertAlmostEqual(r["fund"], -0.05, places=4)
        self.assertEqual(r["heldMin"], 60)
        z = o.state["score"]["total"]["live"]
        self.assertEqual((z["n"], z["wins"], z["nMkt"]), (1, 1, 1))
        self.assertAlmostEqual(z["pnl"] - z["mktBtc"], 0.9, places=3)  # 시장 몫을 뺀 손익
        # 시장 지표 없이 열린 포지션(예전 포지션)은 손익만 쌓고 시장 몫 계산에서는 빠짐
        o.ledger_trade("BBBUSDT", {"side": "long", "usdt": 100.0, "at": int(self.clock.t * 1000) - 60000}, 20.0, -1.0, -1.0,
                       "손절", False)
        zp = o.state["score"]["total"]["paper"]
        self.assertEqual((zp["n"], zp["nMkt"]), (1, 0))
        self.assertIsNone(self.rows("binance_trades_")[1]["mktBtc"])

    def test_day_roll_writes_one_line_and_resets(self):
        o = fake(base_state())
        o.mkt_tick()
        o.state["score"]["today"]["live"].update({"n": 3, "pnl": 4.5})
        o.state["score"]["day"] = "2000-01-01"                         # 어제 날짜인 척
        o.state["liveSkip"] = {"day": "2000-01-01", "counts": {"동시 실보유 최대": 2}}
        o.state["trialBook"] = {"btTrials": 800}
        self.clock.t += 61
        self.px["BTCUSDT"] = 51000.0
        o.mkt_tick()
        d = self.rows("binance_days_")
        self.assertEqual(len(d), 1)
        self.assertEqual((d[0]["day"], d[0]["live"]["n"], d[0]["live"]["pnl"]), ("2000-01-01", 3, 4.5))
        self.assertAlmostEqual(d[0]["btcChgPct"], 2.0, places=3)
        self.assertEqual(d[0]["skip"], {"동시 실보유 최대": 2})
        self.assertEqual(d[0]["trial"]["btTrials"], 800)
        self.assertEqual(o.state["score"]["today"]["live"]["n"], 0)
        self.assertEqual(o.state["score"]["day"], cb.today_key())
        self.clock.t += 61
        o.mkt_tick()
        self.assertEqual(len(self.rows("binance_days_")), 1)           # 같은 날에는 다시 안 적음

    def test_income_backfill_and_sums(self):
        calls = []

        class Live:
            def call(self, method, path, params=None):
                calls.append(dict(params))
                t = params["startTime"]
                return [{"tranId": 1, "incomeType": "REALIZED_PNL", "symbol": "AAAUSDT", "income": "1.5", "asset": "USDT", "time": t},
                        {"tranId": 2, "incomeType": "COMMISSION", "symbol": "AAAUSDT", "income": "-0.05", "asset": "USDT", "time": t},
                        {"tranId": 3, "incomeType": "FUNDING_FEE", "symbol": "AAAUSDT", "income": "0.01", "asset": "USDT", "time": t},
                        {"tranId": 4, "incomeType": "COMMISSION", "symbol": "AAAUSDT", "income": "-0.001", "asset": "BNB", "time": t}]

        o = fake(base_state(), live=Live())
        o.income_tick()
        rows = self.rows("binance_income_")
        self.assertEqual(len(rows), bb.INCOME_DAYS_PER_TICK)           # 한 번에 정해진 날 수만
        self.assertEqual(rows[0]["sum"], {"COMMISSION": -0.05, "COMMISSION:BNB": -0.001, "FUNDING_FEE": 0.01, "REALIZED_PNL": 1.5})
        self.assertEqual(calls[0]["endTime"] - calls[0]["startTime"], 86400 * 1000 - 1)
        self.assertEqual(o.state["income"]["lastDay"], rows[-1]["day"])
        o.income_tick()                                                # 10분 안에는 다시 안 물음
        self.assertEqual(len(self.rows("binance_income_")), bb.INCOME_DAYS_PER_TICK)
        self.clock.t += bb.INCOME_TICK_SEC + 1
        o.income_tick()
        rows = self.rows("binance_income_")
        self.assertEqual(len(rows), 2 * bb.INCOME_DAYS_PER_TICK)
        self.assertEqual(len({r["day"] for r in rows}), len(rows))     # 같은 날을 두 번 적지 않음

    def test_income_failure_waits_and_never_raises_into_trading(self):
        class Live:
            def call(self, method, path, params=None):
                raise RuntimeError("바이낸스 /fapi/v1/income 실패 401")

        o = fake(base_state(), live=Live())
        with self.assertRaises(RuntimeError):                          # 반복문에서는 try 로 감싸 부름
            o.income_tick()
        o.income_tick()                                                # 실패 뒤에는 6시간 동안 다시 묻지 않음(예외 없음)
        self.assertNotIn("income", os.listdir(self.tmp.name))

    def test_recording_failure_is_swallowed(self):
        o = fake(base_state())
        cb.REPORT_DIR = os.path.join(self.tmp.name, "binance.log", "x")   # 파일 밑이라 폴더를 만들 수 없음
        with open(bb.LOG_FILE, "w", encoding="utf-8") as f:
            f.write("")
        o.ledger_trade("AAAUSDT", {"side": "long", "usdt": 50.0, "at": 1}, 1.0, 1.0, 0.5, "익절", True)   # 예외 없이 지나감
        o.trial_note("btTrials", 400)
        o.trial_note("btTrials", 400)
        self.assertEqual(o.state["trialBook"]["btTrials"], 800)
        self.assertEqual(o.state["score"]["total"]["live"]["n"], 1)    # 누적은 됐고 파일만 못 씀
        with open(bb.LOG_FILE, encoding="utf-8") as f:
            self.assertIn("기록 건너뜀", f.read())

    def test_no_report_dir_means_no_files(self):
        o = fake(base_state())
        cb.REPORT_DIR = ""                                             # 지인용 PC
        o.ledger_trade("AAAUSDT", {"side": "long", "usdt": 50.0, "at": 1}, 1.0, 1.0, 0.5, "익절", False)
        self.assertEqual(os.listdir(self.tmp.name), [])


if __name__ == "__main__":
    unittest.main()

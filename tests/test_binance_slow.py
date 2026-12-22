"""느린 추세 방식(BINANCE_SLOW_MODE) 시험 — 네트워크 없이

확인하는 것
- 점수·단계 계산이 bt-lab 실험 21c·21d 의 식과 같은지(따로 쓴 계산과 비교)
- 거래 방식이 모의면 계획만 계산하고 주문은 없는지
- 실제 주문: 오른 종목 롱·내린 종목 숏, 금액 = 총자산 × 비중 줄임 × 단계 ÷ 종목 수, 거래소 비상 손절, 하루 한 번만
- 다음 날 방향이 바뀐 종목만 정리 후 다시 진입, 멈춤 중에는 정리만, 다른 방식의 실보유는 건드리지 않음
- 위험 차단(24시간 낙폭)이 느린 추세 방식에서도 도는지, 규칙 신호는 모의로만 가는지
- 실제 run() 반복문에서 오류 없이 도는지(가짜 거래소)
- 실행: python -m unittest tests/test_binance_slow.py -v   (저장소 최상위에서)
"""
import json
import math
import os
import random
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "bot"))
import binance_bot as bb  # noqa: E402
import chamdom_bot as cb  # noqa: E402
from test_binance_smoke import Clock, Done, SYMS, World  # noqa: E402

E = bb.Engine
DAY = 86400
T0 = 1_797_000_000 // DAY * DAY + 12 * 3600          # 어느 날 UTC 12:00 (고정)
NAMES = ["slow_mode", "slow_on", "slow_warn", "slow_plan", "slow_open", "slow_tick", "slow_note_close", "slow_view",
         "ai_on", "live_on", "ai_equity", "ai_guard", "ai_warn", "arm_stop", "close_live"]


class FixedClock:
    def __init__(self, t=T0):
        self.t = float(t)

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def series(kind, n=100):
    """끝난 날의 종가 n개. up: 하루 걸러 +2% · down: 하루 걸러 -2% · flat: 100·101 번갈아 · wild: +9%/-7% 번갈아(변동성 큼)"""
    c, out = 100.0, []
    for i in range(n):
        if kind == "up":
            c *= 1.02 if i % 2 else 1.0
        elif kind == "down":
            c *= 0.98 if i % 2 else 1.0
        elif kind == "wild":
            c *= 1.09 if i % 2 else 0.93
        else:
            c = 101.0 if i % 2 else 100.0
        out.append(c)
    return out


class FakeLive:
    def __init__(self, px):
        self.px, self.filters = px, {"x": 1}
        self.orders, self.stops, self.cancels = [], [], []
        self.fail_close = set()

    def qty_for(self, sym, usdt, px):
        q = int(usdt / px * 1000) / 1000
        return (q, 0) if q * px >= 5 else (0, 5)

    def prepare(self, sym):
        pass

    def market(self, sym, side, qty, reduce=False):
        if reduce and sym in self.fail_close:
            raise RuntimeError("temporary")
        self.orders.append((sym, side, qty, reduce))
        return self.px[sym], qty

    def round_price(self, sym, px, up=False):
        return round(px, 8)

    def stop_order(self, sym, side, trig):
        self.stops.append((sym, side, trig))
        return len(self.stops)

    def cancel_stops(self, sym):
        self.cancels.append(sym)


class SlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.keep = (cb.REPORT_DIR, bb.get, bb.time, bb.save_state, bb.LOG_FILE, bb.prices, bb.SLOW_MODE, bb.SLOW_SYMS,
                     bb.AI_MODE, bb.AI_GUARD_PCT)
        cb.REPORT_DIR = os.path.join(self.tmp.name, "report")
        bb.LOG_FILE = os.path.join(self.tmp.name, "b.log")
        bb.save_state = lambda st: None
        self.clock = bb.time = FixedClock()
        bb.SLOW_MODE, bb.AI_MODE, bb.AI_GUARD_PCT = True, False, 5.0
        bb.SLOW_SYMS = ("UPUSDT", "DOWNUSDT", "FLATUSDT", "WILDUSDT")
        self.kinds = {"UPUSDT": "up", "DOWNUSDT": "down", "FLATUSDT": "flat", "WILDUSDT": "wild"}
        self.px = {}
        self.calls = []
        bb.get = self.fake_get
        bb.prices = lambda syms: {s: self.px[s] for s in syms if s in self.px}
        self.closes()

    def tearDown(self):
        (cb.REPORT_DIR, bb.get, bb.time, bb.save_state, bb.LOG_FILE, bb.prices, bb.SLOW_MODE, bb.SLOW_SYMS,
         bb.AI_MODE, bb.AI_GUARD_PCT) = self.keep
        self.tmp.cleanup()

    def closes(self):
        self.data = {s: series(k) for s, k in self.kinds.items()}
        for s, c in self.data.items():
            self.px[s] = c[-1]

    def fake_get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        assert path == "/fapi/v1/klines" and params["interval"] == "1d", (path, params)
        c = self.data[params["symbol"]]
        day0 = int(self.clock.time() // DAY) * DAY * 1000
        rows = [[day0 - (len(c) - i) * DAY * 1000, "0", "0", "0", str(v), "1"] for i, v in enumerate(c)]
        rows.append([day0, "0", "0", "0", str(c[-1] * 5), "1"])          # 진행 중인 오늘 봉(엉뚱한 값) — 쓰면 안 됨
        return rows[-int(params.get("limit", 500)):]

    def engine(self, live_new=True, equity=1000.0):
        st = {"positions": {}, "guard": {"streak": 0}, "ruleBook": {}, "liveSkip": {}}
        o = types.SimpleNamespace(state=st, live=FakeLive(self.px), live_new=live_new, cfg={})
        for n in NAMES:
            setattr(o, n, types.MethodType(getattr(E, n), o))
        o.booked = []

        def book_live(sym, p, exit_px, reason, record=True):
            o.state["positions"].pop(sym, None)
            o.booked.append((sym, reason, record))
            if p.get("slow"):
                o.slow_note_close(sym, p, 1.0, 0.5, reason)
        o.book_live = book_live
        o.close_paper = lambda sym, px, why: o.state["positions"].pop(sym, None)
        o.mkt_mark = lambda sym: None
        o.check_exchange = lambda force=False: None
        self.snap(o, equity)
        return o

    def snap(self, o, equity=1000.0):
        o._exsnap = {"balance": equity, "upnl": 0.0, "available": equity, "at": self.clock.time() * 1000}

    # ---------- 계산 ----------
    def test_score_matches_the_backtest_formula(self):
        rng = random.Random(3)
        for _ in range(60):
            c, x = [], 100.0
            drift = rng.uniform(-0.01, 0.01)
            for _i in range(rng.randint(68, 140)):
                x *= 1 + drift + rng.gauss(0, 0.04)
                c.append(x)
            score, sc = bb.slow_score(c)
            # 실험 21c 의 식: 기간(21·30·45·60) x 갈아타는 요일 7가지 = 그 기간의 방향 신호를 최근 7일 각각에서 본 것의 평균
            ref = [(1 if c[-1 - k] > c[-1 - k - look] else -1 if c[-1 - k] < c[-1 - k - look] else 0) for look in (21, 30, 45, 60) for k in range(7)]
            self.assertAlmostEqual(score, sum(ref) / 28.0, places=12)
            r = [c[i] / c[i - 1] - 1 for i in range(len(c) - 30, len(c))]
            m = sum(r) / 30
            vol = math.sqrt(sum((v - m) ** 2 for v in r) / 29) * math.sqrt(365)
            self.assertAlmostEqual(sc, min(1.0, 0.5 / vol), places=12)
        self.assertIsNone(bb.slow_score([100.0] * 67))             # 68일 치가 안 되면 계산하지 않음
        self.assertIsNotNone(bb.slow_score(series("up", 68)))

    def test_level_changes_only_past_the_threshold(self):
        f = bb.slow_level
        self.assertEqual([f(0.30, 0.0), f(0.36, 0.0), f(-0.36, 0.0), f(0.80, 0.5), f(0.86, 0.5), f(0.16, 0.5), f(0.14, 0.5)],
                         [0.0, 0.5, -0.5, 0.5, 1.0, 0.5, 0.0])
        self.assertEqual([f(1.0, 0.0), f(-1.0, 0.0), f(-1.0, 1.0), f(0.9, 1.0), f(0.6, 1.0), f(0.0, 1.0)], [1.0, -1.0, -1.0, 1.0, 0.5, 0.0])

    # ---------- 모의: 계획만 ----------
    def test_paper_mode_only_plans(self):
        o = self.engine(live_new=False)
        o.slow_tick()
        last = o.state["slow"]["last"]
        self.assertFalse(last["live"])
        self.assertEqual({it["symbol"]: it["new"] for it in last["items"]}, {"UPUSDT": 1.0, "DOWNUSDT": -1.0, "FLATUSDT": 0.0, "WILDUSDT": 1.0})
        self.assertEqual(o.live.orders, [])
        self.assertEqual(o.state["positions"], {})
        self.assertTrue(o.state["slow"]["doneKey"].endswith("/plan"))
        n = len(self.calls)
        self.clock.t += 3600
        o.slow_tick()
        self.assertEqual(len(self.calls), n)                       # 같은 날 다시 계산하지 않음
        with open(os.path.join(cb.REPORT_DIR, f"binance_slow_{bb.datetime.now(bb.KST):%Y}.jsonl"), encoding="utf-8") as f:
            self.assertEqual(json.loads(f.readline())["kind"], "plan")
        self.assertFalse(o.slow_view()["on"])

    def test_waits_until_the_daily_bar_has_closed(self):
        self.clock.t = T0 // DAY * DAY + 300                       # UTC 00:05
        o = self.engine()
        o.slow_tick()
        self.assertNotIn("last", o.state.get("slow", {}))
        self.assertEqual(o.live.orders, [])

    # ---------- 실제 주문 ----------
    def test_live_opens_long_up_short_down_with_sizes_and_stops(self):
        o = self.engine()
        o.slow_tick()
        pos = o.state["positions"]
        self.assertEqual(sorted(pos), ["DOWNUSDT", "UPUSDT", "WILDUSDT"])
        self.assertEqual((pos["UPUSDT"]["side"], pos["DOWNUSDT"]["side"]), ("long", "short"))
        for s in pos:
            sc = bb.slow_score(self.data[s])[1]
            self.assertAlmostEqual(pos[s]["usdt"], 1000.0 * sc * 1.0 / 4, delta=self.px[s] * 0.001 + 0.01)   # 총자산 × 비중 줄임 × 단계 ÷ 종목 수
            self.assertTrue(pos[s]["slow"] and pos[s]["live"])
            self.assertGreater(pos[s]["deadline"], self.clock.time() + 3000 * DAY)
        self.assertLess(bb.slow_score(self.data["WILDUSDT"])[1], 0.5)                       # 변동성 큰 종목은 작게
        self.assertEqual(bb.slow_score(self.data["UPUSDT"])[1], 1.0)
        stops = {s: (side, trig) for s, side, trig in o.live.stops}
        buf = bb.EXCHANGE_STOP_BUFFER
        self.assertEqual(stops["UPUSDT"][0], "SELL")
        self.assertAlmostEqual(stops["UPUSDT"][1], self.px["UPUSDT"] * (1 - (30 + buf) / 100), places=4)
        self.assertEqual(stops["DOWNUSDT"][0], "BUY")
        self.assertAlmostEqual(stops["DOWNUSDT"][1], self.px["DOWNUSDT"] * (1 + (30 + buf) / 100), places=4)
        n = len(o.live.orders)
        for _ in range(5):                                         # 같은 날에는 다시 주문하지 않음
            self.clock.t += 1800
            self.snap(o)
            o.slow_tick()
        self.assertEqual(len(o.live.orders), n)
        v = o.slow_view()
        self.assertTrue(v["on"])
        self.assertEqual((v["nLong"], v["nShort"], v["changed"]), (2, 1, 3))

    def test_next_day_only_changed_symbols_are_replaced(self):
        o = self.engine()
        o.slow_tick()
        before = {s: dict(p) for s, p in o.state["positions"].items()}
        o.live.orders.clear()
        self.clock.t += DAY
        self.kinds.update({"UPUSDT": "down", "FLATUSDT": "up"})    # UP 은 내림으로, FLAT 은 오름으로 바뀜
        self.closes()
        self.snap(o)
        o.slow_tick()
        pos = o.state["positions"]
        self.assertEqual(o.booked, [("UPUSDT", "추세 변경", False)])
        self.assertEqual(o.live.orders[0][:2] + (o.live.orders[0][3],), ("UPUSDT", "SELL", True))     # 정리 먼저
        self.assertEqual((pos["UPUSDT"]["side"], pos["FLATUSDT"]["side"]), ("short", "long"))
        self.assertEqual(pos["DOWNUSDT"]["at"], before["DOWNUSDT"]["at"])                              # 안 바뀐 것은 그대로
        self.assertEqual(pos["WILDUSDT"]["qty"], before["WILDUSDT"]["qty"])
        self.assertEqual(sorted(o_[0] for o_ in o.live.orders), ["FLATUSDT", "UPUSDT", "UPUSDT"])
        self.assertEqual(o.state["slow"]["stat"]["n"], 1)
        self.assertIn("단계 +1 → -1", o.state["slow"]["hist"][-1]["out"])

    def test_other_modes_positions_are_left_alone_and_small_amounts_skipped(self):
        o = self.engine(equity=60.0)                               # 60 ÷ 4 = 15 → WILD 는 비중이 줄어 10 USDT 미만
        o.state["positions"]["UPUSDT"] = {"side": "short", "entry": 1.0, "tp": 0.5, "sl": 2.0, "usdt": 10.0, "qty": 10.0, "live": True, "ai": True,
                                          "at": 0, "deadline": 9e12, "rid": None, "desc": "AI"}
        o.slow_tick()
        pos = o.state["positions"]
        self.assertTrue(pos["UPUSDT"].get("ai") and not pos["UPUSDT"].get("slow"))
        self.assertEqual(sorted(s for s, p in pos.items() if p.get("slow")), ["DOWNUSDT"])
        items = {it["symbol"]: it for it in o.state["slow"]["last"]["items"]}
        self.assertEqual(items["UPUSDT"]["skip"], "다른 방식의 실보유가 있음")
        self.assertIn("금액이 작음", items["WILDUSDT"]["did"])
        self.assertEqual(o.booked, [])

    def test_paused_closes_but_does_not_open_then_resumes(self):
        o = self.engine()
        o.slow_tick()
        o.live.orders.clear()
        self.clock.t += DAY
        self.kinds.update({"UPUSDT": "down", "FLATUSDT": "up"})
        self.closes()
        self.snap(o)
        o.state["guard"]["paused"] = True
        o.slow_tick()
        self.assertNotIn("UPUSDT", o.state["positions"])           # 방향이 바뀐 것은 정리
        self.assertNotIn("FLATUSDT", o.state["positions"])         # 새 진입은 안 함
        self.assertTrue(o.state["slow"]["redo"])
        self.clock.t += 3600
        self.snap(o)
        o.slow_tick()                                              # 멈춤 중에는 다시 보지 않음
        self.assertNotIn("FLATUSDT", o.state["positions"])
        o.state["guard"]["paused"] = False
        self.clock.t += 700
        self.snap(o)
        o.slow_tick()
        self.assertEqual((o.state["positions"]["UPUSDT"]["side"], o.state["positions"]["FLATUSDT"]["side"]), ("short", "long"))
        self.assertFalse(o.state["slow"]["redo"])

    def test_failed_close_keeps_position_and_retries(self):
        o = self.engine()
        o.slow_tick()
        self.clock.t += DAY
        self.kinds["UPUSDT"] = "down"
        self.closes()
        self.snap(o)
        o.live.fail_close.add("UPUSDT")
        o.slow_tick()
        self.assertEqual(o.state["positions"]["UPUSDT"]["side"], "long")       # 정리가 안 되면 그대로 두고
        self.assertTrue(o.state["slow"]["redo"])
        o.live.fail_close.clear()
        self.clock.t += 700
        self.snap(o)
        o.slow_tick()                                                          # 10분 뒤 다시
        self.assertEqual(o.state["positions"]["UPUSDT"]["side"], "short")

    def test_guard_closes_everything_and_rule_signals_stay_paper(self):
        o = self.engine()
        o.slow_tick()
        self.assertEqual(len(o.state["positions"]), 3)
        o.ai_guard()
        for eq in (940.0, 940.0):                                  # 서로 다른 조회 2번 연속 -6%
            self.clock.t += 400
            self.snap(o, eq)
            o.ai_guard()
        self.assertEqual(o.state["positions"], {})
        self.assertTrue(o.state["guard"]["paused"])
        self.assertTrue(o.state["slow"]["redo"])
        skips = []
        o.live_skip = lambda why: (skips.append(why), 0)[1]
        self.assertEqual(E.live_ok(o, {"rid": "r", "side": "long"}), 0)
        self.assertEqual(skips, ["느린 추세 방식(설정)"])

    def test_off_does_nothing(self):
        bb.SLOW_MODE = False
        o = self.engine()
        o.slow_tick()
        self.assertEqual((o.live.orders, self.calls), ([], []))
        self.assertFalse(o.slow_view()["mode"])


class SlowWorld(World):
    """일봉(1d) 요청에는 종목별로 정한 흐름을 돌려줌. 나머지는 원래 가짜 거래소"""
    kinds = {SYMS[0]: "up", SYMS[1]: "down", SYMS[2]: "flat"}

    def public(self, path, params):
        if path == "/fapi/v1/klines" and params.get("interval") == "1d":
            c = series(self.kinds[params["symbol"]])
            day0 = int(self.clock.time() // DAY) * DAY * 1000
            rows = [[day0 - (len(c) - i) * DAY * 1000, "0", "0", "0", str(v), "1"] for i, v in enumerate(c)]
            rows.append([day0, "0", "0", "0", str(c[-1]), "1"])
            return rows[-int(params.get("limit", 500)):]
        return super().public(path, params)


class SlowLoopTest(unittest.TestCase):
    def run_loop(self, mode):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        clock = Clock(limit=2100)
        clock.t0 = float(int(clock.t0 // DAY) * DAY + 12 * 3600)   # 오늘 UTC 12:00 으로 고정(00:00~00:10 에 걸리지 않게)
        w = SlowWorld(clock)
        keep = {(m, k): getattr(m, k) for m, k in [
            (bb, "STATE_FILE"), (bb, "LOG_FILE"), (bb, "BASE_DIR"), (bb, "HERE"), (bb, "time"), (bb, "TOP_N"), (bb, "_OWNER"),
            (bb, "check_update"), (bb, "AI_MODE"), (bb, "SLOW_MODE"), (bb, "SLOW_SYMS"),
            (cb, "CONFIG_FILE"), (cb, "SETTINGS_FILE"), (cb, "STATE_FILE"), (cb, "LOG_FILE"), (cb, "REPORT_DIR"), (cb, "time"),
            (cb, "BT_TRIALS"), (bb.requests, "get"), (bb.requests, "post"), (bb.requests, "patch"), (bb.requests, "request")]}
        self.addCleanup(lambda: [setattr(m, k, v) for (m, k), v in keep.items()])
        bb.STATE_FILE, bb.LOG_FILE = os.path.join(d, "binance_state.json"), os.path.join(d, "binance.log")
        bb.BASE_DIR = bb.HERE = d
        cb.CONFIG_FILE, cb.SETTINGS_FILE = os.path.join(d, "bot_config.env"), os.path.join(d, "bot_settings.json")
        cb.STATE_FILE, cb.LOG_FILE = os.path.join(d, "bot_state.json"), os.path.join(d, "bot.log")
        with open(cb.CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write("UPBIT_ACCESS_KEY=x\nUPBIT_SECRET_KEY=x\nFIREBASE_LINK_CODE=x\nBINANCE_API_KEY=k\nBINANCE_SECRET_KEY=s\n"
                    f"BINANCE_TRADE_MODE={mode}\nBINANCE_ORDER_USDT=20\nBINANCE_DAILY_LOSS_USDT=50\nBINANCE_MAX_LIVE=5\n"
                    "BINANCE_AI_MODE=off\nBINANCE_SLOW_MODE=on\n")
        bb.time = cb.time = clock
        bb.TOP_N, cb.BT_TRIALS, bb._OWNER = 3, 15, None
        bb.check_update = lambda: False
        bb.requests.get, bb.requests.post, bb.requests.patch, bb.requests.request = w.get, w.post, w.patch, w.request
        eng = bb.Engine()
        bb.SLOW_SYMS = tuple(SYMS)                                 # 가짜 거래소에 있는 종목으로
        cb.REPORT_DIR = os.path.join(d, "report")
        self.assertTrue(bb.SLOW_MODE)
        with self.assertRaises(Done):
            eng.run()
        with open(bb.LOG_FILE, encoding="utf-8") as f:
            log = f.read()
        self.assertNotIn("Traceback", log)
        self.assertNotIn("이번 점검 실패", log, log[-3000:])
        return eng, w, log

    def test_real_loop_live(self):
        eng, w, log = self.run_loop("live")
        st = eng.state
        mine = {s: p for s, p in st["positions"].items() if p.get("slow")}
        self.assertEqual(sorted(mine), sorted(SYMS[:2]), log[-2500:])
        self.assertEqual((mine[SYMS[0]]["side"], mine[SYMS[1]]["side"]), ("long", "short"))
        slow_orders = [o for o in w.orders if o[0] in SYMS[:2] and not o[3]]
        self.assertEqual(sorted((o[0], o[1]) for o in slow_orders), [(SYMS[0], "BUY"), (SYMS[1], "SELL")])
        self.assertEqual([o for o in w.orders if o[0] == SYMS[2]], [])                 # 방향 없는 종목과 규칙 신호는 실주문 없음
        for s in SYMS[:2]:
            stop = [a for a in w.algo if a[0] == s][-1]
            ratio = stop[2] / mine[s]["entry"]
            self.assertAlmostEqual(ratio, 1 - 0.305 if mine[s]["side"] == "long" else 1 + 0.305, places=2)
        self.assertTrue(st["slow"]["last"]["live"])
        self.assertIn("느린 추세] 점검", log)
        with open(os.path.join(cb.REPORT_DIR, f"binance_slow_{bb.datetime.now(bb.KST):%Y}.jsonl"), encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
        self.assertEqual(rows[-1]["kind"], "run")
        patched = [x for x in w.patches if "slow" in x][-1]["slow"]
        self.assertTrue(patched["on"])
        self.assertEqual((patched["nLong"], patched["nShort"]), (1, 1))

    def test_real_loop_paper_only_plans(self):
        eng, w, log = self.run_loop("paper")
        self.assertEqual([p for p in eng.state["positions"].values() if p.get("slow")], [])
        self.assertEqual([o for o in w.orders], [])
        self.assertIn("계획만 계산", log)
        self.assertFalse(eng.state["slow"]["last"]["live"])


if __name__ == "__main__":
    unittest.main()

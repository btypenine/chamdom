"""바이낸스 엔진 'AI 판단 거래' 오프라인 시험 (설정 BINANCE_AI_MODE=on 일 때만 도는 기능)

- 네트워크 없음: 가짜 거래소·가짜 AI 응답으로 실제 엔진 코드(bot/binance_bot.py)의 AI 함수만 시험
- 확인: 기본 꺼짐이면 아무것도 안 함 / 키가 없으면 시작 안 함 / AI 판단대로 진입·정리 / 잘못된 판단은 실행 안 함 /
        가용 증거금 초과는 줄임 / 진입마다 바깥 손절 / 24시간 낙폭 차단은 2번 연속일 때만·전부 정리·멈춤 / 재개 뒤 다시 잼
- 실행: python -m unittest tests/test_binance_ai.py -v   (저장소 최상위에서)
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "bot"))
import binance_bot as bb  # noqa: E402
import chamdom_bot as cb  # noqa: E402

E = bb.Engine
NAMES = ["slow_mode", "slow_on", "ai_on", "ai_warn", "ai_equity", "ai_guard", "ai_snapshot", "ai_min_orders", "ai_sym_rec", "ai_flow_rec", "ai_prompt", "ai_call", "ai_open", "ai_apply", "ai_tick",
         "ai_note_close", "ai_view", "live_on", "live_ok", "live_skip", "arm_stop", "close_live"]
PX = {"AAAUSDT": 10.0, "BBBUSDT": 20.0, "BTCUSDT": 50000.0, "ETHUSDT": 2500.0}


class Clock:
    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def __getattr__(self, name):
        import time as real
        return getattr(real, name)


class FakeLive:
    """가짜 실계좌: 시장가는 그 가격에 전량 체결, 보호 손절은 기록만"""
    def __init__(self):
        self.filters = {"x": 1}
        self.orders, self.stops, self.cancels = [], [], []
        self.fail_stop = False

    def qty_for(self, sym, usdt, px):
        q = int(usdt / px * 1000) / 1000
        return (q, 0) if q * px >= 5 else (0, 5)

    def prepare(self, sym):
        pass

    def market(self, sym, side, qty, reduce=False):
        self.orders.append((sym, side, qty, reduce))
        return PX[sym], qty

    def round_price(self, sym, px, up=False):
        return round(px, 6)

    def stop_order(self, sym, side, trig):
        if self.fail_stop:
            raise RuntimeError("stop rejected")
        self.stops.append((sym, side, trig))
        return len(self.stops)

    def cancel_stops(self, sym):
        self.cancels.append(sym)


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.text = data, status, json.dumps(data, ensure_ascii=False)[:200]

    def json(self):
        return self._d


def engine(state, key="k", live_new=True):
    o = types.SimpleNamespace(state=state, live=FakeLive(), live_new=live_new, cfg={"ANTHROPIC_API_KEY": key})
    for n in NAMES:
        setattr(o, n, types.MethodType(getattr(E, n), o))
    o.ai_sym_add = E.ai_sym_add
    o.booked = []

    def book_live(sym, p, exit_px, reason, record=True):
        o.state["positions"].pop(sym, None)
        o.booked.append((sym, reason, record))
        if p.get("ai"):
            o.ai_note_close(sym, p, -1.0, -0.5, reason)
    o.book_live = book_live
    o.closed_paper = []
    o.close_paper = lambda sym, px, why: (o.state["positions"].pop(sym, None), o.closed_paper.append((sym, why)))
    o.mkt_mark = lambda sym: None
    o.check_exchange = lambda force=False: None
    return o


def base_state():
    return {"positions": {}, "strategies": {"AAAUSDT": {}, "BBBUSDT": {}}, "ruleBook": {},
            "guard": {"streak": 0, "restUntil": 0, "blockUntil": 0}, "liveSkip": {}}


class AiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.keep = (cb.REPORT_DIR, bb.get, bb.time, bb.save_state, bb.LOG_FILE, bb.requests, bb.prices,
                     bb.AI_MODE, bb.AI_EVERY_MIN, bb.AI_GUARD_PCT, bb.AI_STOP_PCT, bb.AI_STYLE)
        cb.REPORT_DIR = os.path.join(self.tmp.name, "report")
        bb.LOG_FILE = os.path.join(self.tmp.name, "binance.log")
        bb.save_state = lambda s: None
        self.clock = Clock(1_800_000_000.0)
        bb.time = self.clock
        bb.AI_MODE, bb.AI_EVERY_MIN, bb.AI_GUARD_PCT, bb.AI_STOP_PCT = True, 60.0, 5.0, 10.0
        self.answer = {"view": "관망", "actions": [], "notes": "메모"}
        self.posts = []

        def fake_get(path, params=None):
            if path == "/fapi/v1/exchangeInfo":
                return {"symbols": [{"symbol": s, "contractType": "PERPETUAL", "quoteAsset": "USDT", "status": "TRADING"}
                                    for s in ("AAAUSDT", "BBBUSDT", "XRPUSDT")]}
            if path == "/fapi/v1/ticker/24hr":
                return [{"symbol": s, "quoteVolume": "1000"} for s in ("AAAUSDT", "BBBUSDT", "XRPUSDT")]
            if path == "/fapi/v1/premiumIndex":
                return [{"symbol": s, "lastFundingRate": "0.0001"} for s in PX]
            if path == "/fapi/v1/klines":
                p = PX[params["symbol"]]
                return [[i, str(p), str(p * 1.01), str(p * 0.99), str(p), "1", i + 1, "1000"] for i in range(169)]
            return [{"symbol": s, "price": str(p)} for s, p in PX.items()]
        bb.get = fake_get
        bb.prices = lambda syms: {s: PX[s] for s in syms if s in PX}
        test = self

        class FakeRequests:
            @staticmethod
            def post(url, timeout=None, headers=None, json=None):
                test.posts.append({"url": url, "headers": headers, "json": json})
                return Resp({"content": [{"type": "text", "text": "판단:\n" + __import__("json").dumps(test.answer, ensure_ascii=False)}],
                             "usage": {"input_tokens": 1000, "output_tokens": 200}})
        bb.requests = FakeRequests

    def tearDown(self):
        (cb.REPORT_DIR, bb.get, bb.time, bb.save_state, bb.LOG_FILE, bb.requests, bb.prices,
         bb.AI_MODE, bb.AI_EVERY_MIN, bb.AI_GUARD_PCT, bb.AI_STOP_PCT, bb.AI_STYLE) = self.keep
        self.tmp.cleanup()

    def snap(self, o, equity=1000.0, avail=600.0, upnl=0.0):
        o._exsnap = {"at": int(self.clock.time() * 1000), "balance": equity - upnl, "upnl": upnl, "available": avail, "positions": []}

    def rows(self):
        out = []
        for n in sorted(os.listdir(cb.REPORT_DIR)) if os.path.isdir(cb.REPORT_DIR) else []:
            if n.startswith("binance_ai_"):
                with open(os.path.join(cb.REPORT_DIR, n), encoding="utf-8") as f:
                    out += [json.loads(x) for x in f if x.strip()]
        return out

    def test_off_by_default_does_nothing(self):
        bb.AI_MODE = False
        o = engine(base_state())
        self.snap(o)
        o.ai_tick()
        o.ai_guard()
        self.assertEqual(self.posts, [])
        self.assertEqual(o.live.orders, [])
        self.assertFalse(o.ai_view()["on"])

    def test_no_key_keeps_rule_engine(self):
        o = engine(base_state(), key="")
        self.snap(o)
        o.ai_tick()
        self.assertEqual(self.posts, [])
        self.assertFalse(o.ai_on())

    def test_rule_signals_go_paper_while_ai_on(self):
        o = engine(base_state())
        self.assertEqual(o.live_ok({"rid": "r", "side": "short"}), 0)
        self.assertIn("AI 판단 방식(설정)", json.dumps(o.state["liveSkip"], ensure_ascii=False))

    def test_open_and_close_follow_ai(self):
        st = base_state()
        st["positions"]["BBBUSDT"] = {"side": "short", "entry": 21.0, "tp": 1, "sl": 99, "usdt": 42.0, "qty": 2.0, "live": True,
                                      "at": int(self.clock.time() * 1000) - 3600_000, "deadline": 9e12, "rid": "x", "desc": "숏 규칙"}
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "A 강세", "notes": "A를 본다",
                       "actions": [{"do": "close", "symbol": "BBBUSDT", "why": "반등"},
                                   {"do": "open", "symbol": "AAA", "side": "long", "usdt": 100, "why": "돌파"}]}
        o.ai_tick()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["headers"]["x-api-key"], "k")
        self.assertIn(("BBBUSDT", "AI 정리", False), o.booked)
        p = st["positions"]["AAAUSDT"]
        self.assertTrue(p["ai"] and p["live"])
        self.assertAlmostEqual(p["usdt"], 100.0, places=1)
        self.assertAlmostEqual(p["sl"], 9.0)                      # 진입가 10 → 바깥 손절 -10%
        self.assertEqual(len(o.live.stops), 1)
        self.assertLess(o.live.stops[0][2], 9.0)                  # 거래소 손절은 그보다 여유폭만큼 더 바깥
        self.assertEqual(st["ai"]["notes"], "A를 본다")
        self.assertEqual(st["ai"]["tok"], {"calls": 1, "in": 1000, "out": 200})
        row = self.rows()[-1]
        self.assertEqual(row["kind"], "decision")
        self.assertEqual([x["do"] for x in row["done"]], ["close", "open"])
        self.assertTrue(row["done"][1]["row"].startswith("AAA,10,"))   # 장부에는 AI가 본 시세 표 줄도 남김
        self.assertIn(row["done"][1]["row"], self.posts[0]["json"]["messages"][0]["content"])
        self.assertNotIn("row", row["done"][0])
        self.assertNotIn("row", st["ai"]["last"]["done"][1])      # 화면 기록에는 안 넣음
        o.ai_tick()                                               # 간격 안에는 다시 부르지 않음
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(st["ai"]["log"][-1], st["ai"]["last"])   # 화면의 '판단 기록'에 남음
        self.assertEqual(len(st["ai"]["acts"]), 1)
        v = o.ai_view()
        self.assertEqual(v["log"][-1]["done"][1]["why"], "돌파")
        self.assertEqual(v["acts"][-1]["view"], "A 강세")
        self.assertEqual(v["notes"], "A를 본다")

    def test_watch_only_decisions_do_not_push_out_trades(self):
        st = base_state()
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "진입", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "why": "근거"}]}
        o.ai_tick()
        for i in range(60):                                       # 그 뒤 관망만 60번
            self.clock.t += 3600
            self.snap(o)
            self.answer = {"view": f"관망 {i}", "actions": []}
            o.ai_tick()
        self.assertEqual(len(st["ai"]["log"]), 40)                # 최근 판단은 40개까지만
        self.assertEqual(st["ai"]["log"][-1]["view"], "관망 59")
        self.assertEqual([x["view"] for x in st["ai"]["acts"]], ["진입"])   # 사고판 판단은 따로 남아 있음
        self.assertEqual(len(o.ai_view()["log"]), 16)

    def test_ai_sets_tp_sl_hold_and_bad_values_fall_back(self):
        st = base_state()
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "두 자리", "actions": [
            {"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "tp": 0.8, "sl": 1.2, "holdMin": 90, "why": "짧게"},
            {"do": "open", "symbol": "BBBUSDT", "side": "short", "usdt": 50, "tp": 0.05, "sl": 40, "holdMin": 3, "why": "범위 밖 값"}]}
        o.ai_tick()
        a, b = st["positions"]["AAAUSDT"], st["positions"]["BBBUSDT"]
        self.assertAlmostEqual(a["tp"], 10.0 * 1.008)
        self.assertAlmostEqual(a["sl"], 10.0 * 0.988)
        self.assertEqual(a["deadline"], int(self.clock.time() + 90 * 60))
        self.assertIn("익절+0.8% / 손절-1.2% / 최대90분", a["desc"])
        self.assertAlmostEqual(dict((s, t) for s, _, t in o.live.stops)["AAAUSDT"], 10.0 * (1 - 0.017), places=5)   # 거래소 손절 = 1.2% + 여유 0.5%p
        self.assertLess(b["tp"], 1)                                # 범위 밖 익절 → 익절선 없음(AI가 직접 정리)
        self.assertAlmostEqual(b["sl"], 20.0 * 1.10)               # 범위 밖 손절 → 설정의 바깥 손절 10%
        self.assertGreater(b["deadline"], self.clock.time() + 29 * 86400)
        d = st["ai"]["last"]["done"]
        self.assertEqual((d[0]["tp"], d[0]["sl"]), (0.8, 1.2))
        self.assertNotIn("tp", d[1])
        self.snap(o)
        pos = {x["symbol"]: x for x in o.ai_snapshot()["positions"]}
        self.assertAlmostEqual(pos["AAAUSDT"]["tpPx"], 10.08)
        self.assertEqual(pos["AAAUSDT"]["leftMin"], 90)
        self.assertIsNone(pos["BBBUSDT"]["tpPx"])

    def test_set_changes_only_ai_positions_and_only_sane_prices(self):
        st = base_state()
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "tp": 2, "sl": 2, "why": "x"}]}
        o.ai_tick()
        st["positions"]["BBBUSDT"] = {"side": "short", "entry": 20.0, "tp": 19.4, "sl": 21.0, "usdt": 50.0, "qty": 2.5, "live": True,
                                      "at": int(self.clock.time() * 1000), "deadline": 9e12, "rid": "r", "desc": "규칙"}
        PX["AAAUSDT"] = 10.1                                       # 롱이 +1% 이익 중
        try:
            self.clock.t += 3600
            self.snap(o)
            self.answer = {"view": "", "actions": [
                {"do": "set", "symbol": "AAAUSDT", "tpPx": 10.15, "slPx": 10.03, "why": "수익 지키기"},
                {"do": "set", "symbol": "BBBUSDT", "tpPx": 19.9, "why": "규칙 포지션은 안 됨"}]}
            o.ai_tick()
            a = st["positions"]["AAAUSDT"]
            self.assertEqual((a["tp"], a["sl"]), (10.15, 10.03))       # 손절가가 진입가 위 = 수익 지킴
            self.assertEqual(st["positions"]["BBBUSDT"]["tp"], 19.4)
            self.assertEqual(st["ai"]["last"]["done"][0]["do"], "set")
            self.assertEqual(st["ai"]["last"]["skipped"][0]["why"], "AI가 연 실보유 없음")
            self.assertEqual(len(o.live.stops), 1)                     # 거래소 손절은 처음 자리 그대로
            self.clock.t += 3600
            self.snap(o)
            self.answer = {"view": "", "actions": [
                {"do": "set", "symbol": "AAAUSDT", "tpPx": 9.9, "slPx": 10.5, "why": "방향이 틀린 값"},
                {"do": "set", "symbol": "AAAUSDT", "slPx": 5.0, "why": "거래소 손절보다 바깥"}]}
            o.ai_tick()
            self.assertEqual((a["tp"], a["sl"]), (10.15, 10.03))
            self.assertEqual(len(st["ai"]["last"]["skipped"]), 2)
        finally:
            PX["AAAUSDT"] = 10.0

    def test_set_can_extend_the_remaining_hold_time(self):
        st = base_state()
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "tp": 2, "sl": 2, "holdMin": 120, "why": "x"}]}
        o.ai_tick()
        a = st["positions"]["AAAUSDT"]
        first, keep = a["deadline"], (a["tp"], a["sl"], a["at"], a["entry"])

        def ask(**kw):
            self.clock.t += 3600
            self.snap(o)
            self.answer = {"view": "", "actions": [{"do": "set", "symbol": "AAAUSDT", "why": "이어 감", **kw}]}
            o.ai_tick()
            return st["ai"]["last"]
        last = ask(holdMin=90)
        self.assertEqual(a["deadline"], int(self.clock.t) + 5400)  # 지금부터 90분으로 다시 정함
        self.assertEqual(last["done"][0]["holdMin"], 90)
        self.assertEqual((a["tp"], a["sl"], a["at"], a["entry"]), keep)   # 시간만 바뀌고 익절·손절·진입 기록은 그대로
        self.assertEqual(len(o.live.stops), 1)                     # 거래소 손절도 처음 자리 그대로
        now = a["deadline"]
        self.assertGreater(now, first)
        for bad in (5, -30, "x", float("nan"), 10 ** 9):           # 범위 밖·숫자가 아닌 값은 바꾸지 않음
            last = ask(holdMin=bad)
            self.assertEqual(a["deadline"], now)
            self.assertIn("보유 시간", last["skipped"][0]["why"])
        ask(slPx=9.9)                                              # holdMin 을 안 주면 예전과 같음
        self.assertEqual((a["sl"], a["deadline"]), (9.9, now))
        a["at"] = int((self.clock.t + 3600 - bb.AI_MAX_HOLD_DAYS * 86400 + 1800) * 1000)
        ask(holdMin=600)                                           # 이어 가도 진입 뒤 최대 보유 일수까지만
        self.assertAlmostEqual(a["deadline"], self.clock.t + 1800, delta=2)

    def test_style_changes_the_instructions_and_table_has_15m_flow(self):
        o = engine(base_state())
        self.snap(o)
        snap = o.ai_snapshot()
        row = [r for r in snap["rows"] if r.startswith("AAA,")][0].split(",")
        self.assertEqual(len(row), 11)
        self.assertEqual(len(row[2].split("/")), 5)                # 15분봉 4개 + 진행 중인 봉
        bb.AI_STYLE = "active"
        sys_a, user = o.ai_prompt(snap)
        self.assertIn("작은 수익을 여러 번", sys_a)
        self.assertIn('"tp":0.8', sys_a)
        self.assertNotIn("근거가 약하면 쉰다", sys_a)
        self.assertIn("5%", sys_a)                                 # 위험 차단은 그대로 알림
        self.assertIn("최근 15분봉", user)
        self.assertEqual([v.split(":")[0] for v in row[3:7]], ["1h", "4h", "24h", "7d"])   # 등락 4칸은 줄마다 이름표가 붙음(칸을 잘못 읽지 않게)
        self.assertIn("1시간%(1h:),4시간%(4h:),24시간%(24h:),7일%(7d:)", user)
        bb.AI_STYLE = "careful"
        sys_c, _ = o.ai_prompt(snap)
        self.assertIn("근거가 약하면 쉰다", sys_c)
        self.assertNotIn("작은 수익을 여러 번", sys_c)
        self.assertEqual(o.ai_view()["style"], "careful")

    def test_1h_and_4h_change_cover_full_hours_not_since_the_hour(self):
        """정시 직후에 판단해도 1시간%·4시간%는 실제 60분·4시간 넘는 구간이어야 함(예전에는 정시 이후 몇 분치가 적힘)"""
        base = bb.get
        c15 = [8.0] + [9.0] * 11 + [9.5, 9.6, 9.7, 9.8, 9.9, 10.0]   # 4시간 전 8.0 → 1시간 전 9.5 → 지금 10.0
        fail = {"on": False}

        def g(path, params=None):
            if path == "/fapi/v1/klines" and params["symbol"] == "AAAUSDT":
                if params["interval"] == "15m":
                    if fail["on"]:
                        raise RuntimeError("15분봉 실패")
                    return [[i, "0", "0", "0", str(v), "1", i + 1, "1"] for i, v in enumerate(c15[-params["limit"]:])]
                cl = [8.0] * 165 + [9.0, 9.0, 9.9, 10.0]               # 1시간봉: 직전 정시 종가 9.9 → 정시 이후 +1.0%뿐
                return [[i, str(v), str(v * 1.01), str(v * 0.99), str(v), "1", i + 1, "1000"] for i, v in enumerate(cl)]
            return base(path, params)
        bb.get = g
        o = engine(base_state())
        self.snap(o)
        row = lambda: [r for r in o.ai_snapshot()["rows"] if r.startswith("AAA,")][0].split(",")
        x = row()
        self.assertEqual((x[3], x[4]), ("1h:+5.3", "4h:+25.0"))
        acc = 1.0
        for v in x[2].split("/"):
            acc *= 1 + float(v) / 100
        self.assertAlmostEqual((acc - 1) * 100, float(x[3].split(":")[1]), delta=0.3)  # 옆 칸의 15분봉 5개를 이은 값과 맞음
        c15 = c15[-10:]                                                 # 15분봉이 짧으면 4시간%는 1시간봉 값으로
        self.assertEqual((row()[3], row()[4]), ("1h:+5.3", "4h:+25.0"))
        fail["on"] = True                                               # 15분봉을 못 구해도 줄은 그대로 나옴
        x = row()
        self.assertEqual((len(x), x[2], x[3]), (11, "-", "1h:+1.0"))

    def test_min_order_is_told_only_when_above_ai_minimum(self):
        o = engine(base_state())
        self.snap(o)
        self.assertEqual(o.ai_snapshot()["minOrder"], {})          # 단위 정보를 못 구해도 판단은 그대로
        _, user = o.ai_prompt(o.ai_snapshot())
        self.assertNotIn("최소 진입 금액이 더 큰", user)
        live = bb.Live("k", "s")
        live.filters = {"AAAUSDT": {"step": 0.001, "minQty": 0.001, "minNotional": 20.0},
                        "BBBUSDT": {"step": 0.001, "minQty": 0.001, "minNotional": 5.0}}
        o.live = live
        snap = o.ai_snapshot()
        self.assertEqual(list(snap["minOrder"]), ["AAAUSDT"])
        need = snap["minOrder"]["AAAUSDT"]
        self.assertGreaterEqual(need, 20)
        self.assertGreater(live.qty_for("AAAUSDT", need, PX["AAAUSDT"])[0], 0)   # 알려 준 금액이면 실제로 주문이 됨
        _, user = o.ai_prompt(snap)
        self.assertIn(f"실행되지 않음): AAA {need}\n시세 표", user)

    def test_symbol_record_comes_from_ledger_then_grows(self):
        o = engine(base_state())
        self.snap(o)
        row = lambda sym, side, pct, live=True, desc="AI 판단 / 익절+1%: 근거": json.dumps(
            {"live": live, "symbol": sym, "side": side, "pct": pct, "desc": desc}, ensure_ascii=False, separators=(",", ":"))
        os.makedirs(cb.REPORT_DIR, exist_ok=True)
        with open(os.path.join(cb.REPORT_DIR, "binance_trades_2026-12.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join([row("AAAUSDT", "short", -1.26), row("AAAUSDT", "short", 1.21), row("AAAUSDT", "long", 0.5),
                               row("AAAUSDT", "short", 9.0, live=False), row("BBBUSDT", "long", 3.0, desc="규칙 롱"),
                               row("ZZZUSDT", "long", 1.0), '{"desc":"AI 판단 / 깨진 줄']) + "\n")
        snap = o.ai_snapshot()
        self.assertEqual(snap["symRec"], {"AAAUSDT": {"short": [2, 1, -0.05], "long": [1, 1, 0.5]}})   # 모의·규칙·표에 없는 종목은 빠짐
        _, user = o.ai_prompt(snap)
        self.assertIn("장부 기준): AAA 롱 1회 1승 +0.5% 숏 2회 1승 -0.1%\n\n네 메모", user.replace("-0.0%", "-0.1%"))
        p = {"side": "short", "usdt": 10.0, "at": int(self.clock.time() * 1000)}
        o.ai_note_close("AAAUSDT", p, -4.77, -0.5, "손절")
        self.assertEqual(o.ai_sym_rec()["AAAUSDT"]["short"], [3, 1, -4.82])      # 장부를 다시 읽지 않고 한 번만 더함

    def test_symbol_record_missing_ledger_is_harmless(self):
        o = engine(base_state())
        self.snap(o)
        o.ai_note_close("AAAUSDT", {"side": "long", "usdt": 10.0, "at": int(self.clock.time() * 1000)}, 1.0, 0.1, "익절")
        self.assertNotIn("symRec", o.state["ai"])                  # 장부에서 채우기 전 청산은 장부 몫(두 번 세지 않음)
        snap = o.ai_snapshot()
        self.assertEqual(snap["symRec"], {})
        self.assertNotIn("종목별 네 누적 성적", o.ai_prompt(snap)[1])

    def test_flow_record_joins_entry_row_and_trade(self):
        o = engine(base_state())
        self.snap(o)
        t0 = 1797500000000

        def trade(sym, side, pct, at, **kw):
            return json.dumps({"live": True, "symbol": sym, "side": side, "pct": pct, "openAt": at, "desc": "AI 판단 / 손절-1%: x", **kw}, ensure_ascii=False)

        def judged(at, *opens):
            return json.dumps({"at": at, "done": [{"do": "open", "symbol": s, "side": d, "row": row} for s, d, row in opens]}, ensure_ascii=False)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(bb.cb, "REPORT_DIR", d):
            with open(os.path.join(d, "binance_ai_2026-12.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join([
                    judged(t0, ("AAAUSDT", "short", "AAA,10,+0.1/-0.2,1h:-1.0,4h:-3.0,24h:+1.0"), ("BBBUSDT", "short", "BBB,5,-,1h:-2.4,4h:-3.0")),
                    judged(t0 + 900000, ("AAAUSDT", "short", "AAA,10,-,1h:-0.9,4h:-3.0"), ("BBBUSDT", "long", "BBB,5,-,1h:+0.0,4h:-3.0")),
                    judged(t0 + 1800000, ("CCCUSDT", "long", "CCC,5,-,+1.5,-3.0")), '{"row" 깨진 줄']) + "\n")
            with open(os.path.join(d, "binance_trades_2026-12.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join([
                    trade("AAAUSDT", "short", -1.1, t0 - 20000), trade("BBBUSDT", "short", 0.7, t0 - 10000),
                    trade("AAAUSDT", "short", 0.8, t0 + 890000), trade("BBBUSDT", "long", -0.5, t0 + 895000),
                    trade("AAAUSDT", "short", 9.0, t0, live=False), trade("AAAUSDT", "short", 9.0, t0, desc="규칙 숏"),
                    trade("CCCUSDT", "long", 9.0, t0 + 1800000),                # 이름표 없는 예전 줄
                    trade("AAAUSDT", "short", 9.0, t0 + 400000)]) + "\n")       # 맞는 판단이 없는 거래
            snap = o.ai_snapshot()
        self.assertEqual(snap["flowRec"], {"short": {0: [2, 1, -0.4, 1], 1: [1, 1, 0.8, 1]}, "long": {2: [1, 0, -0.5, 1]}})
        _, user = o.ai_prompt(snap)
        self.assertIn("롱 0~+1 1회 0승 -0.50%(판단 1번) · 숏 -1 이하 2회 1승 -0.20%(판단 1번), -1~0 1회 1승 +0.80%(판단 1번)\n\n네 메모", user)

    def test_flow_record_adds_recent_only_when_enough(self):
        o = engine(base_state())
        self.snap(o)
        t0, n = 1797500000000, bb.AI_FLOW_RECENT

        def files(d, pcts):
            with open(os.path.join(d, "binance_ai_2026-12.jsonl"), "w", encoding="utf-8") as f:
                for i in range(len(pcts)):
                    f.write(json.dumps({"at": t0 + i * 900000, "done": [{"do": "open", "symbol": "AAAUSDT", "side": "short", "row": "AAA,10,-,1h:-0.5,4h:-1.0"}]}) + "\n")
            with open(os.path.join(d, "binance_trades_2026-12.jsonl"), "w", encoding="utf-8") as f:
                for i, p in enumerate(pcts):
                    f.write(json.dumps({"live": True, "symbol": "AAAUSDT", "side": "short", "pct": p, "openAt": t0 + i * 900000, "desc": "AI 판단 / x"}, ensure_ascii=False) + "\n")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(bb.cb, "REPORT_DIR", d):
            files(d, [-0.5] * n)                                   # 딱 그 수면 누적과 같은 값이라 붙이지 않음
            self.assertEqual(o.ai_flow_rec(), {"short": {1: [n, 0, -0.5 * n, n]}})
            files(d, [1.0] * 10 + [-0.5] * n)                      # 예전에 벌고 요즘 잃는 자리
            snap = o.ai_snapshot()
        self.assertEqual(snap["flowRec"], {"short": {1: [n + 10, 10, 10 - 0.5 * n, n + 10, [n, 0, -0.5 * n, n]]}})
        self.assertIn(f"-1~0 {n + 10}회 10승 {(10 - 0.5 * n) / (n + 10):+.2f}%(판단 {n + 10}번) → 그중 최근 {n}회 0승 -0.50%(판단 {n}번)\n\n네 메모", o.ai_prompt(snap)[1])

    def test_flow_record_missing_or_broken_is_harmless(self):
        o = engine(base_state())
        self.snap(o)
        snap = o.ai_snapshot()
        self.assertEqual(snap["flowRec"], {})
        self.assertNotIn("구간별 네 누적 성적", o.ai_prompt(snap)[1])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(bb.cb, "REPORT_DIR", d), mock.patch.object(bb.os, "listdir", side_effect=OSError("x")):
            self.assertEqual(o.ai_flow_rec(), {})

    def test_bad_actions_are_not_executed(self):
        st = base_state()
        st["positions"]["AAAUSDT"] = {"side": "long", "entry": 10.0, "tp": 1e9, "sl": 9, "usdt": 50.0, "qty": 5.0, "live": True, "ai": True,
                                      "at": int(self.clock.time() * 1000), "deadline": 9e12, "rid": None, "desc": "AI"}
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "", "actions": [
            {"do": "open", "symbol": "ZZZUSDT", "side": "long", "usdt": 50, "why": "대상 밖"},
            {"do": "open", "symbol": "XRPUSDT", "side": "long", "usdt": 50, "why": "보호 코인"},
            {"do": "open", "symbol": "BTCUSDT", "side": "long", "usdt": 50, "why": "표에는 있지만 대상 밖(흐름 참고용)"},
            {"do": "open", "symbol": "BBBUSDT", "side": "up", "usdt": 50, "why": "방향 이상"},
            {"do": "open", "symbol": "BBBUSDT", "side": "long", "usdt": "많이", "why": "금액 이상"},
            {"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "why": "이미 보유"},
            {"do": "close", "symbol": "CCCUSDT", "why": "없는 종목"},
            "엉뚱한 값", {"do": "leverage", "x": 20}]}
        o.ai_tick()
        self.assertEqual(o.live.orders, [])
        self.assertEqual(len(st["ai"]["last"]["skipped"]), 7)
        self.assertEqual(st["ai"]["last"]["done"], [])

    def test_amount_is_capped_by_available_margin(self):
        o = engine(base_state())
        self.snap(o, avail=100.0)
        self.answer = {"view": "", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "short", "usdt": 5000, "why": "크게"},
                                               {"do": "open", "symbol": "BBBUSDT", "side": "short", "usdt": 5000, "why": "또"}]}
        o.ai_tick()
        self.assertLessEqual(o.state["positions"]["AAAUSDT"]["usdt"], 97.0)
        self.assertNotIn("BBBUSDT", o.state["positions"])        # 남은 증거금이 없어 두 번째는 안 들어감
        self.assertEqual(o.state["ai"]["last"]["skipped"][0]["why"], "가용 증거금 부족")

    def test_too_small_amount_is_not_called_margin_shortage(self):
        o = engine(base_state())
        self.snap(o, avail=700.0)
        self.answer = {"view": "", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "short", "usdt": 9, "why": "소액"}]}
        o.ai_tick()
        self.assertEqual(o.live.orders, [])                      # 최소 금액 미만은 지금처럼 주문하지 않음
        self.assertEqual(o.state["ai"]["last"]["skipped"][0]["why"], "요청 9 USDT가 최소 10 USDT 미만")

    def test_paused_blocks_new_entries(self):
        st = base_state()
        st["guard"]["paused"] = True
        o = engine(st)
        self.snap(o)
        self.answer = {"view": "", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "why": "x"}]}
        o.ai_tick()
        self.assertEqual(o.live.orders, [])

    def test_stop_failure_closes_right_away(self):
        o = engine(base_state())
        o.live.fail_stop = True
        self.snap(o)
        self.answer = {"view": "", "actions": [{"do": "open", "symbol": "AAAUSDT", "side": "long", "usdt": 50, "why": "x"}]}
        o.ai_tick()
        self.assertNotIn("AAAUSDT", o.state["positions"])
        self.assertTrue(any(r == "보호 손절 실패로 즉시 정리" for _, r, _ in o.booked))

    def test_bad_answer_changes_nothing(self):
        o = engine(base_state())
        self.snap(o)

        class Broken:
            @staticmethod
            def post(url, timeout=None, headers=None, json=None):
                return Resp({"content": [{"type": "text", "text": "지금은 잘 모르겠습니다"}], "usage": {}})
        bb.requests = Broken
        with self.assertRaises(RuntimeError):
            o.ai_tick()
        self.assertEqual(o.live.orders, [])
        self.clock.t += 60
        bb.requests = type("X", (), {"post": staticmethod(lambda *a, **k: (_ for _ in ()).throw(AssertionError("다시 부르면 안 됨")))})
        o.ai_tick()                                               # 실패 뒤 5분 안에는 다시 부르지 않음

    def test_cut_answer_is_not_used_and_cap_is_raised(self):
        o = engine(base_state())
        self.snap(o)
        sent = []

        class Cut:
            @staticmethod
            def post(url, timeout=None, headers=None, json=None):
                sent.append(json)
                return Resp({"content": [{"type": "text", "text": '{"view": "x", "actions": [{"do": "open", "symbol": "BTCUSDT", "side": "long", "usdt": 50}]}'}],
                             "stop_reason": "max_tokens", "usage": {"input_tokens": 10, "output_tokens": bb.AI_MAX_TOKENS}})
        bb.requests = Cut
        with self.assertRaises(RuntimeError):
            o.ai_tick()
        self.assertEqual(o.live.orders, [])                       # 잘린 답은 형식이 맞아 보여도 실행하지 않음
        self.assertEqual(o.state["ai"]["tok"]["cut"], 1)
        self.assertEqual(o.state["ai"]["tok"]["out"], bb.AI_MAX_TOKENS)  # 사용량은 그대로 셈
        self.assertGreaterEqual(sent[0]["max_tokens"], 6000)

    def test_guard_needs_two_readings_then_closes_all_and_pauses(self):
        st = base_state()
        for s, side in (("AAAUSDT", "long"), ("BBBUSDT", "short")):
            st["positions"][s] = {"side": side, "entry": PX[s], "tp": 1e9 if side == "long" else 0.0001, "sl": 1, "usdt": 100.0, "qty": 1.0,
                                  "live": True, "ai": True, "at": int(self.clock.time() * 1000), "deadline": 9e12, "rid": None, "desc": "AI"}
        st["positions"]["CCCUSDT"] = {"side": "long", "entry": 5.0, "live": False}       # 모의 포지션은 건드리지 않음
        o = engine(st)
        self.snap(o, equity=1000.0)
        o.ai_guard()
        self.clock.t += 600
        self.snap(o, equity=960.0)                                # -4%: 한도 안
        o.ai_guard()
        self.assertFalse(st["guard"].get("paused"))
        self.clock.t += 60
        self.snap(o, equity=940.0)                                # -6%: 첫 번째
        o.ai_guard()
        o.ai_guard()                                              # 같은 조회를 다시 봐도 세지 않음
        self.assertFalse(st["guard"].get("paused"))
        self.assertEqual(o.live.orders, [])
        self.clock.t += 60
        self.snap(o, equity=941.0)                                # 두 번째 조회도 한도 밖 → 발동
        o.ai_guard()
        self.assertTrue(st["guard"]["paused"])
        self.assertIn("24시간 총자산", st["guard"]["pausedWhy"])
        self.assertEqual(sorted(s for s, _, _, r in o.live.orders if r), ["AAAUSDT", "BBBUSDT"])
        self.assertEqual(list(st["positions"]), ["CCCUSDT"])
        self.assertEqual(self.rows()[-1]["kind"], "guard")
        self.assertTrue(st["ai"]["log"][-1]["guard"])             # 판단 기록에도 위험 차단이 남음
        self.assertEqual(sorted(x["symbol"] for x in st["ai"]["acts"][-1]["done"]), ["AAAUSDT", "BBBUSDT"])
        st["guard"]["paused"] = False                             # 대표님이 '거래 재개'
        self.clock.t += 60
        self.snap(o, equity=941.0)
        o.ai_guard()
        o.ai_guard()
        self.assertFalse(st["guard"]["paused"])                   # 재개 뒤에는 지금 총자산부터 다시 잼
        self.assertEqual(st["ai"]["drop24"], 0.0)

    def test_guard_ignores_stale_or_failed_account_reads(self):
        o = engine(base_state())
        self.snap(o, equity=1000.0)
        o.ai_guard()
        self.clock.t += 60
        o._exsnap = {"at": int(self.clock.time() * 1000), "balance": 0.0, "upnl": 0.0, "available": 0, "err": "timeout"}
        o.ai_guard()
        o._exsnap = {"at": int((self.clock.time() - 3600) * 1000), "balance": 10.0, "upnl": 0.0, "available": 0}
        o.ai_guard()
        self.assertFalse(o.state["guard"].get("paused"))

    def test_prompt_states_the_fixed_limits(self):
        o = engine(base_state())
        self.snap(o)
        system, user = o.ai_prompt(o.ai_snapshot())
        self.assertIn("-10%", system)
        self.assertIn("5% 넘게", system)
        self.assertIn("AAA,10", user)
        self.assertIn("BTC, ETH 을(를) 뺀 전부", user)
        self.assertEqual(o.ai_snapshot()["tradable"], ["AAAUSDT", "BBBUSDT"])
        self.assertIn("가용 증거금 600", user)

    def test_settings_registered_with_safe_defaults(self):
        for k in ("BINANCE_AI_MODE", "BINANCE_AI_MODEL", "BINANCE_AI_EVERY_MIN", "BINANCE_AI_GUARD_PCT", "BINANCE_AI_STOP_PCT"):
            self.assertIn(k, cb.APP_SETTINGS)
        self.assertEqual(self.keep[7], False)                     # 모듈 기본값: 꺼짐


if __name__ == "__main__":
    unittest.main()

"""채점표 도구(tools/chamdom_score.py) 오프라인 시험 — 장부 파일을 읽어 표로 만드는 읽기 전용 도구

실행: python -m unittest tests/test_score_tool.py -v   (저장소 최상위에서)
"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import chamdom_score as cs  # noqa: E402


def write(folder, name, rows):
    with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


class ScoreToolTest(unittest.TestCase):
    def test_score_splits_market_share(self):
        trades = [
            {"live": True, "side": "short", "day": "2026-12-03", "pnl": 3.0, "fee": 0.1, "fund": 0.0, "mktBtc": 2.0, "mktIdx": 2.5},
            {"live": True, "side": "short", "day": "2026-12-03", "pnl": 1.0, "fee": 0.1, "fund": 0.0, "mktBtc": 2.0, "mktIdx": 1.5},
            {"live": True, "side": "long", "day": "2026-12-04", "pnl": -2.0, "fee": 0.1, "fund": 0.0, "mktBtc": -1.0, "mktIdx": -1.0},
            {"live": True, "side": "long", "day": "2026-12-04", "pnl": 5.0, "fee": 0.1, "fund": 0.0, "mktBtc": None, "mktIdx": None},
            {"live": False, "side": "short", "day": "2026-12-04", "pnl": 9.0, "fee": 0.2, "mktBtc": 1.0, "mktIdx": 1.0},
        ]
        s = cs.score(trades, live=True)
        self.assertEqual((s["n"], s["nMkt"]), (4, 3))
        self.assertAlmostEqual(s["pnl"], 7.0)
        self.assertAlmostEqual(s["pnlMkt"] - s["mktBtc"], -1.0)        # 2 - 3 = 시장 몫을 빼면 마이너스
        self.assertAlmostEqual(s["side"]["short"]["pnlMkt"] - s["side"]["short"]["mktIdx"], 0.0)
        self.assertAlmostEqual(s["days"]["2026-12-03"]["resBtc"], 0.0)
        self.assertEqual(cs.score(trades, live=False)["n"], 1)

    def test_regime_table_and_reconcile(self):
        days = [{"day": "d1", "btcChgPct": -5.0, "live": {"n": 10, "pnl": 30.0, "pnlMkt": 30.0, "mktBtc": 28.0, "fee": 1.0}},
                {"day": "d2", "btcChgPct": 4.0, "live": {"n": 8, "pnl": -20.0, "pnlMkt": -20.0, "mktBtc": -15.0, "fee": 0.8}},
                {"day": "d3", "btcChgPct": 0.2, "live": {"n": 5, "pnl": 1.0, "pnlMkt": 1.0, "mktBtc": 0.0, "fee": 0.5}},
                {"day": "d4", "btcChgPct": None, "live": {"n": 1, "pnl": 9.0}}]
        t = {r["name"]: r for r in cs.regime_table(days)}
        self.assertEqual(t["급락 (-3% 이하)"]["days"], 1)
        self.assertAlmostEqual(t["급락 (-3% 이하)"]["res"], 2.0)
        self.assertEqual(t["급등 (+3% 이상)"]["worst"], -20.0)
        self.assertEqual(t["하락 (-3~-1%)"]["days"], 0)
        self.assertAlmostEqual(t["횡보 (-1~+1%)"]["xCost"], 3.0)       # (1 + 0.5) / 0.5
        rec = cs.reconcile([{"live": True, "day": "d1", "pnl": 30.0}],
                           [{"day": "d1", "sum": {"REALIZED_PNL": 31.5, "COMMISSION": -1.2, "FUNDING_FEE": -0.4, "TRANSFER": 100}}])
        self.assertAlmostEqual(rec[0]["diff"], -0.3)
        self.assertEqual(rec[0]["other"], {"TRANSFER": 100})

    def test_from_log_pairs_entries_and_exits(self):
        lines = [
            "[12-03 20:30:49] [바이낸스] [모의 진입] BILLUSDT 롱 100 USDT @ 0.00478396 · 익절 0.00488633 · 손절 0.00454476 · 롱 볼린저하단",
            "[12-03 20:51:22] [바이낸스] [모의 청산] BILLUSDT 롱 +2.45% (+2.45 USDT, 익절) · 누적 738회 거래당 +0.190%",
            "[12-03 21:00:42] [바이낸스] ★[실주문 진입] AKEUSDT 숏 119189.0 (99.9 USDT · 이익 확률 92%) @ 0.000838 · 익절 0.000812022 · 손절 0.0008799",
            "[12-03 21:06:05] [바이낸스] ★[실주문 청산] AKEUSDT 숏 +3.61% (+3.61 USDT, 익절) · 오늘 실주문 23회 +36.10 USDT · 이번 달 +51.94 USDT",
            "[12-04 08:59:00] [바이낸스] ★[실주문 청산] ZECUSDT 숏 -5.03% (-1.74 USDT, 거래소 보호 손절(실제 체결가)) · 오늘 실주문 24회 +34.36 USDT",
            "[01-02 10:00:00] [바이낸스] [모의 청산] XUSDT 숏 +1.00% (+1.00 USDT, 익절) · 누적 1회 거래당 +1.000%",
        ]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "binance.log")
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            rows = cs.from_log(p, 2026)
        self.assertEqual(len(rows), 4)
        live = [r for r in rows if r["live"]]
        self.assertEqual((live[0]["symbol"], live[0]["side"], live[0]["usdt"], live[0]["p"], live[0]["heldMin"]),
                         ("AKEUSDT", "short", 99.9, 0.92, 5))
        self.assertEqual(live[0]["day"], "2026-12-03")
        self.assertEqual(live[1]["day"], "2026-12-03")                 # 09시 전 청산은 전날 거래일
        self.assertEqual(live[1]["reason"], "거래소 보호 손절(실제 체결가)")
        self.assertAlmostEqual(live[1]["usdt"], 1.74 / 5.03 * 100, places=3)   # 진입 줄이 없으면 손익으로 금액을 되짚음
        self.assertEqual(rows[-1]["closeKst"][:4], "2027")             # 해가 넘어가면 다음 해로

    def test_report_runs_on_folder(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "binance_trades_2026-12.jsonl",
                  [{"live": True, "side": "short", "day": "2026-12-10", "pnl": 3.0, "fee": 0.1, "fund": 0.01, "mktBtc": 2.0, "mktIdx": 2.5}])
            write(d, "binance_days_2026.jsonl",
                  [{"day": "2026-12-10", "btcChgPct": -2.0, "live": {"n": 1, "pnl": 3.0, "pnlMkt": 3.0, "mktBtc": 2.0, "fee": 0.1},
                    "trial": {"btTrials": 8000, "adopted": 12, "judge5:proven": 2, "judge5:retired": 5}}])
            write(d, "binance_income_2026.jsonl", [{"day": "2026-12-10", "sum": {"REALIZED_PNL": 3.1, "COMMISSION": -0.1, "FUNDING_FEE": 0.01}}])
            text = cs.report(d)
        self.assertIn("시장 몫 +2.00(BTC 기준) + 그 밖 +1.00", text)
        self.assertIn("하락 (-3~-1%): 1일", text)
        self.assertIn("급등 (+3% 이상): 표본 없음", text)
        self.assertIn("차이 +0.00", text)
        self.assertIn("후보 8,000개", text)
        self.assertIn("30일 미만이라 판정하기 이름", text)


if __name__ == "__main__":
    unittest.main()

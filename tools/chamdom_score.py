# -*- coding: utf-8 -*-
"""참돔 트레이드 채점표 — 엔진이 남긴 장부 파일을 읽어 표로 정리 (읽기 전용, 주문·설정과 무관)

읽는 파일 (참돔 PC 보고서 폴더 또는 그 사본)
- binance_trades_연-월.jsonl : 청산된 거래 한 건이 한 줄 (실주문·모의)
- binance_days_연도.jsonl    : 거래일(09시 기준) 하루가 한 줄
- binance_income_연도.jsonl  : 바이낸스가 실제로 매긴 실현손익·수수료·펀딩비 하루 합계

보여 주는 것
1) 총손익과 '시장 몫을 뺀 손익' — 시장 몫 = 방향 × 금액 × 보유 구간의 시장 수익률.
   평균 지수 기준 시장 몫은 "같은 시각·방향·금액으로 종목만 아무거나 골랐을 때"의 기대값과 같음
2) 장세별 성적표 — BTC 하루 등락 구간별 날짜 수·평균 하루 손익·최악의 하루
3) 장부 손익과 거래소 실제 내역의 차이(수수료·펀딩비 분리)
4) 지금까지 시험한 규칙 수

실행:  python tools/chamdom_score.py 보고서폴더
       python tools/chamdom_score.py 보고서폴더 --from-log binance.log --year 2026   (예전 기록을 로그에서 되살림)
"""
import glob
import json
import math
import os
import re
import sys
from collections import defaultdict
from datetime import datetime

FEE_ROUND = 0.10          # 왕복 수수료(%): 시장가 0.05% × 2
BUCKETS = [("급락 (-3% 이하)", -1e9, -3), ("하락 (-3~-1%)", -3, -1), ("횡보 (-1~+1%)", -1, 1),
           ("상승 (+1~+3%)", 1, 3), ("급등 (+3% 이상)", 3, 1e9)]


def read_jsonl(folder, pattern):
    rows = []
    for path in sorted(glob.glob(os.path.join(folder, pattern))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def mean_se(xs):
    n = len(xs)
    if n == 0:
        return 0.0, 0.0
    m = sum(xs) / n
    if n < 2:
        return m, 0.0
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1) / n)


def score(trades, live=True):
    """거래 목록 → 총손익·시장 몫·방향별·하루별 요약"""
    rows = [t for t in trades if bool(t.get("live")) == live]
    out = {"n": len(rows), "pnl": 0.0, "nMkt": 0, "pnlMkt": 0.0, "mktBtc": 0.0, "mktIdx": 0.0, "fee": 0.0, "fund": 0.0,
           "side": {}, "days": {}}
    for t in rows:
        s = out["side"].setdefault(t.get("side") or "?", {"n": 0, "pnl": 0.0, "nMkt": 0, "pnlMkt": 0.0, "mktBtc": 0.0, "mktIdx": 0.0})
        d = out["days"].setdefault(t.get("day") or (t.get("closeKst") or "")[:10], {"n": 0, "pnl": 0.0, "resBtc": 0.0, "resIdx": 0.0, "nMkt": 0})
        pnl = float(t.get("pnl") or 0)
        for z in (out, s):
            z["n"] = z.get("n", 0) + (0 if z is out else 1)
            z["pnl"] += pnl
        out["fee"] += float(t.get("fee") or 0)
        out["fund"] += float(t.get("fund") or 0)
        d["n"] += 1
        d["pnl"] += pnl
        if t.get("mktBtc") is not None and t.get("mktIdx") is not None:
            for z in (out, s):
                z["nMkt"] += 1
                z["pnlMkt"] += pnl
                z["mktBtc"] += t["mktBtc"]
                z["mktIdx"] += t["mktIdx"]
            d["nMkt"] += 1
            d["resBtc"] += pnl - t["mktBtc"]
            d["resIdx"] += pnl - t["mktIdx"]
    return out


def regime_table(days):
    """하루 장부 → BTC 하루 등락 구간별 성적"""
    out = []
    for name, lo, hi in BUCKETS:
        ds = [d for d in days if d.get("btcChgPct") is not None and lo < d["btcChgPct"] <= hi] if lo > -1e8 else \
             [d for d in days if d.get("btcChgPct") is not None and d["btcChgPct"] <= hi]
        pn = [float((d.get("live") or {}).get("pnl") or 0) for d in ds]
        res = [float((d.get("live") or {}).get("pnlMkt") or 0) - float((d.get("live") or {}).get("mktBtc") or 0) for d in ds]
        n_tr = sum(int((d.get("live") or {}).get("n") or 0) for d in ds)
        fee = sum(float((d.get("live") or {}).get("fee") or 0) for d in ds)
        out.append({"name": name, "days": len(ds), "avg": sum(pn) / len(pn) if pn else None, "worst": min(pn) if pn else None,
                    "res": sum(res) / len(res) if res else None, "trades": n_tr,
                    "xCost": (sum(pn) + fee) / fee if fee > 0 else None})   # 수수료 전 이익이 왕복 수수료의 몇 배인지
    return out


def reconcile(trades, income):
    """거래일별: 엔진 장부 손익(계산 수수료 포함) vs 거래소 실제(실현손익 + 수수료), 펀딩비는 따로"""
    book = defaultdict(float)
    for t in trades:
        if t.get("live"):
            book[t.get("day")] += float(t.get("pnl") or 0)
    out = []
    for r in income:
        s = r.get("sum") or {}
        real = float(s.get("REALIZED_PNL") or 0) + float(s.get("COMMISSION") or 0)
        other = {k: v for k, v in s.items() if k not in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")}
        out.append({"day": r.get("day"), "book": book.get(r.get("day")), "real": real, "funding": float(s.get("FUNDING_FEE") or 0),
                    "diff": (book[r["day"]] - real) if r.get("day") in book else None, "other": other, "partial": r.get("partial")})
    return out


# ---------- 예전 기록을 엔진 로그(binance.log)에서 되살리기 ----------
RE_T = r"\[(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d)\] \[바이낸스\] "
RE_IN_LIVE = re.compile(RE_T + r"★\[실주문 진입\] (\S+) (롱|숏) \S+ \(([\d.]+) USDT · 이익 확률 (\d+)%\) @ ([\d.eE+-]+)")
RE_OUT_LIVE = re.compile(RE_T + r"★\[실주문 청산\] (\S+) (롱|숏) ([+-][\d.]+)% \(([+-][\d.]+) USDT, (.+?)\) · 오늘")
RE_IN_PAPER = re.compile(RE_T + r"\[모의 진입\] (\S+) (롱|숏) ([\d.]+) USDT @ ([\d.eE+-]+)")
RE_OUT_PAPER = re.compile(RE_T + r"\[모의 청산\] (\S+) (롱|숏) ([+-][\d.]+)% \(([+-][\d.]+) USDT, (.+?)\) · 누적")


def from_log(path, year):
    """로그의 진입·청산 줄을 짝지어 거래 목록으로. 시장 지표는 없음(mktBtc·mktIdx 빈 값). 연도는 달이 줄어들면 다음 해로 넘김"""
    open_, out, last_month, y = {}, [], None, year

    def stamp(m):
        nonlocal last_month, y
        mo = int(m.group(1))
        if last_month is not None and mo < last_month - 6:
            y += 1
        last_month = mo
        return datetime(y, mo, int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))

    def day_key(t):                                   # 09시 기준 거래일
        from datetime import timedelta
        return (t - timedelta(hours=9)).strftime("%Y-%m-%d")

    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            for rx, live, is_in in ((RE_IN_LIVE, True, True), (RE_OUT_LIVE, True, False),
                                    (RE_IN_PAPER, False, True), (RE_OUT_PAPER, False, False)):
                m = rx.search(line)
                if not m:
                    continue
                t, sym, side = stamp(m), m.group(6), ("long" if m.group(7) == "롱" else "short")
                if is_in:
                    usdt = float(m.group(8))
                    open_[(sym, live)] = {"t": t, "side": side, "usdt": usdt, "entry": float(m.group(10 if live else 9)),
                                          "p": int(m.group(9)) / 100 if live else None}
                else:
                    o = open_.pop((sym, live), None)
                    pct, pnl = float(m.group(8)), float(m.group(9))
                    usdt = o["usdt"] if o else (abs(pnl / pct * 100) if pct else None)
                    out.append({"v": 0, "live": live, "symbol": sym, "side": side, "day": day_key(t),
                                "openKst": o["t"].strftime("%Y-%m-%d %H:%M:%S") if o else None,
                                "closeKst": t.strftime("%Y-%m-%d %H:%M:%S"), "usdt": usdt, "entry": o["entry"] if o else None,
                                "pct": pct, "pnl": pnl, "fee": round(2 * 0.0005 * usdt, 4) if usdt else None, "reason": m.group(10),
                                "p": o["p"] if o else None, "heldMin": round((t - o["t"]).total_seconds() / 60) if o else None,
                                "mktBtc": None, "mktIdx": None, "src": "log"})
                break
    return out


def fmt(x, nd=2, sign=True):
    if x is None:
        return "-"
    return f"{x:+.{nd}f}" if sign else f"{x:.{nd}f}"


def report(folder, extra_trades=None):
    trades = read_jsonl(folder, "binance_trades_*.jsonl") + (extra_trades or [])
    days = read_jsonl(folder, "binance_days_*.jsonl")
    income = read_jsonl(folder, "binance_income_*.jsonl")
    L = []
    for live, title in ((True, "실주문"), (False, "모의(1회 100 USDT)")):
        s = score(trades, live)
        L.append(f"■ {title}: 거래 {s['n']}회 · 총손익 {fmt(s['pnl'])} USDT · 계산 수수료 {fmt(s['fee'], 2, False)} · 펀딩비(관찰) {fmt(s['fund'])}")
        if s["nMkt"]:
            L.append(f"  시장 지표가 있는 {s['nMkt']}회: 손익 {fmt(s['pnlMkt'])} = 시장 몫 {fmt(s['mktBtc'])}(BTC 기준) + 그 밖 {fmt(s['pnlMkt'] - s['mktBtc'])}")
            L.append(f"  {' ' * len(str(s['nMkt']))}                 손익 {fmt(s['pnlMkt'])} = 시장 몫 {fmt(s['mktIdx'])}(거래 대상 평균 기준) + 그 밖 {fmt(s['pnlMkt'] - s['mktIdx'])}")
            for side, z in sorted(s["side"].items()):
                if z["nMkt"]:
                    L.append(f"  - {'롱' if side == 'long' else '숏'} {z['nMkt']}회: 손익 {fmt(z['pnlMkt'])} · 시장 몫을 뺀 손익 {fmt(z['pnlMkt'] - z['mktBtc'])}(BTC) / {fmt(z['pnlMkt'] - z['mktIdx'])}(평균)")
            dd = [d for d in s["days"].values() if d["nMkt"]]
            m, se = mean_se([d["resIdx"] for d in dd])
            L.append(f"  하루 단위(평균 기준): {len(dd)}일 · 시장 몫을 뺀 하루 손익 평균 {fmt(m)} ± {fmt(se, 2, False)} USDT"
                     + (f" · t {m / se:+.1f}" if se > 0 else "") + (" · 30일 미만이라 판정하기 이름" if len(dd) < 30 else ""))
        else:
            L.append("  시장 지표가 적힌 거래가 아직 없음(새 엔진이 돌기 시작한 뒤 청산된 거래부터 쌓임)")
    L.append("")
    L.append("■ 장세별 성적표(실주문, BTC 하루 등락 기준)")
    for r in regime_table(days):
        if not r["days"]:
            L.append(f"  {r['name']}: 표본 없음")
        else:
            L.append(f"  {r['name']}: {r['days']}일 · 평균 하루 손익 {fmt(r['avg'])} · 최악의 하루 {fmt(r['worst'])} · "
                     f"시장 몫을 뺀 하루 평균 {fmt(r['res'])} · 거래 {r['trades']}회"
                     + (f" · 수수료 전 이익이 수수료의 {r['xCost']:.1f}배" if r["xCost"] is not None else ""))
    L.append("")
    L.append("■ 장부 손익과 거래소 실제 내역 (거래일별, USDT)")
    rec = [r for r in reconcile(trades, income) if r["book"] is not None or r["real"] or r["funding"]]
    if not rec:
        L.append("  아직 대조할 날이 없음")
    for r in rec[-45:]:
        L.append(f"  {r['day']}: 장부 {fmt(r['book'])} · 실제(실현손익+수수료) {fmt(r['real'])} · 차이 {fmt(r['diff'])} · 펀딩비 {fmt(r['funding'])}"
                 + (f" · 그 밖 {json.dumps(r['other'], ensure_ascii=False)}" if r["other"] else "") + (" · 일부만 받음" if r["partial"] else ""))
    if rec:
        both = [r for r in rec if r["diff"] is not None]
        L.append(f"  합계({len(both)}일): 장부 {fmt(sum(r['book'] for r in both))} · 실제 {fmt(sum(r['real'] for r in both))} · "
                 f"펀딩비 {fmt(sum(r['funding'] for r in rec))}")
    L.append("")
    tb = (days[-1].get("trial") if days else None) or {}
    if tb:
        L.append(f"■ 시험한 규칙 수(누적): 백테스트로 따져 본 후보 {tb.get('btTrials', 0):,}개 · 채택 {tb.get('adopted', 0)}개 "
                 f"(진화 {tb.get('adoptedEvo', 0)} · 무작위 {tb.get('adoptedRand', 0)}) · 5회 판정 통과 {tb.get('judge5:proven', 0)} / "
                 f"퇴출 {tb.get('judge5:retired', 0)} / 계속 {tb.get('judge5:testing', 0)}")
    else:
        L.append("■ 시험한 규칙 수: 아직 하루 장부가 없음")
    return "\n".join(L)


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)
    extra = None
    if "--from-log" in args:
        i = args.index("--from-log")
        yr = int(args[args.index("--year") + 1]) if "--year" in args else datetime.now().year
        extra = from_log(args[i + 1], yr)
        print(f"로그에서 되살린 거래 {len(extra)}건 (실주문 {sum(1 for t in extra if t['live'])}건) — 시장 지표는 없음\n")
    print(report(args[0], extra))

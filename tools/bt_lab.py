# -*- coding: utf-8 -*-
"""bt-lab 실험 20: 손절 폭 제한 + 물타기(한 번 추가)·진입 금액 절반 (대표님 요청 12-13)
배경: 규칙 대부분이 후보 중 가장 넓은 칸(익절 +3%·손절 -5%·최대 60시간)으로 뽑힘 → 이기면 +3, 지면 -5 라 승률 63% 안팎이 본전.
      최근 1주 실주문 110회 승률 53% · -47.92 USDT. 대표님 제안: 물타기를 허용하고 진입 기본 금액을 절반으로 줄여 자금 여유를 둠.
질문 1(손절 폭): 손절 후보에서 넓은 칸을 빼고 규칙을 다시 뽑으면 성적이 달라지는가
  - 모양 'sl3' = 손절 후보 -3%까지 / 'rr1' = 손절이 익절보다 넓지 않은 조합만 / 뽑힌 규칙은 그대로 두고 손절만 좁힘(-3%, -2%)
질문 2(물타기): 진입 금액을 절반(25 USDT)으로 줄이고, 첫 진입 대비 일정 % 밀리면 같은 금액으로 한 번 더 들어가면 어떤가
  - 추가 지점 -1.5/-2.5/-3.5%, 익절을 원래 자리에 두는 경우와 평단 기준으로 당기는 경우, 두 번 추가, 금액을 안 줄이고 추가(자금 2배)
  - 손절가는 첫 진입 기준 그대로(물타도 손절은 유지). 손절폭이 추가 지점보다 1%p 이상 넓은 규칙만 물탐
방법: 실험 19 와 같은 틀(실제 선물 15분봉, 학습 20일 → 다음 5일, 거래대금 상위 40종목, 한 계좌처럼 시간순, 수수료 0.05%x2 + 밀림 0.02%x2, 기준 금액 50 USDT)
- 추가 진입은 봉 저가가 추가 지점에 닿으면 그 가격(시가가 이미 더 밀려 있으면 시가)에 체결로 봄. 같은 봉에서 원래 익절가에도 닿았으면 지금 방식대로 익절로 봄(추가 안 함)
- 추가한 봉에서는 익절 판정을 하지 않음(봉 안 순서를 알 수 없어 보수적으로). 손절은 같은 봉에서도 판정
- 거래당 % 와 합계는 모두 기준 금액 50 USDT 대비로 환산 → 변형끼리 금액으로 바로 비교 가능
- '최대 투입' = 동시에 들어가 있던 금액 합계의 최대(USDT). 증거금이 실제로 얼마나 필요한지 보는 값
분석 전용 — 봇 동작에는 영향 없음
"""
import io, json, math, os, random, sys, time, zipfile, zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import multiprocessing as mp
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bot"))
import requests
import chamdom_bot as cb
import binance_bot as bb

SELFTEST = os.environ.get("LAB_SELFTEST") == "1"
ARCH = "https://data.binance.vision/data/futures/um"
SPOT = "https://data-api.binance.vision/api/v3/klines"
TF_MS = 15 * 60 * 1000
TRAIN, STEP, WARM = (600, 200, 150) if SELFTEST else (1920, 480, 300)
TOPN = 8 if SELFTEST else 40
NOTIONAL = 50.0
FEE, SLIP = bb.FEE, bb.SLIP
DAYS_BACK = 134
REG_BARS, REG_UP, REG_DOWN = 96, 1.5, -1.5
FLOW_BARS = 8
BETA_BARS = 300 if SELFTEST else 672

CANDS = """BTCUSDT ETHUSDT SOLUSDT BNBUSDT DOGEUSDT ADAUSDT LINKUSDT AVAXUSDT LTCUSDT BCHUSDT SUIUSDT TRXUSDT DOTUSDT
NEARUSDT APTUSDT ARBUSDT OPUSDT UNIUSDT AAVEUSDT FILUSDT INJUSDT TAOUSDT HYPEUSDT ENAUSDT WLDUSDT 1000PEPEUSDT
1000SHIBUSDT 1000BONKUSDT WIFUSDT TONUSDT ZECUSDT XMRUSDT XLMUSDT HBARUSDT ONDOUSDT SEIUSDT TIAUSDT FETUSDT ATOMUSDT
ETCUSDT CRVUSDT LDOUSDT PENGUUSDT FARTCOINUSDT VIRTUALUSDT TRUMPUSDT PUMPUSDT ASTERUSDT XPLUSDT PAXGUSDT
1000LUNCUSDT ACEUSDT AKEUSDT ARIAUSDT BARDUSDT BLESSUSDT BTWUSDT BULLAUSDT CYBERUSDT DODOXUSDT ELSAUSDT ENSOUSDT
EVAAUSDT HUMAUSDT ICNTUSDT IDOLUSDT IRYSUSDT KERNELUSDT LISTAUSDT LITUSDT MAGMAUSDT MMTUSDT NAORISUSDT NIGHTUSDT
ORCAUSDT PHAROSUSDT PIEVERSEUSDT PIPPINUSDT PROMUSDT RAREUSDT SENTUSDT SKYAIUSDT SKYUSDT VVVUSDT XAUTUSDT ZILUSDT
ZKCUSDT ZKPUSDT""".split()

# 전략 모양(익절·손절·보유) 후보 묶음. base = 지금 봇 그대로
SPACES = {
    "base": {"tp": list(cb.TP_CHOICES), "sl": list(cb.SL_CHOICES), "hold": list(cb.HOLD_CHOICES)},
    "sl3": {"tp": list(cb.TP_CHOICES), "sl": [x for x in cb.SL_CHOICES if x >= -3.0], "hold": list(cb.HOLD_CHOICES)},
    "rr1": {"tp": list(cb.TP_CHOICES), "sl": list(cb.SL_CHOICES), "hold": list(cb.HOLD_CHOICES), "rr": 1.0},
}

D = {}            # sym -> {"o","h","l","c","q","ok"} (전체 시간축에 맞춘 배열)
T = []            # 시간축(ms)
SRC = {"name": "선물 자료실"}


# ---------------- 시세 받기 ----------------
def fetch(url, tries=3):
    for a in range(tries):
        try:
            r = requests.get(url, timeout=40)
            if r.status_code == 200:
                return r.content
            if r.status_code in (403, 404):
                return None
        except Exception:
            pass
        time.sleep(1 + a)
    return None


def parse_zip(content):
    rows = []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            for name in z.namelist():
                with z.open(name) as f:
                    for line in io.TextIOWrapper(f, "utf-8"):
                        p = line.strip().split(",")
                        if len(p) < 8 or not p[0][:1].isdigit():
                            continue
                        t = int(p[0])
                        if t > 10 ** 14:
                            t //= 1000
                        rows.append((t, float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[7])))
    except Exception:
        return []
    return rows


def load_archive(syms, start, end):
    """월 파일(끝난 달) + 일 파일(이번 달). 월 파일이 없으면 그 달도 일 파일로"""
    months, days = [], []
    d = date(start.year, start.month, 1)
    while d <= end:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        if nxt - timedelta(days=1) <= end and nxt <= date(end.year, end.month, 1):
            months.append(d)
        else:
            x = d
            while x <= end and x < nxt:
                days.append(x)
                x += timedelta(days=1)
        d = nxt
    tasks = [(s, "m", m, f"{ARCH}/monthly/klines/{s}/15m/{s}-15m-{m:%Y-%m}.zip") for s in syms for m in months]
    tasks += [(s, "d", x, f"{ARCH}/daily/klines/{s}/15m/{s}-15m-{x:%Y-%m-%d}.zip") for s in syms for x in days]
    raw = {s: {} for s in syms}

    def job(t):
        return t, fetch(t[3])
    miss = []
    with ThreadPoolExecutor(24) as ex:
        for t, c in ex.map(job, tasks):
            if c is None:
                if t[1] == "m":
                    miss.append(t)
                continue
            for r in parse_zip(c):
                raw[t[0]][r[0]] = r
    # 월 파일이 없던 달: 그 종목이 자료실에 있기는 하면(다른 자료가 받아졌으면) 일 파일로 보충
    extra = []
    for s, _, m, _ in miss:
        if not raw[s]:
            continue
        nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
        x = m
        while x < nxt:
            extra.append((s, "d", x, f"{ARCH}/daily/klines/{s}/15m/{s}-15m-{x:%Y-%m-%d}.zip"))
            x += timedelta(days=1)
    if extra:
        with ThreadPoolExecutor(24) as ex:
            for t, c in ex.map(job, extra):
                if c:
                    for r in parse_zip(c):
                        raw[t[0]][r[0]] = r
    return {s: sorted(v.values()) for s, v in raw.items() if v}


def load_spot(syms, total):
    out = {}
    for s in syms:
        sp = s[4:] if s.startswith("1000") else s
        rows, end = [], None
        while len(rows) < total:
            q = f"{SPOT}?symbol={sp}&interval=15m&limit=1000" + (f"&endTime={end}" if end else "")
            c = fetch(q, 2)
            if not c:
                break
            d = json.loads(c)
            if not d:
                break
            rows = [(k[0], float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[7])) for k in d] + rows
            end = d[0][0] - 1
            if len(d) < 1000:
                break
            time.sleep(0.15)
        if rows:
            out[s] = rows[-total:]
    return out


def synth(syms, n):
    """자체 점검용 가짜 시세 (네트워크 없이 코드만 확인)"""
    rng = random.Random(1)
    t0 = 1790000000000 // TF_MS * TF_MS
    base = [0.0]
    for _ in range(n):
        base.append(base[-1] + rng.gauss(0, 0.002))
    out = {}
    for s in syms:
        px, rows = 100.0 * (1 + rng.random()), []
        beta = 1.0 if s == "BTCUSDT" else 0.6 + rng.random()
        for i in range(n):
            r = beta * (base[i + 1] - base[i]) + (0 if s == "BTCUSDT" else rng.gauss(0, 0.004))
            o = px
            px = px * math.exp(r)
            hi, lo = max(o, px) * (1 + abs(rng.gauss(0, 0.0015))), min(o, px) * (1 - abs(rng.gauss(0, 0.0015)))
            rows.append((t0 + i * TF_MS, o, hi, lo, px, 1000 * px * (1 + rng.random())))
        out[s] = rows
    return out


def build(raw):
    global T
    T = [r[0] for r in raw["BTCUSDT"]]
    idx = {t: i for i, t in enumerate(T)}
    n = len(T)
    for s, rows in raw.items():
        a = {"o": [0.0] * n, "h": [0.0] * n, "l": [0.0] * n, "c": [0.0] * n, "q": [0.0] * n, "ok": bytearray(n)}
        for t, o, h, l, c, q in rows:
            i = idx.get(t)
            if i is None or o <= 0 or l <= 0:
                continue
            a["o"][i], a["h"][i], a["l"][i], a["c"][i], a["q"][i] = o, h, l, c, q
            a["ok"][i] = 1
        # 앞에서부터 이어진 '빈 곳 없는' 길이를 빨리 알 수 있게 누적 합
        cum, acc = [0] * (n + 1), 0
        for i in range(n):
            acc += a["ok"][i]
            cum[i + 1] = acc
        a["cum"] = cum
        D[s] = a


def full(s, a, b):
    return D[s]["cum"][b] - D[s]["cum"][a] == b - a


def candles(s, a, b, inv=False):
    d = D[s]
    if inv:
        return [{"opening_price": 1 / d["o"][i], "high_price": 1 / d["l"][i], "low_price": 1 / d["h"][i],
                 "trade_price": 1 / d["c"][i], "candle_acc_trade_volume": d["q"][i], "t": T[i]} for i in range(a, b)]
    return [{"opening_price": d["o"][i], "high_price": d["h"][i], "low_price": d["l"][i],
             "trade_price": d["c"][i], "candle_acc_trade_volume": d["q"][i], "t": T[i]} for i in range(a, b)]


# ---------------- 전략 선정 (봇 pick_for 와 같은 기준, 진화 재료만 없음) ----------------
def sel_task(args):
    space, w, s0, sym = args
    sp = SPACES[space]
    cb.TP_CHOICES, cb.SL_CHOICES, cb.HOLD_CHOICES = sp["tp"], sp["sl"], sp["hold"]
    rng = random.Random(zlib.crc32(f"{w}:{sym}".encode()))
    best = None
    for side in ("long", "short"):
        ser = bb.series_of(candles(sym, s0 - TRAIN, s0, inv=(side == "short")))
        split = int(ser.n * (1 - cb.BT_HOLDOUT))
        for _ in range(cb.BT_TRIALS):
            spec = cb.random_spec(rng)
            if sp.get("rr"):
                ok_sl = [x for x in sp["sl"] if abs(x) <= sp["rr"] * spec["tp"] + 1e-9]
                if not ok_sl:
                    continue
                spec["sl"] = rng.choice(ok_sl)
            tr = cb.stats(cb.backtest(ser, spec, end=split))
            if tr["n"] < cb.EXPLORE_MIN_TRADES or tr["edge"] < cb.EXPLORE_MIN_EDGE:
                continue
            ho = cb.stats(cb.backtest(ser, spec, start=split))
            if ho["n"] and ho["edge"] < cb.EXPLORE_HOLDOUT_FLOOR:
                continue
            score = tr["edge"] if not ho["n"] else (tr["edge"] * tr["n"] + ho["edge"] * ho["n"]) / (tr["n"] + ho["n"])
            if best is None or score > best[0]:
                best = (score, side, spec)
    if not best:
        return space, w, sym, None
    score, side, spec = best
    # 다음 구간 신호 (지표 예열 WARM봉 포함) → 전체 시간축 번호로
    e = min(s0 + STEP, len(T))
    ser = bb.series_of(candles(sym, s0 - WARM, e, inv=(side == "short")))
    sig = ser.signal(spec)
    hits = [s0 - WARM + k for k, v in enumerate(sig) if v and s0 - WARM + k >= s0 - 1]
    # 종목 민감도(베타): 직전 7일 15분 수익률을 BTC 수익률에 맞춤
    c, bc = D[sym]["c"], D["BTCUSDT"]["c"]
    xs = [bc[i] / bc[i - 1] - 1 for i in range(s0 - BETA_BARS + 1, s0)]
    ys = [c[i] / c[i - 1] - 1 for i in range(s0 - BETA_BARS + 1, s0)]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    beta = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var if var > 0 else 1.0
    return space, w, sym, {"side": side, "spec": spec, "sig": hits, "score": round(score, 3), "beta": min(2.5, max(0.3, beta))}


# ---------------- 포트폴리오 진행 ----------------
BASE_P = {"max_open": 10, "side_cap": None, "net_cap": None, "regime": False, "flow": None, "be": None, "trail": None,
          "tstop": None, "sl_cap": None, "hold_cap": None, "hedge": None, "hedge_band": 25.0, "hedge_free": 0.0,
          "tpt": None, "tpt_half": False, "tpt_slip": 0.0,
          "no_short_up": False, "up_close": None, "up_be": None, "up_sl": None, "up_thr": REG_UP, "up_src": "24h", "up_slip": 0.0,
          "deep_cut": None,
          "size": 1.0, "add": None, "add_tp": "avg"}


def simulate(sel, W0, NW, P):
    """sel[w] = [(sym, info), ...] 거래대금 순. 반환: 지표 dict"""
    P = {**BASE_P, **P}
    NT = len(T)
    bc = D["BTCUSDT"]["c"]
    pos, cool, trades = {}, {}, []
    realized = hedge_pnl = hedge_fee = 0.0
    H = 0.0
    eq = []
    skipped = {"cap": 0, "side": 0, "net": 0, "regime": 0, "flow": 0}
    max_same = 0
    max_inv = 0.0
    adds = 0
    SZ = P["size"]
    ADD = sorted(P["add"]) if P["add"] else []
    prev_up = False
    sigsets = [{sym: set(info["sig"]) for sym, info in sel[w]} for w in range(NW)]
    for i in range(W0, NT):
        w = min((i - W0) // STEP, NW - 1)
        b24 = (bc[i - 1] / bc[i - 1 - REG_BARS] - 1) * 100
        b2 = (bc[i - 1] / bc[i - 1 - FLOW_BARS] - 1) * 100
        reg = "상승" if b24 >= REG_UP else ("하락" if b24 <= REG_DOWN else "횡보")
        up = (b2 if P["up_src"] == "2h" else b24) >= P["up_thr"]
        flip = up and not prev_up
        prev_up = up
        # 1) 진입 (직전 봉 신호 → 이번 봉 시가)
        for sym, info in sel[w]:
            if (i - 1) not in sigsets[w][sym] or sym in pos or cool.get(sym, 0) > i or not D[sym]["ok"][i]:
                continue
            side = info["side"]
            nl = sum(1 for p in pos.values() if p["side"] == "long")
            ns = len(pos) - nl
            if len(pos) >= P["max_open"]:
                skipped["cap"] += 1
                continue
            if P["side_cap"] and (nl if side == "long" else ns) >= P["side_cap"]:
                skipped["side"] += 1
                continue
            if P["net_cap"] is not None and abs((nl + (side == "long")) - (ns + (side == "short"))) > P["net_cap"]:
                skipped["net"] += 1
                continue
            if P["regime"] and ((reg == "상승" and side == "short") or (reg == "하락" and side == "long")):
                skipped["regime"] += 1
                continue
            if P["no_short_up"] and up and side == "short":
                skipped["regime"] += 1
                continue
            if P["flow"] is not None and b2 * (1 if side == "short" else -1) >= P["flow"]:
                skipped["flow"] += 1
                continue
            spec = info["spec"]
            o = D[sym]["o"][i]
            ao = o if side == "long" else 1 / o
            entry = ao * (1 + SLIP) * (1 + FEE)
            slp = spec["sl"] if P["sl_cap"] is None else max(spec["sl"], P["sl_cap"])
            hold = spec["hold"] if P["hold_cap"] is None else min(spec["hold"], P["hold_cap"])
            pos[sym] = {"side": side, "entry": entry, "tp": cb.target_price(entry, spec["tp"]), "stop": entry * (1 + slp / 100),
                        "j": i, "hold": hold, "maxfav": 0.0, "reg": reg, "beta": info["beta"], "moved": False,
                        "legs": [entry], "tpPct0": spec["tp"], "addok": bool(ADD) and abs(slp) >= ADD[-1] + 1.0}
            if P["deep_cut"] and abs(slp) >= P["deep_cut"][0]:
                dc = entry * (1 - P["deep_cut"][1] / 100) / ((1 - SLIP) * (1 - FEE))
                if dc > pos[sym]["stop"]:
                    pos[sym]["stop"], pos[sym]["dc"] = dc, True
        nl = sum(1 for p in pos.values() if p["side"] == "long")
        max_same = max(max_same, nl, len(pos) - nl)
        # 2) 청산
        unreal = 0.0
        for sym in list(pos):
            p, d = pos[sym], D[sym]
            if not d["ok"][i]:
                continue
            if p["side"] == "long":
                o, h, l, c = d["o"][i], d["h"][i], d["l"][i], d["c"][i]
            else:
                o, h, l, c = 1 / d["o"][i], 1 / d["l"][i], 1 / d["h"][i], 1 / d["c"][i]
            ex = why = None
            added_now = False
            while p["addok"] and len(p["legs"]) - 1 < len(ADD) and h < p["tp"]:
                trig = p["legs"][0] * (1 - ADD[len(p["legs"]) - 1] / 100)
                if l > trig or trig <= p["stop"]:
                    break
                fill = trig if (o >= trig or i == p["j"]) else o
                p["legs"].append(fill * (1 + SLIP) * (1 + FEE))
                adds += 1
                added_now = True
                if P["add_tp"] == "avg":
                    avg = len(p["legs"]) / sum(1 / e for e in p["legs"])      # 같은 금액씩 산 평단
                    p["tp"] = cb.target_price(avg, p["tpPct0"])
            if up and p["side"] == "short" and p["j"] < i and not p.get("ton"):
                onet = (o * (1 - SLIP) * (1 - FEE) / p["entry"] - 1) * 100      # 이번 봉 시가 기준 순손익
                m = P["up_close"]
                if flip and m and (m == "all" or (m == "lose" and onet < 0) or (m == "win" and onet >= 0)):
                    ex, why = o * (1 - P["up_slip"] / 100), "상승정리"
                else:
                    if P["up_be"] is not None and onet >= P["up_be"]:
                        ns_ = p["entry"] * (1 + 0.05 / 100) / ((1 - SLIP) * (1 - FEE))
                        if ns_ > p["stop"]:
                            p["stop"], p["moved"] = ns_, True
                    if P["up_sl"] is not None:
                        ns_ = p["entry"] * (1 + P["up_sl"] / 100)
                        if ns_ > p["stop"]:
                            p["stop"], p["moved"] = ns_, True
            if ex is not None:
                pass
            elif p.get("ton"):                                     # 익절 지점에 닿은 뒤 추적 중
                if l <= p["stop"]:
                    ex, why = (p["stop"] if o >= p["stop"] else o), "추적익절"
                elif i - p["j"] >= p["hold"]:
                    ex, why = c, "추적·시간"
                else:
                    p["peak"] = max(p["peak"], h)
                    p["stop"] = max(p["stop"], p["peak"] * (1 - P["tpt"] / 100))
            elif l <= p["stop"]:
                ex, why = (p["stop"] if o >= p["stop"] else o), ("본전·좁힘" if p["moved"] else ("조기정리" if p.get("dc") else "손절"))
            elif added_now:
                pass                                               # 추가한 봉에서는 익절·시간 판정 안 함(보수적)
            elif h >= p["tp"] and P["tpt"]:
                p["ton"], p["peak"] = True, p["tp"]
                p["tpPct"] = (p["tp"] * (1 - SLIP) * (1 - FEE) / p["entry"] - 1) * 100
                p["stop"] = max(p["stop"], p["tp"] * (1 - P["tpt"] / 100))
                if c <= p["stop"]:
                    ex, why = c, "추적익절"
            elif h >= p["tp"]:
                ex, why = p["tp"], "익절"
            elif i - p["j"] >= p["hold"]:
                ex, why = c, "시간"
            elif P["tstop"] and i - p["j"] >= P["tstop"][0] and (c * (1 - SLIP) * (1 - FEE) / p["entry"] - 1) * 100 < P["tstop"][1]:
                ex, why = c, "시간손절"
            if ex is not None:
                if p.get("ton") and P["tpt_slip"]:
                    ex *= 1 - P["tpt_slip"] / 100
                pct = sum(ex * (1 - SLIP) * (1 - FEE) / e - 1 for e in p["legs"]) * 100 * SZ
                if p.get("ton") and P["tpt_half"]:
                    pct = (pct + p["tpPct"]) / 2
                realized += pct / 100 * NOTIONAL
                trades.append((i, sym, p["side"], pct, why, i - p["j"], p["reg"], w, p.get("tpPct") if p.get("ton") else None, len(p["legs"]) - 1))
                if pct < 0:
                    cool[sym] = i + 1 + cb.LOSS_COOLDOWN_MIN
                del pos[sym]
                continue
            if p.get("ton"):
                unreal += sum(c * (1 - SLIP) * (1 - FEE) / e - 1 for e in p["legs"]) * NOTIONAL * SZ
                continue
            p["maxfav"] = max(p["maxfav"], (h / p["entry"] - 1) * 100)
            if P["be"] and p["maxfav"] >= P["be"][0]:
                ns_ = p["entry"] * (1 + P["be"][1] / 100) / ((1 - SLIP) * (1 - FEE))
                if ns_ > p["stop"]:
                    p["stop"], p["moved"] = ns_, True
            if P["trail"] and p["maxfav"] >= P["trail"][0]:
                ns_ = p["entry"] * (1 + p["maxfav"] / 100) * (1 - P["trail"][1] / 100)
                if ns_ > p["stop"]:
                    p["stop"], p["moved"] = ns_, True
            unreal += sum(c * (1 - SLIP) * (1 - FEE) / e - 1 for e in p["legs"]) * NOTIONAL * SZ
        max_inv = max(max_inv, sum(len(p["legs"]) for p in pos.values()) * NOTIONAL * SZ)
        # 3) 헤지 (BTC 선물로 순노출 상쇄): 이번 봉 동안 들고 있던 헤지의 손익 → 봉 끝에서 목표로 조정
        if P["hedge"]:
            if H:
                hedge_pnl += H * (bc[i] / bc[i - 1] - 1)
            net = sum((1 if p["side"] == "long" else -1) * NOTIONAL * (p["beta"] if P["hedge"][0] == "beta" else 1.0)
                      for p in pos.values())
            if P["hedge_free"]:                                  # 여유분까지는 그대로 두고, 넘는 만큼만 상쇄
                net = math.copysign(max(0.0, abs(net) - P["hedge_free"]), net)
            target = -net * P["hedge"][1]
            if abs(target - H) >= P["hedge_band"]:
                hedge_fee += abs(target - H) * (FEE + SLIP)
                H = target
        eq.append(realized + hedge_pnl - hedge_fee + unreal)
    bday = [(bc[min(NT - 1, W0 + k + 95)] / bc[W0 + k - 1] - 1) * 100 for k in range(0, NT - W0, 96)]
    r = summarize(trades, eq, hedge_pnl, hedge_fee, skipped, max_same, NW, bday)
    at = [t[3] for t in trades if t[9]]
    r["adds"] = [adds, len(at), round(sum(at) / len(at), 3) if at else 0.0, round(sum(1 for x in at if x > 0) / len(at) * 100, 1) if at else 0.0,
                 round(sum(at) / 100 * NOTIONAL, 1)]
    r["maxInvest"] = round(max_inv, 1)
    return r


def summarize(trades, eq, hedge_pnl, hedge_fee, skipped, max_same, NW, bday=()):
    n = len(trades)
    pcts = [t[3] for t in trades]
    wins = sum(1 for x in pcts if x > 0)
    peak, dd = 0.0, 0.0
    for v in eq:
        peak = max(peak, v)
        dd = min(dd, v - peak)
    days = [eq[min(len(eq) - 1, k + 95)] - (eq[k - 1] if k else 0.0) for k in range(0, len(eq), 96)]
    upd = [x for x, b in zip(days, bday) if b >= REG_UP]
    dnd = [x for x, b in zip(days, bday) if b <= REG_DOWN]
    fld = [x for x, b in zip(days, bday) if REG_DOWN < b < REG_UP]
    md = sum(days) / len(days) if days else 0
    sd = (sum((x - md) ** 2 for x in days) / len(days)) ** 0.5 if days else 0
    wins_w = [eq[min(len(eq) - 1, k + STEP - 1)] - (eq[k - 1] if k else 0.0) for k in range(0, len(eq), STEP)]

    def cell(f):
        xs = [t[3] for t in trades if f(t)]
        return [len(xs), round(sum(xs) / len(xs), 3) if xs else 0.0]
    why = {}
    for t in trades:
        a = why.setdefault(t[4], [0, 0.0, 0])
        a[0] += 1; a[1] += t[3]; a[2] += t[5]
    hold_w = [t[5] for t in trades if t[3] > 0]
    hold_l = [t[5] for t in trades if t[3] <= 0]
    med = lambda xs: (sorted(xs)[len(xs) // 2] * 15 / 60) if xs else 0
    wp = [x for x in pcts if x > 0]
    lp = [x for x in pcts if x <= 0]
    return {"avgWin": round(sum(wp) / len(wp), 3) if wp else 0, "avgLoss": round(sum(lp) / len(lp), 3) if lp else 0,
            "n": n, "win": round(wins / n * 100, 1) if n else 0, "avg": round(sum(pcts) / n, 3) if n else 0,
            "total": round(eq[-1], 1) if eq else 0, "tradePnl": round(sum(pcts) / 100 * NOTIONAL, 1),
            "hedge": round(hedge_pnl - hedge_fee, 1), "hedgeFee": round(hedge_fee, 1),
            "dd": round(dd, 1), "worstDay": round(min(days), 1) if days else 0, "bestDay": round(max(days), 1) if days else 0,
            "sharpe": round(md / sd * math.sqrt(365), 2) if sd > 0 else 0, "posDays": f"{sum(1 for x in days if x > 0)}/{len(days)}",
            "posWin": f"{sum(1 for x in wins_w if x > 0)}/{len(wins_w)}", "winPnl": [round(x, 1) for x in wins_w],
            "long": cell(lambda t: t[2] == "long"), "short": cell(lambda t: t[2] == "short"),
            "reg": {f"{r}·{s}": cell(lambda t, r=r, s=s: t[6] == r and t[2] == s)
                    for r in ("상승", "횡보", "하락") for s in ("long", "short")},
            "why": {k: [v[0], round(v[1] / v[0], 2), round(v[2] / v[0] * 15 / 60, 1)] for k, v in why.items()},
            "holdMedWinH": round(med(hold_w), 1), "holdMedLossH": round(med(hold_l), 1),
            "skipped": skipped, "maxSame": max_same,
            "tpt": [len([t for t in trades if t[8] is not None]),
                    round(sum(t[3] for t in trades if t[8] is not None) / max(1, len([t for t in trades if t[8] is not None])), 3),
                    round(sum(t[8] for t in trades if t[8] is not None) / max(1, len([t for t in trades if t[8] is not None])), 3)],
            "half": [round(sum(wins_w[:len(wins_w) // 2]), 1), round(sum(wins_w[len(wins_w) // 2:]), 1)],
            "upDays": [len(upd), round(sum(upd), 1)], "downDays": [len(dnd), round(sum(dnd), 1)], "flatDays": [len(fld), round(sum(fld), 1)]}


def line(name, r):
    return (f"{name:<34} 거래 {r['n']:>4} · 승률 {r['win']:>4.1f}% · 거래당 {r['avg']:+.3f}% · 합계 {r['total']:+7.1f} "
            f"(거래 {r['tradePnl']:+.1f} 헤지 {r['hedge']:+.1f}·비용 {r['hedgeFee']:.1f}) · 최대낙폭 {r['dd']:+6.1f} · 최악하루 {r['worstDay']:+5.1f} · "
            f"샤프 {r['sharpe']:+.2f} · 플러스 구간 {r['posWin']} 날 {r['posDays']} · 롱 {r['long'][0]}회 {r['long'][1]:+.2f}% "
            f"숏 {r['short'][0]}회 {r['short'][1]:+.2f}% · 같은방향 최대 {r['maxSame']} · 앞/뒤 절반 {r['half'][0]:+.1f}/{r['half'][1]:+.1f}"
            f" · 오르는 날 {r['upDays'][0]}일 {r['upDays'][1]:+.1f} / 내리는 날 {r['downDays'][0]}일 {r['downDays'][1]:+.1f} / 그 밖 {r['flatDays'][0]}일 {r['flatDays'][1]:+.1f}"
            + f" · 평균 이익 {r['avgWin']:+.2f}% / 평균 손실 {r['avgLoss']:+.2f}% · 최대 투입 {r.get('maxInvest', 0):.0f}"
            + (f" · 물탄 거래 {r['adds'][1]}회(추가 {r['adds'][0]}번) 승률 {r['adds'][3]:.1f}% 거래당 {r['adds'][2]:+.2f}% 합 {r['adds'][4]:+.1f}" if r.get('adds') and r['adds'][0] else "")
            + (f" · 익절 지점 닿은 거래 {r['tpt'][0]}회 실제 {r['tpt'][1]:+.2f}% (바로 익절했다면 {r['tpt'][2]:+.2f}%)" if r['tpt'][0] else ""))


HALF = {"size": 0.5}
VARIANTS = [
    ("지금 방식(50, 물타기 없음)", {}),
    ("금액 절반(25), 물타기 없음", {**HALF}),
    ("절반 + -2.5%에서 한 번 추가(익절 평단 기준)", {**HALF, "add": [2.5]}),
    ("절반 + -2.5%에서 한 번 추가(익절 원래 자리)", {**HALF, "add": [2.5], "add_tp": "keep"}),
    ("절반 + -1.5%에서 한 번 추가(평단)", {**HALF, "add": [1.5]}),
    ("절반 + -3.5%에서 한 번 추가(평단)", {**HALF, "add": [3.5]}),
    ("절반 + 두 번 추가(-1.7%, -3.4%, 평단)", {**HALF, "add": [1.7, 3.4]}),
    ("절반 + 한 번 추가 + 동시 20칸", {**HALF, "add": [2.5], "max_open": 20}),
    ("절반 + 한 번 추가 + 같은 방향 최대 3", {**HALF, "add": [2.5], "side_cap": 3}),
    ("금액 그대로(50) + -2.5%에서 한 번 추가(평단)", {"add": [2.5]}),
    ("손절만 -3%로 좁힘(규칙 그대로)", {"sl_cap": -3.0}),
    ("손절만 -2%로 좁힘(규칙 그대로)", {"sl_cap": -2.0}),
    ("같은 방향 최대 3", {"side_cap": 3}),
]
VARIANTS_ALT = [
    ("지금 방식(50, 물타기 없음)", {}),
    ("같은 방향 최대 3", {"side_cap": 3}),
    ("절반 + -1.5%에서 한 번 추가(평단)", {**HALF, "add": [1.5]}),
]


def main():
    t0 = time.time()
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    start = end - timedelta(days=DAYS_BACK)
    if SELFTEST:
        raw = synth(CANDS[:12], 2600)
        SRC["name"] = "자체 점검용 가짜 시세"
        cb.BT_TRIALS = 30
    else:
        raw = load_archive(CANDS, start, end)
        if "BTCUSDT" not in raw or len(raw["BTCUSDT"]) < TRAIN + STEP * 3:
            SRC["name"] = "현물 API(선물 자료실 접속 실패)"
            raw = load_spot(CANDS, (DAYS_BACK + 1) * 96)
    build(raw)
    NT = len(T)
    W0 = TRAIN
    NW = (NT - W0 + STEP - 1) // STEP
    kst = lambda ms: datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=9))).strftime("%m-%d %H:%M")
    print(f"시세 출처: {SRC['name']} · 종목 {len(D)}개 받음(후보 {len(CANDS)}) · 15분봉 {NT}개 ({kst(T[0])} ~ {kst(T[-1])} KST)")
    print(f"학습 {TRAIN}봉 → 다음 {STEP}봉씩 {NW}구간 (검증 {(NT - W0) / 96:.0f}일) · 구간마다 직전 24시간 거래대금 상위 {TOPN}종목 · 1회 {NOTIONAL:g} USDT · 받는 데 {time.time() - t0:.0f}초")
    bc = D["BTCUSDT"]["c"]
    print(f"BTC 검증 기간 변화: {(bc[-1] / bc[W0] - 1) * 100:+.1f}%")
    # 구간별 대상 종목
    uni = []
    for w in range(NW):
        s0 = W0 + w * STEP
        e = min(s0 + STEP, NT)
        ok = [s for s in D if full(s, s0 - TRAIN, e)]
        ok.sort(key=lambda s: -sum(D[s]["q"][s0 - 96:s0]))
        uni.append(ok[:TOPN])
    print("구간별 대상 종목 수:", " ".join(str(len(u)) for u in uni))
    tasks = [(sp, w, W0 + w * STEP, s) for sp in SPACES for w in range(NW) for s in uni[w]]
    sel = {sp: [dict() for _ in range(NW)] for sp in SPACES}
    t1 = time.time()
    with mp.get_context("fork").Pool(os.cpu_count() or 2) as pool:
        for sp, w, sym, info in pool.imap_unordered(sel_task, tasks, chunksize=4):
            if info:
                sel[sp][w][sym] = info
    print(f"전략 선정 {len(tasks)}건 · {time.time() - t1:.0f}초 (CPU {os.cpu_count()})")
    out = {"src": SRC["name"], "bars": NT, "windows": NW, "from": kst(T[W0]), "to": kst(T[-1]), "spaces": {}}
    for sp in SPACES:
        ordered = [[(s, sel[sp][w][s]) for s in uni[w] if s in sel[sp][w]] for w in range(NW)]
        specs = [info["spec"] for w in range(NW) for _, info in ordered[w]]
        sides = [info["side"] for w in range(NW) for _, info in ordered[w]]
        cnt = lambda key: " ".join(f"{k:g}:{v}" for k, v in sorted({x: sum(1 for s in specs if s[key] == x) for x in set(s[key] for s in specs)}.items()))
        print(f"\n===== 전략 모양 '{sp}' — 익절 {SPACES[sp]['tp']} · 손절 {SPACES[sp]['sl']} · 최대 보유(15분봉 수) {SPACES[sp]['hold']}")
        print(f"채택 {len(specs)}개(구간·종목) · 롱 {sides.count('long')} 숏 {sides.count('short')} · 익절폭 [{cnt('tp')}] · 손절폭 [{cnt('sl')}] · 보유 [{cnt('hold')}]")
        res = {}
        for name, p in (VARIANTS if sp == "base" else VARIANTS_ALT):
            r = simulate(ordered, W0, NW, p)
            res[name] = r
            print(line(name, r), flush=True)
        out["spaces"][sp] = res
        b = res[(VARIANTS if sp == "base" else VARIANTS_ALT)[0][0]]
        print("  청산 사유(횟수·평균%·평균 보유시간):", " · ".join(f"{k} {v[0]}회 {v[1]:+.2f}% {v[2]}h" for k, v in b["why"].items()),
              f"· 이긴 거래 보유 중앙값 {b['holdMedWinH']}h / 진 거래 {b['holdMedLossH']}h")
        print("  국면×방향(횟수·거래당%):", " · ".join(f"{k} {v[0]}회 {v[1]:+.2f}%" for k, v in b["reg"].items()))
        print("  못 들어간 신호:", b["skipped"])
    # 구간별 흐름: 현재 방식과 주요 조합
    print("\n===== 구간별 손익(USDT, base 모양) — BTC 변화와 함께")
    keys = ["지금 방식(50, 물타기 없음)", "절반 + -2.5%에서 한 번 추가(익절 평단 기준)", "금액 그대로(50) + -2.5%에서 한 번 추가(평단)", "손절만 -3%로 좁힘(규칙 그대로)"]
    for w in range(NW):
        s0 = W0 + w * STEP
        e = min(s0 + STEP, NT) - 1
        row = " · ".join(f"{k[:14]} {out['spaces']['base'][k]['winPnl'][w]:+6.1f}" for k in keys if w < len(out['spaces']['base'][k]['winPnl']))
        alt = " · ".join(f"{sp} {out['spaces'][sp]['지금 방식(50, 물타기 없음)']['winPnl'][w]:+6.1f}" for sp in out["spaces"] if sp != "base")
        print(f"[{w + 1:>2}] {kst(T[s0])}~ BTC {(bc[e] / bc[s0] - 1) * 100:+5.1f}% · {row} · {alt}")
    for sp in out["spaces"]:
        for r in out["spaces"][sp].values():
            r.pop("winPnl", None)
    json.dump(out, open("bt_summary.json", "w"), ensure_ascii=False, indent=1)
    print(f"\n소요 {time.time() - t0:.0f}초")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""bt-lab 실험 21b(기간을 7년으로 늘림: 2020-01-01 ~ 어제, 2020년에 이미 있던 20종목 · 추세 묶음과 BTC·ETH만 한 변형 추가)
bt-lab 실험 21: 성격이 다른 방식 세 가지를 3년 실제 자료로 검증 (대표님 요청 12-22 "수익이 나는 방법 다시 검토해")
배경: AI 적극 방식 8일 1,859건 = 수수료 전 건당 -0.011% ± 0.023(우위 없음), 수수료만큼 손실. 규칙 방식(15분봉)도 145일 검증에서 우위 없음.
      → 15분~몇 시간 단위로 방향을 맞히는 방식은 접고, 성격이 다른 방식에 근거가 있는지 봄.
방식 ① 펀딩비 받기: 현물 매수 + 선물 숏(가격 방향과 무관), 받는 것은 펀딩비. BTC·ETH 고정 / 매주 펀딩비 높은 3종목으로 갈아타기
방식 ② 큰 추세 따라가기(일봉, 며칠~몇 주 보유): 돈치안 돌파(20·55일), 지수이동평균 교차(20/100), 최근 N일 수익 방향(30·90일). 롱·숏 / 롱만
방식 ③ 강한 코인 사고 약한 코인 팔기(매주): 최근 7·28일 수익률 상위 5 롱 + 하위 5 숏
비교: BTC 그냥 보유, 26종목 고르게 보유
자료: 바이낸스 선물 자료실 일봉 + 펀딩비 내역, 2023-12-01 ~ 어제. 종목은 지금 거래가 많은 26개(지금까지 살아남은 종목이라 롱 쪽에 유리한 치우침이 있음)
계산: 신호는 그날 종가까지로 정하고 다음 날 시가에 체결. 비용 = 수수료 0.05% + 밀림 0.02%(한쪽), 펀딩비는 실제 값(롱은 내고 숏은 받음, 음수면 반대)
     비중은 총자산 대비. 추세 방식은 종목마다 변동성에 맞춰 줄이고(연 50% 기준) 전체 합이 총자산 1배를 넘지 않음(레버리지 1배 이내)
     값은 모두 한 번만 정한 흔한 설정이고 잘 나온 것만 고르지 않음. 앞 절반·뒤 절반 성적을 따로 적음
분석 전용 — 봇 동작에는 영향 없음
"""
import io, json, math, os, sys, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import numpy as np

SELFTEST = os.environ.get("LAB_SELFTEST") == "1"
ARCH = "https://data.binance.vision/data/futures/um"
SYMS = """BTCUSDT ETHUSDT BNBUSDT SOLUSDT XRPUSDT DOGEUSDT ADAUSDT AVAXUSDT LINKUSDT LTCUSDT BCHUSDT DOTUSDT TRXUSDT
UNIUSDT ATOMUSDT NEARUSDT ETCUSDT XLMUSDT FILUSDT AAVEUSDT""".split()
START = date(2020, 1, 1)
END = datetime.now(timezone.utc).date() - timedelta(days=1)
COST = 0.0007                 # 선물 한쪽: 수수료 0.05% + 밀림 0.02%
CARRY_COST = 0.0019           # 펀딩비 받기 한쪽: 현물 0.10% + 선물 0.05% + 밀림 0.02% x 2
VOL_TARGET = 0.5
DAY = 86400000


def fetch(url, tries=3):
    import requests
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


def rows_of(content):
    out = []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            for name in z.namelist():
                with z.open(name) as f:
                    for line in io.TextIOWrapper(f, "utf-8"):
                        p = line.strip().split(",")
                        if len(p) >= 3 and p[0][:1].isdigit():
                            out.append(p)
    except Exception:
        return []
    return out


def ms(v):
    t = int(float(v))
    return t // 1000 if t > 10 ** 14 else t


def month_list():
    out, d = [], date(START.year, START.month, 1)
    while d <= END:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        out.append((d, nxt))
        d = nxt
    return out


def load():
    """→ days(ms 목록), O,H,L,C(종목 x 날), F(종목 x 날, 그날 펀딩비 합), 펀딩비가 채워진 마지막 날 번호"""
    months = month_list()
    kl = {s: {} for s in SYMS}
    fu = {s: {} for s in SYMS}
    tasks = []
    for s in SYMS:
        for d, nxt in months:
            done = nxt - timedelta(days=1) <= END and nxt <= date(END.year, END.month, 1)
            if done:
                tasks.append((s, "k", d, nxt, f"{ARCH}/monthly/klines/{s}/1d/{s}-1d-{d:%Y-%m}.zip"))
            else:
                x = d
                while x <= END and x < nxt:
                    tasks.append((s, "k", None, None, f"{ARCH}/daily/klines/{s}/1d/{s}-1d-{x:%Y-%m-%d}.zip"))
                    x += timedelta(days=1)
            tasks.append((s, "f", None, None, f"{ARCH}/monthly/fundingRate/{s}/{s}-fundingRate-{d:%Y-%m}.zip"))

    def put(t, c):
        s, kind = t[0], t[1]
        for p in rows_of(c):
            if kind == "k" and len(p) >= 8:
                kl[s][ms(p[0]) // DAY * DAY] = (float(p[1]), float(p[2]), float(p[3]), float(p[4]))
            elif kind == "f":
                day = ms(p[0]) // DAY * DAY
                fu[s][day] = fu[s].get(day, 0.0) + float(p[-1])
    miss = []
    with ThreadPoolExecutor(24) as ex:
        for t, c in ex.map(lambda t: (t, fetch(t[4])), tasks):
            if c is None:
                if t[1] == "k" and t[2]:
                    miss.append(t)
                continue
            put(t, c)
    extra = []
    for s, _, d, nxt, _ in miss:                       # 월 파일이 없는 달은 일 파일로
        x = d
        while x < nxt and x <= END:
            extra.append((s, "k", None, None, f"{ARCH}/daily/klines/{s}/1d/{s}-1d-{x:%Y-%m-%d}.zip"))
            x += timedelta(days=1)
    if extra:
        with ThreadPoolExecutor(24) as ex:
            for t, c in ex.map(lambda t: (t, fetch(t[4])), extra):
                if c:
                    put(t, c)
    return kl, fu


def synth():
    """인터넷 없이 코드만 확인하는 가짜 자료"""
    rng = np.random.default_rng(7)
    n = (END - START).days + 1
    kl, fu = {s: {} for s in SYMS}, {s: {} for s in SYMS}
    t0 = int(datetime(START.year, START.month, START.day, tzinfo=timezone.utc).timestamp() * 1000)
    mkt = rng.normal(0.0003, 0.025, n)
    for i, s in enumerate(SYMS):
        px = 100.0 * (i + 1)
        for d in range(n):
            if i > 20 and d < 200:
                continue
            r = mkt[d] + rng.normal(0, 0.03)
            o = px
            px = max(0.01, px * (1 + r))
            kl[s][t0 + d * DAY] = (o, max(o, px) * 1.01, min(o, px) * 0.99, px)
            if d < n - 25:
                fu[s][t0 + d * DAY] = 0.0003 + rng.normal(0, 0.0004)
    return kl, fu


def build(kl, fu):
    days = sorted(kl["BTCUSDT"])
    idx = {d: i for i, d in enumerate(days)}
    n, m = len(SYMS), len(days)
    O, H, L, C, F = (np.full((n, m), np.nan) for _ in range(5))
    for i, s in enumerate(SYMS):
        for d, (o, h, l, c) in kl[s].items():
            if d in idx:
                j = idx[d]
                O[i, j], H[i, j], L[i, j], C[i, j] = o, h, l, c
        for d, v in fu[s].items():
            if d in idx:
                F[i, idx[d]] = v
    last_f = max((j for j in range(m) if np.isfinite(F[0, j])), default=-1)
    for i in range(n):                                  # 펀딩비 내역이 아직 안 나온 끝부분: 직전 30일 평균으로 채움(표시함)
        have = np.where(np.isfinite(F[i]))[0]
        fill = float(np.mean(F[i, have[-30:]])) if len(have) else 0.0
        for j in range(m):
            if not np.isfinite(F[i, j]):
                F[i, j] = fill if (len(have) and j > have[-1]) else 0.0
    return days, O, H, L, C, F, last_f


# ---------------- 공통 계산 ----------------
def simulate(W, O, C, F, cost=COST):
    """W[종목, 날] = 그날 종가까지 보고 정한 목표 비중(총자산 대비, 숏은 음수) → 다음 날 시가에 체결. 하루 수익률 배열을 돌려줌"""
    n, m = W.shape
    r = np.zeros(m)
    turn = np.zeros(m)
    gross = np.zeros(m)
    prev = np.zeros(n)
    for d in range(1, m):
        new = np.where(np.isfinite(W[:, d - 1]), W[:, d - 1], 0.0)
        ok = np.isfinite(O[:, d]) & np.isfinite(C[:, d]) & np.isfinite(C[:, d - 1])
        new = np.where(ok, new, 0.0)
        gap = np.where(ok, O[:, d] / C[:, d - 1] - 1, 0.0)
        day = np.where(ok, C[:, d] / O[:, d] - 1, 0.0)
        t = float(np.sum(np.abs(new - prev)))
        r[d] = float(np.sum(prev * gap) + np.sum(new * day) - t * cost - np.sum(new * F[:, d]))
        turn[d], gross[d] = t, float(np.sum(np.abs(new)))
        prev = new
    return r, turn, gross


def stats(r, days, turn=None, gross=None, start=0):
    r = np.asarray(r[start:], float)
    dd = days[start:]
    n = len(r)
    if n < 30:
        return None
    eq = np.cumprod(1 + r)
    yrs = n / 365.0
    sd = float(np.std(r, ddof=1))
    peak = np.maximum.accumulate(eq)
    out = {"days": n, "total": float(eq[-1] - 1) * 100, "cagr": (float(eq[-1]) ** (1 / yrs) - 1) * 100 if eq[-1] > 0 else -100.0,
           "vol": sd * math.sqrt(365) * 100, "sharpe": float(np.mean(r)) / sd * math.sqrt(365) if sd > 0 else 0.0,
           "t": float(np.mean(r)) / (sd / math.sqrt(n)) if sd > 0 else 0.0, "mdd": float(np.min(eq / peak - 1)) * 100}
    by = {}
    for x, t in zip(r, dd):
        y = datetime.fromtimestamp(t / 1000, timezone.utc).year
        by[y] = by.get(y, 1.0) * (1 + x)
    out["years"] = {str(y): round((v - 1) * 100, 1) for y, v in sorted(by.items())}
    out["posYears"] = sum(1 for v in by.values() if v > 1)
    cut = [x for x, t in zip(r, dd) if datetime.fromtimestamp(t / 1000, timezone.utc).year >= 2024]
    if len(cut) > 60:
        sc = float(np.std(cut, ddof=1))
        out["t2024"] = float(np.mean(cut)) / (sc / math.sqrt(len(cut))) if sc > 0 else 0.0
    h = n // 2
    for k, seg in (("h1", r[:h]), ("h2", r[h:])):
        s2 = float(np.std(seg, ddof=1))
        out[k] = float(np.mean(seg)) / s2 * math.sqrt(365) if s2 > 0 else 0.0
    if turn is not None:
        out["turnYr"] = float(np.sum(turn[start:])) / yrs
        out["gross"] = float(np.mean(gross[start:]))
    return out


def line(name, s):
    if not s:
        return f"{name:38s} 자료 부족"
    yy = " ".join(f"{y}:{v:+.0f}%" for y, v in s["years"].items())
    extra = f" 회전 {s['turnYr']:.0f}배/년 평균노출 {s['gross']:.2f}배" if "turnYr" in s else ""
    return (f"{name:38s} 연 {s['cagr']:+6.1f}% 누적 {s['total']:+7.1f}% 최대낙폭 {s['mdd']:6.1f}% 샤프 {s['sharpe']:+.2f} (t {s['t']:+.2f}) "
            f"2024년 이후 t {s.get('t2024', 0):+.2f} · 오른 해 {s['posYears']}/{len(s['years'])} | {yy} |{extra}")


def vol_scale(C, win=30):
    n, m = C.shape
    ret = np.full((n, m), np.nan)
    ret[:, 1:] = C[:, 1:] / C[:, :-1] - 1
    sc = np.full((n, m), np.nan)
    for d in range(win, m):
        sd = np.nanstd(ret[:, d - win + 1:d + 1], axis=1, ddof=1) * math.sqrt(365)
        cnt = np.sum(np.isfinite(ret[:, d - win + 1:d + 1]), axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            sc[:, d] = np.where((cnt >= win - 2) & (sd > 0), np.minimum(1.0, VOL_TARGET / sd), np.nan)
    return sc


def to_weights(P, C, long_only=False):
    """P[종목, 날] = +1/0/-1 → 변동성에 맞춘 비중. 자료가 있는 종목 수로 나눠 전체 합이 1배를 넘지 않게"""
    sc = vol_scale(C)
    live = np.sum(np.isfinite(sc), axis=0)
    P2 = np.maximum(P, 0) if long_only else P
    with np.errstate(divide="ignore", invalid="ignore"):
        W = np.where(np.isfinite(sc), P2 * sc, 0.0) / np.maximum(live, 1)
    return W


# ---------------- 방식 ② 추세 ----------------
def donchian(H, L, C, n_in, n_out):
    n, m = C.shape
    P = np.zeros((n, m))
    for i in range(n):
        pos = 0
        for d in range(m):
            if d >= n_in and np.all(np.isfinite(C[i, d - n_in:d + 1])):
                hi, lo = np.max(H[i, d - n_in:d]), np.min(L[i, d - n_in:d])
                xh, xl = np.max(H[i, d - n_out:d]), np.min(L[i, d - n_out:d])
                c = C[i, d]
                if pos > 0 and c < xl:
                    pos = 0
                elif pos < 0 and c > xh:
                    pos = 0
                if c > hi:
                    pos = 1
                elif c < lo:
                    pos = -1
            else:
                pos = 0
            P[i, d] = pos
    return P


def ema(x, n):
    out = np.full(len(x), np.nan)
    a, v = 2.0 / (n + 1), None
    for i, c in enumerate(x):
        if not np.isfinite(c):
            v = None
            continue
        v = c if v is None else v + a * (c - v)
        out[i] = v
    return out


def ema_cross(C, fast, slow):
    n, m = C.shape
    P = np.zeros((n, m))
    for i in range(n):
        f, s = ema(C[i], fast), ema(C[i], slow)
        first = next((d for d in range(m) if np.isfinite(C[i, d])), m)
        for d in range(first + slow, m):
            if np.isfinite(f[d]) and np.isfinite(s[d]):
                P[i, d] = 1 if f[d] > s[d] else -1
    return P


def tsmom(C, look, every=7):
    n, m = C.shape
    P = np.zeros((n, m))
    for d in range(look, m):
        if d % every == 0:
            with np.errstate(invalid="ignore"):
                r = C[:, d] / C[:, d - look] - 1
            P[:, d] = np.where(np.isfinite(r), np.sign(r), 0)
        else:
            P[:, d] = P[:, d - 1]
    return P


# ---------------- 방식 ③ 강한 것 사고 약한 것 팔기 ----------------
def cross_mom(C, look, k=5, every=7, reverse=False):
    n, m = C.shape
    W = np.zeros((n, m))
    for d in range(look, m):
        if d % every == 0:
            with np.errstate(invalid="ignore"):
                r = C[:, d] / C[:, d - look] - 1
            ok = np.where(np.isfinite(r))[0]
            w = np.zeros(n)
            if len(ok) >= 2 * k + 2:
                order = ok[np.argsort(r[ok])]
                lo, hi = order[:k], order[-k:]
                if reverse:
                    lo, hi = hi, lo
                w[hi], w[lo] = 0.5 / k, -0.5 / k
            W[:, d] = w
        else:
            W[:, d] = W[:, d - 1]
    return W


# ---------------- 방식 ① 펀딩비 받기 ----------------
def carry_static(F, idxs):
    """현물 매수 + 선물 숏을 계속 들고 있음. 포지션 금액 대비 하루 수익 = 그날 펀딩비 평균"""
    r = np.mean(F[idxs], axis=0).copy()
    r[0] -= CARRY_COST
    return r


def carry_rotate(F, C, k=3, look=7, every=7, floor=0.08):
    """매주 직전 7일 펀딩비가 높은 k종목(연 8% 넘는 것만)으로 갈아탐. 넘는 종목이 없으면 쉼"""
    n, m = F.shape
    r = np.zeros(m)
    w = np.zeros(n)
    held = np.zeros(m)
    for d in range(look, m):
        r[d] = float(np.sum(w * F[:, d]))
        held[d] = float(np.sum(w))
        if d % every == 0:
            avg = np.mean(F[:, d - look + 1:d + 1], axis=1) * 365
            ok = np.isfinite(C[:, d]) & np.isfinite(C[:, d - look])
            cand = [i for i in np.argsort(-avg) if ok[i] and avg[i] > floor][:k]
            new = np.zeros(n)
            for i in cand:
                new[i] = 1.0 / k
            r[d] -= float(np.sum(np.abs(new - w))) * CARRY_COST
            w = new
    return r, held


def tsmom_o(C, look, off, every=7):
    n, m = C.shape
    P = np.zeros((n, m))
    for d in range(look, m):
        if d % every == off:
            with np.errstate(invalid="ignore"):
                r = C[:, d] / C[:, d - look] - 1
            P[:, d] = np.where(np.isfinite(r), np.sign(r), 0)
        else:
            P[:, d] = P[:, d - 1]
    return P


def main():
    """실험 21c: '최근 N일 방향' 추세 방식이 설정을 바꿔도 버티는지 (기간 N 6가지 x 갈아타는 요일 7가지 x 종목 묶음 2가지 x 롱숏/롱만)"""
    t0 = time.time()
    kl, fu = synth() if SELFTEST else load()
    days, O, H, L, C, F, last_f = build(kl, fu)
    m = len(days)
    dk = lambda t: datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d")
    print(f"[실험 21c] 자료 {dk(days[0])} ~ {dk(days[-1])} ({m}일), 종목 {len(SYMS)}개")
    warm = 110
    res = {"from": dk(days[0]), "to": dk(days[-1]), "rows": {}}
    majors = [SYMS.index(x) for x in "BTCUSDT ETHUSDT BNBUSDT SOLUSDT XRPUSDT DOGEUSDT ADAUSDT LINKUSDT".split()]
    mask8 = np.zeros((len(SYMS), 1))
    mask8[majors] = 1.0
    sc = vol_scale(C)

    def weights(P, uni, long_only):
        P2 = np.maximum(P, 0) if long_only else P
        ok = np.isfinite(sc) & ((mask8 > 0) if uni == 8 else True)
        live = np.sum(ok, axis=0)
        return np.where(ok, P2 * sc, 0.0) / np.maximum(live, 1)

    def yr(r, y0):
        cut = [x for x, t in zip(r[warm:], days[warm:]) if datetime.fromtimestamp(t / 1000, timezone.utc).year >= y0]
        if len(cut) < 60:
            return 0.0, 0.0
        a = np.asarray(cut)
        return (float(np.prod(1 + a)) ** (365.0 / len(a)) - 1) * 100, float(np.mean(a)) / float(np.std(a, ddof=1)) * math.sqrt(365)

    looks = [14, 21, 30, 45, 60, 90]
    grid = {}
    for uni in (20, 8):
        for lo in (False, True):
            print(f"\n== 종목 {uni}개 · {'롱만' if lo else '롱·숏'} : 기간 N(줄) x 갈아타는 요일(7가지) 의 샤프(전체 기간) / 2024년 이후 샤프 ==")
            allS, all24 = [], []
            for look in looks:
                row, row24 = [], []
                for off in range(7):
                    W = weights(tsmom_o(C, look, off), uni, lo)
                    r, _, _ = simulate(W, O, C, F)
                    s = stats(r, days, start=warm)
                    row.append(s["sharpe"])
                    row24.append(yr(r, 2024)[1])
                    grid[(uni, lo, look, off)] = W
                allS += row
                all24 += row24
                print(f"  N={look:3d}일  전체: " + " ".join(f"{v:+.2f}" for v in row) + f"  (중간 {np.median(row):+.2f})   2024~: " + " ".join(f"{v:+.2f}" for v in row24) + f"  (중간 {np.median(row24):+.2f})")
            key = f"uni{uni}_{'long' if lo else 'ls'}"
            res["rows"][key] = {"medianSharpe": float(np.median(allS)), "minSharpe": float(np.min(allS)), "maxSharpe": float(np.max(allS)),
                                "posShare": float(np.mean(np.asarray(allS) > 0)), "median2024": float(np.median(all24)), "posShare2024": float(np.mean(np.asarray(all24) > 0))}
            print(f"  42가지 요약: 전체 기간 샤프 중간 {np.median(allS):+.2f} (최저 {np.min(allS):+.2f} ~ 최고 {np.max(allS):+.2f}), +인 비율 {np.mean(np.asarray(allS) > 0) * 100:.0f}% | "
                  f"2024년 이후 샤프 중간 {np.median(all24):+.2f} (최저 {np.min(all24):+.2f} ~ 최고 {np.max(all24):+.2f}), +인 비율 {np.mean(np.asarray(all24) > 0) * 100:.0f}%")

    print("\n== 고르지 않고 전부 섞은 판 (기간 21·30·45·60일 x 요일 7가지의 평균 비중) — 실제로 돌린다면 이 모양 ==")
    for uni in (20, 8):
        for lo in (False, True):
            W = sum(grid[(uni, lo, look, off)] for look in (21, 30, 45, 60) for off in range(7)) / 28.0
            for label, kw, Wx in (("", {}, W), (" · 비용 2배", {"cost": COST * 2}, W), (" · 하루 늦게 체결", {}, np.concatenate([np.zeros((W.shape[0], 1)), W[:, :-1]], axis=1))):
                r, turn, gross = simulate(Wx, O, C, F, **kw)
                s = stats(r, days, turn, gross, start=warm)
                a24, s24 = yr(r, 2024)
                name = f"섞은 판 · 종목 {uni}개 · {'롱만' if lo else '롱·숏'}{label}"
                res["rows"][name] = {**s, "cagr2024": a24, "sharpe2024": s24}
                yy = " ".join(f"{y}:{v:+.0f}%" for y, v in s["years"].items())
                print(f"{name:34s} 연 {s['cagr']:+6.1f}% 낙폭 {s['mdd']:6.1f}% 샤프 {s['sharpe']:+.2f} (t {s['t']:+.2f}) | 2024년 이후 연 {a24:+.1f}% 샤프 {s24:+.2f} | {yy} | 회전 {s['turnYr']:.0f}배/년 노출 {s['gross']:.2f}배")
    with open("bt_summary.json", "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(f"\n끝 · {time.time() - t0:.0f}초")


if __name__ == "__main__":
    main()

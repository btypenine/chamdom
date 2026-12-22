# -*- coding: utf-8 -*-
"""
참돔 트레이드 바이낸스 선물 엔진 — 모의매매 + (사용자가 켜면) 실전 통과 규칙만 실주문

실주문 조건 (모두 만족해야 함, 하나라도 아니면 모의로 처리)
- bot_config.env: BINANCE_TRADE_MODE=live + BINANCE_API_KEY/BINANCE_SECRET_KEY
- 그 규칙이 모의 5회 이상에서 거래당 +0.15% 이상으로 '통과'(proven)
- 오늘(09시 기준) 실주문 손실이 BINANCE_DAILY_LOSS_USDT 미만, 실보유 수 < BINANCE_MAX_LIVE
- 업비트 봇이 대시보드에서 '일시정지' 상태가 아님
- 레버리지 1배·격리 마진 고정, 매도는 reduceOnly 로만 정리

돈 지키기 (11-06 추가)
- 실주문 진입 즉시 거래소에 보호 손절(STOP_MARKET, Algo 주문) — PC가 꺼져도 손절이 걸림. 못 걸면 바로 정리
- 월 손실 한도(BINANCE_MONTH_LOSS_USDT), 연속 3번 손실이면 2시간 쉼 (대시보드에서 승인하면 바로 다시 거래)
- 실주문 금액은 규칙이 이익일 확률로 0.5~2배, 누적 이익이 나면 판을 키우고 손실이면 줄임

진화 (11-06 추가)
- 잘된 규칙의 조건 조합을 유전자 풀에 모아, 새 전략 일부를 변이·교배로 만듦 (종목을 넘나들며 섞임)
- 진화 출신과 무작위 출신의 실제 성적을 따로 재서, 진화가 이기면 진화 비율을 늘리고 지면 줄임
(아래는 1단계 설명)
참돔 트레이드 바이낸스 선물 엔진 — 1단계: 모의매매 전용

근거 (bt-lab 3차, 11-01): 보지 않은 다음 구간, 25종목 × 8창
- 15분봉 선물 비용·롱+숏 거래당 +0.318%(189건), 5분봉 +0.132%(166건) — 업비트 롱만은 -0.28~-0.77%
- 주의: 수익 대부분이 숏(시험 기간 BTC -3~-9% 하락장), 펀딩비 미반영, 업비트 시세로 근사 → 실제 바이낸스 시세로 모의 검증 필요

하는 일
- 바이낸스 USDⓈ-M 무기한 선물 중 24시간 거래대금 상위 종목 선정 (공개 시세만 사용, 키 불필요)
- 15분봉, 업비트 봇과 같은 무작위 조건 조합 백테스트로 롱·숏 전략을 함께 골라 신호가 나오면 '모의' 진입
- 익절·손절·보유시간 관리, 규칙별 실전(모의) 성적 장부, 대시보드(status/binance)와 보고서 파일로 기록
- 실제 주문은 2단계에서, 모의 성적 확인 + 사용자 승인 후에만 추가함

실행: start_binance.bat (같은 폴더의 chamdom_bot.py 와 bot_config.env 필요)
"""
import hashlib
import hmac
import json
import math
import os
import random
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

try:
    import requests
except ImportError:
    print("필요 패키지가 없습니다:  python -m pip install requests pyjwt")
    sys.exit(1)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import chamdom_bot as cb          # 전략 생성·백테스트·지표·Firebase 연결을 그대로 씀

# 이 엔진이 새로 쓰는 대시보드 설정 — 같은 폴더의 공용 파일(chamdom_bot.py)이 아직 옛 버전이어도 받아들이게 여기서도 등록
cb.APP_SETTINGS.setdefault("BINANCE_SIDE_CAP", ("num", (0, 10)))
cb.APP_SETTINGS.setdefault("BINANCE_TREND_PAPER", ("choice", ("off", "on")))
cb.APP_SETTINGS.setdefault("BINANCE_AI_MODE", ("choice", ("off", "on")))
cb.APP_SETTINGS.setdefault("BINANCE_AI_MODEL", ("choice", ("claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5")))
cb.APP_SETTINGS.setdefault("BINANCE_AI_EVERY_MIN", ("num", (15, 240)))
cb.APP_SETTINGS.setdefault("BINANCE_AI_GUARD_PCT", ("num", (1, 30)))
cb.APP_SETTINGS.setdefault("BINANCE_AI_STOP_PCT", ("num", (3, 50)))
cb.APP_SETTINGS.setdefault("BINANCE_AI_STYLE", ("choice", ("active", "careful")))
cb.APP_SETTINGS.setdefault("BINANCE_SLOW_MODE", ("choice", ("off", "on")))

FAPI = "https://fapi.binance.com"
KST = timezone(timedelta(hours=9))
STATE_FILE = os.path.join(BASE_DIR, "binance_state.json")
LOG_FILE = os.path.join(BASE_DIR, "binance.log")
UPDATE_URL = "https://raw.githubusercontent.com/btypenine/chamdom/main/bot/binance_bot.py"
RESTART_CODE = 3

# 선물 조건
FEE = 0.0005                      # 시장가(taker) 수수료, 일반 등급
SLIP = 0.0002                     # 체결 밀림 가정
TF = 15                           # 봉 길이(분) — 실험에서 가장 좋았던 15분봉
TRAIN_BARS = 1920                 # 학습 20일
TOP_N = 20                        # 거래대금 상위 종목 수
RESELECT_HOURS = 4                # 전략 다시 고르는 주기
FUNDING_CHECK_SEC = 300           # 펀딩비(관찰 전용): 5분마다 예상 펀딩비를 읽어 보유 포지션에 정산 시점마다 누적 (손익·판정에는 안 씀)
FUND_HOT_PCT = 0.10               # 펀딩비 경고(관찰 전용): 다음 정산 예상 펀딩이 내 쪽에 이만큼(%) 이상 불리하면 '펀딩 과열' 표시 (매매엔 안 씀)
REGIME_BARS = 96                  # 시장 국면(관찰 전용): BTC 최근 24시간(15분봉 96개) 변화로 나눔
REGIME_UP, REGIME_DOWN = 1.5, -1.5   # +1.5% 이상 상승장, -1.5% 이하 하락장, 그 사이 횡보
BF_BARS, BF_HI = 8, 1.0             # BTC 흐름 관찰(관찰 전용): 진입 때 BTC 최근 2시간(15분봉 8개)이 내 방향과 1.0% 이상 반대면 '역행'
PAPER_USDT = 100.0                # 모의 1회 진입 금액(USDT, 레버리지 1배)
GB_ARM = 0.5                      # 관찰 전용: 익절까지 가격 움직임의 50% 이상 갔다가
GB_FLOOR = 0.0                    #   진입가(움직임 0%)까지 되밀리면 "여기서 본전 정리했다면" 손익을 기록 (실제 청산은 그대로)
DC_SL = 4.0                       # 관찰 전용: 손절폭이 4% 이상으로 넓은 거래가
DC_CUT = 2.5                      #   순손익 -2.5% 이하로 빠진 첫 순간 "여기서 일찍 끊었다면" 손익을 기록 (실제 청산은 그대로)
DEEP_CUT_LIVE = False             # 대시보드 설정 BINANCE_DEEP_CUT=on 일 때만: 위 표시가 붙은 '실주문'을 그 자리에서 정리(모의는 계속 관찰만)
REENTRY_SKIP_LIVE = False         # 대시보드 설정 BINANCE_REENTRY_SKIP=on 일 때만: 같은 종목·같은 방향이 손절된 뒤 6시간 안의 재진입은 새 실주문 대신 모의로 (기본 꺼짐 = 기존 동작)
REENTRY_SKIP_SIDES = ("long", "short")  #   =long 이면 롱 재진입만 모의로(숏 재진입은 실주문 그대로)
REGIME_FOCUS_LIVE = False         # 대시보드 설정 BINANCE_REGIME_FOCUS=on 일 때만: 지금 시장 국면(BTC 24시간)에서 그 방향 실주문 성적이 약하면(15회↑·평균 마이너스) 새 실주문 대신 모의로 (기본 꺼짐 = 기존 동작)
RF_MIN_N = 15                     #   국면×방향 실주문 최소 표본
WEAK_HOUR_LIVE = False            # 대시보드 설정 BINANCE_WEAK_HOUR=on 일 때만: 지금 한국시간 4시간 구간의 최근 실주문 성적이 약하면 새 실주문 대신 모의로 (기본 꺼짐 = 기존 동작)
WH_MIN_N = 8                      #   약한 구간 판단: 최근 청산 100건 중 그 구간 실주문 8회 이상 + 평균 마이너스 + USDT 합계 마이너스
TR_HOURS = 4                      # 관찰 전용: 익절로 끝난 거래가 그 뒤 4시간 동안 같은 방향으로 더 갔는지 기록 (익절폭·트레일링 판단 근거)
TR_MAX_OPEN = 40                  #   동시에 추적하는 익절 건 최대 수 (넘으면 오래된 것부터 버림)
SW_LOOK, SW_MIN = 20, 10          # 관찰 전용 '약한 방향': 같은 방향 최근 모의 20회(최소 10회) 평균이 0 미만이면 진입에 표시만 함
AI_MODE = False                    # 대시보드 설정 BINANCE_AI_MODE=on + bot_config.env 의 ANTHROPIC_API_KEY 가 있을 때만: 종목·방향·금액·청산을 AI가 정함 (기본 꺼짐 = 기존 동작)
AI_MODEL = "claude-sonnet-5-5"     # BINANCE_AI_MODEL
AI_EVERY_MIN = 60.0                # BINANCE_AI_EVERY_MIN: AI가 판단하는 간격(분) 15~240
AI_GUARD_PCT = 5.0                 # BINANCE_AI_GUARD_PCT: 24시간 총자산 최고점 대비 이만큼(%) 줄면 전부 정리하고 멈춤
AI_STOP_PCT = 10.0                 # BINANCE_AI_STOP_PCT: AI 진입마다 거는 바깥 손절(진입가 대비 %) — PC·AI가 멈춰도 거래소가 끊어 줌
AI_STYLE = "active"                # BINANCE_AI_STYLE: active = 적극(작은 수익을 여러 번, 진입마다 AI가 익절·손절·보유 시간을 정하고 엔진이 닿는 즉시 정리) · careful = 신중(근거가 뚜렷할 때만, 12-13 처음 방식)
AI_TP_RANGE = (0.3, 50.0)          # AI가 정하는 익절 폭(%) 허용 범위 — 밖이면 익절선 없이 AI가 다음 판단 때 정리
AI_SL_MIN = 0.3                    # AI가 정하는 손절 폭(%) 최소. 최대는 AI_STOP_PCT
AI_HOLD_MIN = 15                   # AI가 정하는 최대 보유 시간(분) 최소
AI_MAX_HOLD_DAYS = 30              # AI 포지션은 시간 제한 없이 AI가 정리. 다만 이 기간을 넘기면 정리
AI_MIN_USDT = 10.0                 # AI 진입 최소 금액
AI_TOP_N = 60                      # AI가 보는 대상: 거래대금 상위 이만큼(규칙 엔진이 규칙을 찾았는지와 무관) + 보유 종목
AI_FLOW_RECENT = 30                # 1시간 등락 구간별 성적에서 누적 옆에 따로 보여 주는 최근 거래 수(구간마다). 누적이 이보다 많을 때만 보임
# 느린 추세 방식(대표님 지시 12-22, bt-lab 실험 21~21d): 하루 한 번 일봉으로 종목마다 '최근 몇 주 방향' 점수를 내고,
#   점수가 단계(-1, -0.5, 0, +0.5, +1)를 넘나들 때만 정리 후 다시 진입. AI 호출 없음. 규칙 신호는 모의로만 기록.
#   지키는 것: 24시간 낙폭 차단(BINANCE_AI_GUARD_PCT, AI 방식과 같은 장치) · 진입마다 거래소 비상 손절 · 레버리지 1배·격리
SLOW_MODE = False                  # BINANCE_SLOW_MODE=on (기본 꺼짐 = 기존 동작). AI 판단 방식이 켜져 있으면 AI가 우선
SLOW_SYMS = ("ETHUSDT", "BNBUSDT", "SOLUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT", "BCHUSDT", "DOTUSDT",
             "TRXUSDT", "UNIUSDT", "ATOMUSDT", "NEARUSDT", "ETCUSDT", "XLMUSDT", "FILUSDT", "AAVEUSDT")   # 2020년부터 있던 20종목에서 BTC(최소 주문 100 USDT)·XRP(보호 코인) 뺌
SLOW_LOOKS = (21, 30, 45, 60)      # 방향을 보는 기간(일) — 하나를 고르지 않고 전부 섞음
SLOW_SMOOTH = 7                    # 최근 7일 치 신호를 평균(갈아타는 요일을 고르지 않은 것과 같음)
SLOW_VOL_DAYS, SLOW_VOL_TARGET = 30, 0.5   # 종목 비중 = 총자산 ÷ 종목 수 × min(1, 연 50% ÷ 그 종목 30일 변동성)
SLOW_HYST = 0.35                   # 점수가 지금 단계에서 이만큼 넘게 벗어나야 단계를 바꿈(잦은 갈아타기 방지)
SLOW_STOP_PCT = 30.0               # 진입가 대비 비상 손절(%) — 거래소에도 그 바깥(여유폭)에 걸림
SLOW_MIN_USDT = 10.0               # 이보다 작은 진입은 하지 않음
SLOW_AFTER_SEC = 600               # 일봉이 바뀐 뒤(UTC 00:00 = 한국 09:00) 이만큼 지나서 점검 = 09:10
SLOW_RETRY_SEC, SLOW_RETRY_MAX = 600, 3
AI_RETRY_SEC = 300                 # AI 호출이 실패하면 이만큼 뒤에 다시
AI_MAX_TOKENS = 6000               # AI 답 길이 상한(토큰). 상한일 뿐 쓴 만큼만 과금. 12-14 적극 성향에서 답이 평균 2,800으로 예전 상한 3,000에 걸려 잘린 판단(JSON 깨짐)이 6번 나와 올림
SIDE_CAP_LIVE = 0                 # 대시보드 설정 BINANCE_SIDE_CAP: 같은 방향(롱끼리·숏끼리) 실보유를 이 개수까지만. 0 = 제한 없음(기본 = 기존 동작)
                                  #   bt-lab 실험 8(11-24, 실제 선물 15분봉 125일·40종목): 제한 없음 대비 3개 제한은 거래당 성적은 같고(-0.007% → -0.017%, 차이는 오차 범위)
                                  #   최대 낙폭 -115 → -57 USDT, 최악의 하루 -29 → -13 USDT (1회 50 USDT 기준). 넘는 신호는 모의로만 기록
# 추세 묶음 모의(관찰 전용, 실주문 없음): 대시보드 설정 BINANCE_TREND_PAPER=on 일 때만 (기본 꺼짐 = 기존 동작)
#   거래대금(최근 7일) 상위 TREND_N 종목 중 최근 TREND_F일(직전 1일 제외) 가장 많이 오른 TREND_K개 롱 + 가장 많이 내린 TREND_K개 숏, 금액 맞춤
#   7묶음: 매일 UTC 0시 10분 뒤(한국 09:10) 그 요일 묶음 하나만 교체 → 묶음마다 7일 보유. 손익·펀딩비·비용을 따로 기록
#   bt-lab 실험 11·13(4시간봉 2년·상장폐지 포함 851종목): 상위100·위아래10 7묶음 주당 +1.29%(t 2.02, 낙폭 -28%p), 가짜 순위 40번은 모두 더 낮음,
#   단 수익의 절반 이상이 펀딩비이고 해마다 보면 t<1 → 8주 이상 모의로 지켜본 뒤 실주문 여부를 사용자가 결정
TREND_PAPER = False
TREND_N, TREND_K, TREND_F = 100, 10, 14
TREND_CAND = 180                  # 거래대금(24시간) 상위 이만큼만 일봉을 읽어 7일 거래대금을 셈 (하루 1번, 별도 스레드)
TREND_COST = 2 * (FEE + SLIP)     # 새로 들어가는 종목 왕복 비용 (전 묶음에서 같은 방향으로 이어지는 종목은 0)
TREND_HIST = 120
# --- 거래 장부·채점 기록 (기록 전용 · 2026-12-10): 주문·규칙 판정·실주문 판단에는 전혀 안 씀 ---
MKT_TICK_SEC = 60                 # 시장 지표(BTC 가격 + 거래 대상 평균 지수) 갱신 주기(초)
MKT_STALE_SEC = 600               # 이보다 오래된 시장 지표는 장부에 적지 않음(빈 값)
MKT_MIN_SYMS = 3                  # 평균 지수는 직전과 겹치는 종목이 이만큼 이상일 때만 이어 붙임
INCOME_TICK_SEC = 600             # 수수료·펀딩비 실제 내역(읽기 전용 조회)을 밀린 날이 있을 때 확인하는 주기(초)
INCOME_IDLE_SEC = 3600            #   밀린 날이 없으면 1시간마다
INCOME_FAIL_SEC = 6 * 3600        #   조회가 실패하면 6시간 쉼
INCOME_DAYS_PER_TICK = 3          # 한 번에 받아 적는 거래일 수(처음엔 지난 날을 조금씩 채움)
INCOME_BACKFILL_DAYS = 45         # 처음 켰을 때 거슬러 올라가는 날 수
MAX_OPEN = 10                     # 동시 모의 보유 최대
# 확장형(wide): 대상 종목 2배 → 거래 기회 2배. 대시보드 설정 BINANCE_STYLE=wide 일 때만 (기본 swing = 기존 동작)
# bt-lab 11-07: 보지 않은 다음 10일 — 20종목 134회 거래당 +0.206% / 40종목 284회 +0.284% (회전형 작은 익절은 -0.12~-0.20%로 탈락)
STYLE = "swing"
WIDE_TOP_N = 40
WIDE_MAX_OPEN = 20                # 동시 모의 보유
EXCLUDE = {"USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "BTCDOMUSDT"}
RULE_EVAL = 5                     # 규칙 판정 시작 횟수 (업비트 봇과 같음)
RULE_PROMOTE_MIN_AVG = 0.15
ADOPT_TP, ADOPT_SL, ADOPT_HOURS = 2.0, -3.0, 24   # 봇이 놓친 실제 포지션을 넘겨받을 때(짝 모의 포지션이 없으면) 익절·손절·최대 보유
STICKY_IDLE_HOURS = 24            # 검증 중 규칙은 재선정 때 유지, 단 이 시간 동안 한 번도 신호가 없으면 교체
SIDE_GATE_MIN_N = 50              # (선택) 방향별 통과 기준: 모의 50회 이상
SIDE_GATE_MIN_AVG = 0.30          #   거래당 +0.30% 이상

# 돈 지키기 (실주문에만 적용, 모의에는 영향 없음)
EXCHANGE_STOP_BUFFER = 0.5        # 거래소 보호 손절: 봇 손절가보다 0.5%p 더 바깥 (평소엔 봇이 먼저 정리, PC가 멈추면 거래소가 정리) · 대시보드 설정 BINANCE_STOP_BUFFER(0.2~0.5)로 좁힐 수 있음
EXCHANGE_CHECK_SEC = 60           # 실보유가 거래소에서 정리됐는지 확인하는 주기(초)
STOP_FAIL_BLOCK_HOURS = 6         # 보호 손절을 못 걸면 바로 정리하고 이 시간 동안 실주문 쉼
LOSS_STREAK_MAX = 3               # 실주문 연속 손실 이 횟수면
LOSS_STREAK_REST_HOURS = 2        #   이 시간 동안 새 실주문 쉼 (대시보드에서 승인하면 바로 해제)
RESUME_CHECK_SEC = 60             # 쉬는 동안 대시보드 '쉼 해제 승인'을 확인하는 주기(초)
MONTH_LOSS_DEFAULT = 40.0         # 월 실주문 손실 한도 기본값(USDT) — 대시보드 BINANCE_MONTH_LOSS_USDT 로 변경

# 테스트 실주문 (사용자가 대시보드에서 직접 누를 때만, 한 번 누르면 한 건)
TEST_CHECK_SEC = 60               # 대시보드 '테스트 실주문' 버튼을 확인하는 주기(초) — 웹페이지 읽기 한도(하루 5만) 아끼려고 1분
DASH_READ_FALLBACK_EVERY = 5      # 대시보드 버튼 값은 status/settings 문서만 읽고, 예비(사용자 문서)는 5번에 1번만 같이 읽음
DASH_READ_BACKOFF_SEC = 600       # 읽기 한도 초과(429)면 버튼 확인만 10분 쉼(매매·보유 관리는 계속)
TEST_MAX_AGE_SEC = 600            # 누른 지 이보다 오래된 요청은 실행하지 않음(봇이 꺼져 있다 나중에 켜져도 뒤늦게 주문 안 나가게)
TEST_TP, TEST_SL = 1.0, -1.0      # 익절 +1%(순익 기준) · 손절 -1%
TEST_HOLD_BARS = 16               # 최대 보유 16봉(15분봉 → 4시간), 넘으면 정리

# 대시보드 대응 명령 (11-23 대표님 지시 "필요한 순간에 대응할 수 있게"): 화면에서 직접 누른 것만, 한 명령은 한 번만 실행
CMD_POLL_SEC = 10                 # 명령 확인 주기(초) — status/settings 문서 1개만 읽음(하루 약 8천 회, 한도 5만)
CMD_MAX_AGE_SEC = 180             # 누른 지 3분 넘은 명령은 실행하지 않음 (PC가 꺼져 있다 켜져도 뒤늦게 정리 주문이 나가지 않게)
CMD_NAMES = {"pause": "새 진입 멈춤", "resume": "거래 재개", "close": "종목 정리", "closeSide": "한쪽 방향 정리",
             "closeAll": "전부 정리", "breakeven": "본전 손절 올리기"}
MANUAL_CLOSE = "수동 정리(대시보드)"
BE_MIN_PCT = 0.3                  # 본전 손절 올리기: 지금 순손익이 이만큼(%) 이상인 실보유만
BE_LOCK_PCT = 0.05                # 올린 손절에 걸려도 수수료 빼고 이만큼(%)은 남게
# 승인·요청 연결 (11-23: 업비트 봇 종료로 넘겨받음 · 운영자 PC만)
BRIDGE_INBOX_SEC = 60             # 대시보드 승인·요청함 확인 주기(초)
BRIDGE_SUG_SEC = 30 * 60          # 친구 제안함 확인 주기(초)
BRIDGE_STALE_SEC = 10 * 60        # 업비트 봇 보고서(report.json)가 이만큼 그대로면 엔진이 승인·요청 장부를 그 파일에도 적어 둠

# 성적 기반 실주문 금액 (확률이 높은 규칙에 더, 약한 규칙엔 덜 — 사람이 정하지 않고 결과로 정함)
PRIOR_N = 5                       # 아직 거래가 적은 규칙은 '평균 0' 쪽으로 당겨 봄 (5회분 무게)
PRIOR_SD = 2.0                    # 거래당 손익 흩어짐 기본 추정(%)
SIZE_MIN_X, SIZE_MAX_X = 0.5, 2.0 # 기본 금액의 0.5~2배
SIZE_SKIP_P = 0.40                # 이익일 확률이 40% 미만이면 실주문 대신 모의
BANK_X = 15                       # 실주문 누적 이익 ÷ (기본 금액 × 15) 만큼 판을 키우거나 줄임 (0.5~2배)

# 진화 (잘된 규칙의 '유전자'를 모아 변이·교배로 새 전략을 만들고, 무작위보다 나은지 스스로 재서 비율을 조절)
GENE_POOL_MAX = 40                # 유전자 풀 크기
GENE_MIN_N = 3                    # 이만큼 거래한 규칙부터 풀에 들어갈 자격
EVO_SHARE_START = 0.30            # 새 전략 시도 중 진화 출신 비율 시작값
EVO_SHARE_MIN, EVO_SHARE_MAX = 0.15, 0.75
EVO_JUDGE_N = 10                  # 진화·무작위 출신 각각 이만큼 거래가 쌓이면 비율 조절 시작


def log(msg):
    line = f"[{datetime.now(KST).strftime('%m-%d %H:%M:%S')}] [바이낸스] {msg}"
    print(line, flush=True)
    ACT.append(line[1:15] + " " + msg)
    del ACT[:-60]
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


ACT = []


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("strategies", {})        # {symbol: {"side": long|short, "spec":..., stats...}}
    s.setdefault("positions", {})         # {symbol: {...}}
    s.setdefault("ruleBook", {})
    s.setdefault("ledger", {"trades": 0, "wins": 0, "pnlUsdt": 0.0, "sumPct": 0.0,
                            "long": {"n": 0, "sumPct": 0.0}, "short": {"n": 0, "sumPct": 0.0}})
    s.setdefault("lastSelect", 0)
    s.setdefault("lastBar", {})
    s.setdefault("tradeLog", [])
    s.setdefault("genePool", [])          # [{"side", "spec", "fit", "n", "rid", "gen", "symbol"}]
    s.setdefault("evo", {"share": EVO_SHARE_START, "evo": {"n": 0, "sumPct": 0.0}, "rand": {"n": 0, "sumPct": 0.0},
                         "maxGen": 0, "born": 0})
    s.setdefault("guard", {"streak": 0, "restUntil": 0, "blockUntil": 0, "blockWhy": ""})
    s.setdefault("regimeStats", {})      # 관찰 전용: {"paper|하락|short": {"n","wins","sumPct"}} — 매매에는 안 씀
    s.setdefault("regimeFlipStats", {})  # 관찰 전용: {"live|flip|short": {"n","wins","sumPct"}} — 진입 때와 청산 때 국면이 다른지(flip/same)
    return s


def save_state(s):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def ledger_append(name, row):
    """보고서 폴더의 장부 파일(JSONL) 끝에 한 줄 추가 — 기록 전용. 보고서 폴더가 없는 PC(지인용)에서는 아무것도 안 함"""
    if not cb.REPORT_DIR:
        return False
    os.makedirs(cb.REPORT_DIR, exist_ok=True)
    with open(os.path.join(cb.REPORT_DIR, name), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return True


# ---------------- 바이낸스 공개 시세 ----------------
def get(path, params=None):
    for a in range(5):
        r = requests.get(FAPI + path, params=params or {}, timeout=10)
        if r.status_code in (418, 429):
            time.sleep(2 + a * 2)
            continue
        if r.status_code != 200:
            raise RuntimeError(f"바이낸스 {path} 실패 {r.status_code}: {r.text[:120]}")
        return r.json()
    raise RuntimeError("바이낸스 요청 한도 초과")


def top_symbols(n=TOP_N):
    info = get("/fapi/v1/exchangeInfo")
    perp = {s["symbol"] for s in info["symbols"]
            if s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"}
    tick = get("/fapi/v1/ticker/24hr")
    protected = {c + "USDT" for c in cb.PROTECTED_COINS} | {"1000" + c + "USDT" for c in cb.PROTECTED_COINS}
    rows = [(float(t["quoteVolume"]), t["symbol"]) for t in tick
            if t["symbol"] in perp and t["symbol"] not in EXCLUDE and t["symbol"] not in protected]   # 보호 코인(XRP 등)은 선물에서도 제외
    rows.sort(reverse=True)
    return [sym for _, sym in rows[:n]]


def klines(symbol, total):
    """15분봉 total개, 오래된 것 → 최신, 업비트 캔들 모양으로 변환 (진행 중인 봉 제외)"""
    out, end = [], None
    while len(out) < total:
        p = {"symbol": symbol, "interval": f"{TF}m", "limit": min(1500, total - len(out) + 1)}
        if end:
            p["endTime"] = end
        data = get("/fapi/v1/klines", p)
        if not data:
            break
        out = data + out
        end = data[0][0] - 1
        if len(data) < p["limit"]:
            break
        time.sleep(0.1)
    now = int(time.time() * 1000)
    rows = [k for k in out if k[6] < now]           # 닫힌 봉만
    return [{"opening_price": float(k[1]), "high_price": float(k[2]), "low_price": float(k[3]),
             "trade_price": float(k[4]), "candle_acc_trade_volume": float(k[5]), "t": k[0]} for k in rows[-total:]]


def inverted(cl):
    return [{"opening_price": 1 / c["opening_price"], "high_price": 1 / c["low_price"], "low_price": 1 / c["high_price"],
             "trade_price": 1 / c["trade_price"], "candle_acc_trade_volume": c["candle_acc_trade_volume"], "t": c["t"]}
            for c in cl]


def slow_score(c):
    """c = 끝난 날의 종가 목록(오래된 것 → 최근). → (점수 -1~+1, 비중 줄임 0~1) 또는 None(자료 부족)
    점수 = 기간 SLOW_LOOKS 마다, 최근 SLOW_SMOOTH 일 각각에 대해 '그날 종가가 기간 전보다 높으면 +1, 낮으면 -1' 의 평균"""
    need = max(SLOW_LOOKS) + SLOW_SMOOTH
    if len(c) < need + 1 or len(c) < SLOW_VOL_DAYS + 1 or any(not (x > 0) for x in c[-(need + 1):]):
        return None
    tot = 0
    for look in SLOW_LOOKS:
        for k in range(SLOW_SMOOTH):
            a, b = c[-1 - k], c[-1 - k - look]
            tot += 1 if a > b else (-1 if a < b else 0)
    score = tot / float(len(SLOW_LOOKS) * SLOW_SMOOTH)
    r = [c[i] / c[i - 1] - 1 for i in range(len(c) - SLOW_VOL_DAYS, len(c))]
    mu = sum(r) / len(r)
    vol = math.sqrt(sum((x - mu) ** 2 for x in r) / (len(r) - 1)) * math.sqrt(365)
    return score, (min(1.0, SLOW_VOL_TARGET / vol) if vol > 0 else 0.0)


def slow_level(score, cur, hyst=None):
    """점수를 단계(-1, -0.5, 0, +0.5, +1)로. 지금 단계 cur 에서 hyst 넘게 벗어났을 때만 바꿈"""
    hyst = SLOW_HYST if hyst is None else hyst
    q = max(-1.0, min(1.0, round(score * 2) / 2.0))
    return q if (q != cur and abs(score - cur) >= hyst) else cur


def prices(symbols):
    data = get("/fapi/v1/ticker/price")
    want = set(symbols)
    return {d["symbol"]: float(d["price"]) for d in data if d["symbol"] in want}


# ---------------- 실주문 (서명 요청) ----------------

def trend_pick(rows, n=None, k=None):
    """rows=[(종목, 7일 거래대금, F일 수익률)] → (롱 목록, 숏 목록). 종목이 2K개보다 적으면 ([], [])"""
    n, k = n or TREND_N, k or TREND_K
    uni = sorted(rows, key=lambda r: -r[1])[:n]
    if len(uni) < 2 * k:
        return [], []
    order = sorted(uni, key=lambda r: r[2])
    return [r[0] for r in order[-k:]][::-1], [r[0] for r in order[:k]]


def trend_close(tr, marks):
    """끝난 묶음 하나의 성적(포지션당 평균 %, 비용·펀딩 포함). marks 에 없는 종목(상장폐지 등)은 마지막으로 본 가격"""
    g_l, g_s, fs, cs, n = 0.0, 0.0, 0.0, 0.0, 0
    for side, sign in (("L", 1), ("S", -1)):
        for sym, q in (tr.get(side) or {}).items():
            ex = marks.get(sym) or q.get("lp") or q["e"]
            g = sign * (ex / q["e"] - 1) * 100
            if sign > 0:
                g_l += g
            else:
                g_s += g
            fs += q.get("f", 0.0)
            cs += q.get("c", 0.0) * 100
            n += 1
    if not n:
        return None
    nl, ns = max(1, len(tr.get("L") or {})), max(1, len(tr.get("S") or {}))
    return {"n": n, "price": round((g_l + g_s) / n, 3), "fund": round(fs / n, 3), "cost": round(-cs / n, 3),
            "pct": round((g_l + g_s + fs - cs) / n, 3), "long": round(g_l / nl, 3), "short": round(g_s / ns, 3)}


def trend_select():
    """추세 묶음 고르기(공개 시세만, 주문 없음): (롱, 숏, {종목: 표시 가격})"""
    info = get("/fapi/v1/exchangeInfo")
    perp = {s["symbol"] for s in info["symbols"]
            if s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"}
    protected = {c + "USDT" for c in cb.PROTECTED_COINS} | {"1000" + c + "USDT" for c in cb.PROTECTED_COINS}
    tick = get("/fapi/v1/ticker/24hr")
    cand = sorted(((float(t["quoteVolume"]), t["symbol"]) for t in tick
                   if t["symbol"] in perp and t["symbol"] not in EXCLUDE and t["symbol"] not in protected), reverse=True)
    now_ms, rows = int(time.time() * 1000), []
    for _, sym in cand[:TREND_CAND]:
        try:
            d = get("/fapi/v1/klines", {"symbol": sym, "interval": "1d", "limit": TREND_F + 4})
        except Exception:
            continue
        closed = [x for x in d if x[6] < now_ms]
        if len(closed) >= TREND_F + 2:
            a, b = float(closed[-2][4]), float(closed[-2 - TREND_F][4])
            if a > 0 and b > 0:
                rows.append((sym, sum(float(x[7]) for x in closed[-7:]), a / b - 1))
        time.sleep(0.05)
    longs, shorts = trend_pick(rows)
    marks = {}
    for x in get("/fapi/v1/premiumIndex"):
        try:
            marks[x["symbol"]] = float(x["markPrice"])
        except (KeyError, TypeError, ValueError):
            pass
    return [s for s in longs if marks.get(s)], [s for s in shorts if marks.get(s)], marks


CLOCK_RESYNC_SEC = 600                                       # 서버 시각 차이를 10분마다 다시 잼


class Live:
    def __init__(self, key, secret):
        self.key, self.secret = key, secret
        self.offset = 0
        self.synced_at = 0.0
        self.filters = {}
        self.prepared = set()

    def sync(self):
        d = get("/fapi/v1/time")
        self.offset = d["serverTime"] - int(time.time() * 1000)
        self.synced_at = time.time()

    def call(self, method, path, params=None, _retry=True):
        # PC 시계는 조금씩 어긋나므로 서버 시각과의 차이를 주기적으로 다시 잼 (시작할 때 한 번만 재서 12-10 18:40부터 -1021 거절이 이어졌음)
        if time.time() - self.synced_at > CLOCK_RESYNC_SEC:
            try:
                self.sync()
            except Exception:
                pass                                         # 시각 조회가 잠깐 안 되면 직전 값으로 계속
        p = dict(params or {})
        p["timestamp"] = int(time.time() * 1000) + self.offset
        p["recvWindow"] = 5000
        q = urlencode(p)
        q += "&signature=" + hmac.new(self.secret.encode(), q.encode(), hashlib.sha256).hexdigest()
        r = requests.request(method, f"{FAPI}{path}?{q}", headers={"X-MBX-APIKEY": self.key}, timeout=10)
        try:
            data = r.json()
        except ValueError:
            data = {"msg": r.text[:200]}
        if r.status_code != 200:
            if data.get("code") == -1021 and _retry:
                # 시각 어긋남 거절은 거래소가 요청을 처리하기 전에 막은 것이라(주문이 들어가지 않음) 시각을 다시 재고 한 번만 다시 보냄
                old = self.offset
                try:
                    self.sync()
                except Exception:
                    pass
                else:
                    log(f"[안내] PC 시계가 바이낸스 서버와 어긋나 다시 맞춤 ({old:+d}ms → {self.offset:+d}ms) · {path} 다시 보냄")
                    return self.call(method, path, params, _retry=False)
            raise RuntimeError(f"바이낸스 {path} 실패 {r.status_code} 코드 {data.get('code')}: {data.get('msg')}")
        return data

    def load_filters(self):
        info = get("/fapi/v1/exchangeInfo")
        for s in info["symbols"]:
            f = {x["filterType"]: x for x in s["filters"]}
            lot = f.get("MARKET_LOT_SIZE") or f.get("LOT_SIZE") or {}
            self.filters[s["symbol"]] = {"step": float(lot.get("stepSize", 0.001)), "minQty": float(lot.get("minQty", 0)),
                                         "minNotional": float((f.get("MIN_NOTIONAL") or {}).get("notional", 5)),
                                         "tick": float((f.get("PRICE_FILTER") or {}).get("tickSize", 0) or 0)}

    def round_price(self, sym, px, up):
        """호가 단위에 맞춤. up=True면 올림(숏 손절), False면 내림(롱 손절) — 늘 '더 바깥' 쪽으로"""
        t = (self.filters.get(sym) or {}).get("tick") or 0
        if t <= 0:
            return float(f"{px:.6g}")
        x = px / t
        q = math.ceil(x - 1e-9) if up else math.floor(x + 1e-9)
        dec = max(0, -int(math.floor(math.log10(t)))) if t < 1 else 0
        return round(q * t, dec)

    def stop_order(self, sym, close_side, trigger):
        """거래소 보호 손절 (2025-12-09부터 조건 주문은 Algo 주문 창구로만 받음). 포지션 전체를 시장가로 닫음"""
        d = self.call("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": sym, "side": close_side, "type": "STOP_MARKET",
            "triggerPrice": f"{trigger:.10f}".rstrip("0").rstrip("."), "closePosition": "true",
            "workingType": "MARK_PRICE"})
        return d.get("algoId")

    def cancel_stops(self, sym):
        """그 종목에 걸어 둔 조건 주문 모두 취소 (없으면 조용히 넘어감)"""
        try:
            self.call("DELETE", "/fapi/v1/algoOpenOrders", {"symbol": sym})
        except RuntimeError as e:
            if "-2011" not in str(e) and "-2013" not in str(e):     # 취소할 주문 없음은 정상
                log(f"[안내] {sym} 보호 손절 취소 응답: {str(e)[:120]}")

    def prepare(self, sym):
        if sym in self.prepared:
            return
        self.call("POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": 1})
        try:
            self.call("POST", "/fapi/v1/marginType", {"symbol": sym, "marginType": "ISOLATED"})
        except RuntimeError as e:
            if "-4046" not in str(e):          # 이미 격리 마진이면 -4046 (정상)
                raise
        self.prepared.add(sym)

    def qty_for(self, sym, usdt, price):
        f = self.filters.get(sym) or {}
        step = f.get("step", 0.001)
        q = math.floor(usdt / price / step) * step
        q = float(f"{q:.10f}")
        if q < f.get("minQty", 0) or q * price < f.get("minNotional", 5):
            return 0.0, f.get("minNotional", 5)
        return q, None

    def min_qty(self, sym, price):
        """최소 주문(수량·금액)을 만족하는 가장 작은 수량(수량 단위 올림). 반환: (수량, 실제 금액)"""
        f = self.filters.get(sym) or {}
        step = f.get("step", 0.001) or 0.001
        need_q = max(f.get("minQty", 0), f.get("minNotional", 5) * 1.02 / price)
        q = math.ceil(need_q / step - 1e-9) * step
        q = float(f"{q:.10f}")
        return q, q * price

    def market(self, sym, side, qty, reduce=False):
        p = {"symbol": sym, "side": side, "type": "MARKET", "quantity": f"{qty:.10f}".rstrip("0").rstrip("."),
             "newOrderRespType": "RESULT"}
        if reduce:
            p["reduceOnly"] = "true"
        d = self.call("POST", "/fapi/v1/order", p)
        avg, filled = float(d.get("avgPrice") or 0), float(d.get("executedQty") or 0)
        # 선물 시장가 주문은 응답이 '접수(NEW)·체결 0'으로 먼저 오는 경우가 많음 → 주문 조회로 실제 체결을 확인
        oid = d.get("orderId")
        for _ in range(6):
            if (filled > 0 and avg > 0) or not oid:
                break
            time.sleep(0.5)
            try:
                q = self.call("GET", "/fapi/v1/order", {"symbol": sym, "orderId": oid})
            except RuntimeError:
                continue
            avg, filled = float(q.get("avgPrice") or 0), float(q.get("executedQty") or 0)
            if q.get("status") in ("CANCELED", "EXPIRED", "REJECTED"):
                break
        if not (filled > 0 and avg > 0) and oid:
            try:                                                  # 끝내 체결이 안 보이면 남은 주문은 취소해 둠
                self.call("DELETE", "/fapi/v1/order", {"symbol": sym, "orderId": oid})
            except RuntimeError:
                pass
            if not reduce:                                        # 그래도 포지션이 생겼으면 그 값을 씀
                try:
                    pr = self.call("GET", "/fapi/v2/positionRisk", {"symbol": sym})
                    pos = [x for x in pr if x.get("symbol") == sym and float(x.get("positionAmt") or 0) != 0]
                    if pos:
                        filled = abs(float(pos[0]["positionAmt"])); avg = float(pos[0].get("entryPrice") or 0)
                except RuntimeError:
                    pass
        return avg, filled

    def close_fill(self, sym, long_, since_ms, qty):
        """거래소가 대신 닫은 포지션(보호 손절 체결·직접 정리)의 실제 체결 평균가 조회 (읽기 전용).
        진입 이후 닫는 방향 체결을 최근 것부터 qty 만큼 모아 평균. 못 찾으면 None → 예전처럼 손절가로 추정"""
        start = max(int(since_ms or 0), int(time.time() * 1000) - 6 * 86400 * 1000)   # 조회 창은 최대 7일
        rows = self.call("GET", "/fapi/v1/userTrades", {"symbol": sym, "startTime": start, "limit": 100})
        want = "SELL" if long_ else "BUY"
        got, cost = 0.0, 0.0
        for t in sorted(rows, key=lambda x: x.get("time", 0), reverse=True):
            if t.get("side") != want:
                continue
            q = float(t.get("qty") or 0)
            if q <= 0:
                continue
            take = min(q, qty - got)
            got += take
            cost += take * float(t.get("price") or 0)
            if got >= qty * 0.999:
                break
        if got < qty * 0.999 or cost <= 0:
            return None
        return cost / got

    def snapshot(self):
        """대시보드 표시용: 거래소 실제 선물 지갑·포지션 (봇 장부와 상관없이 있는 그대로)"""
        bal = {}
        try:
            for b in self.call("GET", "/fapi/v2/balance"):
                if b.get("asset") == "USDT":
                    bal = {"balance": float(b.get("balance") or 0), "available": float(b.get("availableBalance") or 0),
                           "upnl": float(b.get("crossUnPnl") or 0)}
        except RuntimeError:
            pass
        pos, upnl = [], 0.0
        for x in self.call("GET", "/fapi/v2/positionRisk"):
            amt = float(x.get("positionAmt") or 0)
            if not amt:
                continue
            u = float(x.get("unRealizedProfit") or 0)
            upnl += u
            mark = float(x.get("markPrice") or 0)
            pos.append({"symbol": x["symbol"], "side": "long" if amt > 0 else "short", "amt": abs(amt),
                        "entry": float(x.get("entryPrice") or 0), "mark": mark, "upnl": round(u, 4),
                        "notional": round(abs(amt) * mark, 2), "lev": int(float(x.get("leverage") or 1)),
                        "margin": (x.get("marginType") or "").lower()})
        bal["upnl"] = round(upnl, 4)
        return {"at": int(time.time() * 1000), **bal, "positions": pos}

    def positions(self):
        try:
            d = self.call("GET", "/fapi/v3/positionRisk")
        except RuntimeError:
            d = self.call("GET", "/fapi/v2/positionRisk")
        return {x["symbol"]: float(x["positionAmt"]) for x in d if float(x.get("positionAmt", 0)) != 0}


# ---------------- 전략 선정 ----------------
def series_of(cl):
    s = cb.Series(cl)
    s.slip = SLIP
    return s


# ---------------- 진화: 변이·교배 ----------------
def _near(choices, v, rng):
    """보기 목록에서 지금 값의 바로 옆 칸으로 (끝이면 안쪽으로)"""
    if v not in choices:
        return rng.choice(choices)
    i = choices.index(v) + rng.choice((-1, 1))
    return choices[min(len(choices) - 1, max(0, i))]


def mutate(spec, rng):
    """유전자 하나를 살짝 바꿈: 익절·손절·보유시간 한 칸, 조건 값 바꾸기, 조건 더하기·빼기 중 1~2개"""
    sp = json.loads(json.dumps(spec))
    pool = dict(cb.CONDITION_POOL)
    for _ in range(rng.choice((1, 1, 2))):
        ops = ["tp", "sl", "hold", "tweak"]
        if len(sp["conds"]) < 3:
            ops.append("add")
        if len(sp["conds"]) > 1:
            ops.append("drop")
        op = rng.choice(ops)
        if op == "tp":
            sp["tp"] = _near(cb.TP_CHOICES, sp.get("tp", 0.5), rng)
        elif op == "sl":
            sp["sl"] = _near(cb.SL_CHOICES, sp["sl"], rng)
        elif op == "hold":
            sp["hold"] = _near(cb.HOLD_CHOICES, sp["hold"], rng)
        elif op == "tweak":
            c = rng.choice(sp["conds"])
            c[1] = rng.choice(pool.get(c[0], [c[1]]))
        elif op == "add":
            have = {c[0] for c in sp["conds"]}
            name = rng.choice([n for n in pool if n not in have])
            sp["conds"].append([name, rng.choice(pool[name])])
        else:
            sp["conds"].pop(rng.randrange(len(sp["conds"])))
    return sp


def crossover(a, b, rng):
    """두 부모의 조건을 섞고 익절·손절·보유시간은 각각 한쪽에서 받음"""
    genes = {}
    for c in a["conds"] + b["conds"]:
        genes.setdefault(c[0], c[1])
    names = list(genes)
    rng.shuffle(names)
    k = min(len(names), rng.choice((1, 2, 2, 3)))
    return {"conds": [[n, json.loads(json.dumps(genes[n]))] for n in names[:k]],
            "tp": rng.choice((a, b)).get("tp", 0.5), "sl": rng.choice((a, b))["sl"], "hold": rng.choice((a, b))["hold"]}


def breed(genes, rng):
    """유전자 풀에서 부모 고르기(3개 중 성적 좋은 쪽) → 자식 spec, 세대, 부모 표시"""
    def tour():
        return max(rng.sample(genes, min(3, len(genes))), key=lambda g: g["fit"])
    p = tour()
    if len(genes) >= 2 and rng.random() < 0.35:
        q = tour()
        child = crossover(p["spec"], q["spec"], rng)
        if rng.random() < 0.5:
            child = mutate(child, rng)
        return child, max(p.get("gen", 0), q.get("gen", 0)) + 1, f"{p.get('symbol', '')}×{q.get('symbol', '')}"
    return mutate(p["spec"], rng), p.get("gen", 0) + 1, p.get("symbol", "")


def pick_for(symbol, rng, pool=None, share=0.0):
    cl = klines(symbol, TRAIN_BARS)
    if len(cl) < TRAIN_BARS * 0.8:
        return None
    cands = []
    for side, ser in (("long", series_of(cl)), ("short", series_of(inverted(cl)))):
        split = int(ser.n * (1 - cb.BT_HOLDOUT))
        genes = [g for g in (pool or []) if g.get("side") == side]
        for _ in range(cb.BT_TRIALS):
            if genes and rng.random() < share:
                sp, gen, parent = breed(genes, rng)
                origin = {"origin": "evo", "gen": gen, "parent": parent}
            else:
                sp, origin = cb.random_spec(rng), {"origin": "rand", "gen": 0, "parent": ""}
            tr = cb.stats(cb.backtest(ser, sp, end=split))
            if tr["n"] < cb.EXPLORE_MIN_TRADES or tr["edge"] < cb.EXPLORE_MIN_EDGE:
                continue
            ho = cb.stats(cb.backtest(ser, sp, start=split))
            if ho["n"] and ho["edge"] < cb.EXPLORE_HOLDOUT_FLOOR:
                continue
            score = tr["edge"] if not ho["n"] else (tr["edge"] * tr["n"] + ho["edge"] * ho["n"]) / (tr["n"] + ho["n"])
            cands.append((score, side, sp, tr, ho, origin))
    if not cands:
        return None
    score, side, sp, tr, ho, origin = max(cands, key=lambda x: x[0])
    rid = f"{symbol}-{side}-" + cb.rule_id("USDT-" + symbol, sp).split("-")[-1]
    desc = cb.describe(sp).replace(f"최대{sp['hold']}분", f"최대{sp['hold'] * TF / 60:g}시간")   # 보유시간은 봉 개수 × 15분
    return {"side": side, "spec": sp, "rid": rid, "desc": ("롱 " if side == "long" else "숏 ") + desc,
            "btEdge": round(score, 3), "btTrades": tr["n"], "btWinrate": round(tr["winrate"], 3), **origin}


class Engine:
    def __init__(self):
        self.cfg = cb.load_config()
        self.cloud = cb.Cloud(self.cfg["FIREBASE_LINK_CODE"])
        self.state = load_state()
        self.slipsym_seed()                                                        # 관찰 전용: 미끄러운 종목 기록 준비
        self.rng = random.Random()
        self.last_status = 0
        c = self.cfg
        num = lambda k, d: float(str(c.get(k, d)).replace(",", "") or d)
        self.order_usdt = num("BINANCE_ORDER_USDT", 20)
        self.daily_loss = num("BINANCE_DAILY_LOSS_USDT", 10)
        self.max_live = int(num("BINANCE_MAX_LIVE", 3))
        global STYLE
        STYLE = "wide" if str(c.get("BINANCE_STYLE", "swing")).strip().lower() == "wide" else "swing"
        self.max_open = WIDE_MAX_OPEN if STYLE == "wide" else MAX_OPEN
        global SIDE_CAP_LIVE
        c.setdefault("BINANCE_SIDE_CAP", "0")                                   # 대시보드에 '0 = 제한 없음(기존) · 기본값'으로 보이게
        try:
            SIDE_CAP_LIVE = max(0, min(10, int(float(str(c.get("BINANCE_SIDE_CAP", "0")).replace(",", "").strip() or 0))))
        except ValueError:
            SIDE_CAP_LIVE = 0
        global TREND_PAPER
        c.setdefault("BINANCE_TREND_PAPER", "off")                              # 대시보드에 '꺼짐(기존) · 기본값'으로 보이게
        TREND_PAPER = str(c.get("BINANCE_TREND_PAPER", "off")).strip().lower() == "on"   # 기본 꺼짐 = 기존 동작(관찰도 안 함)
        global DEEP_CUT_LIVE
        c.setdefault("BINANCE_DEEP_CUT", "off")                                  # 대시보드에 '꺼짐(기존) · 기본값'으로 보이게
        DEEP_CUT_LIVE = str(c.get("BINANCE_DEEP_CUT", "off")).strip().lower() == "on"   # 기본 꺼짐 = 기존 동작
        global WEAK_HOUR_LIVE
        c.setdefault("BINANCE_WEAK_HOUR", "off")                                 # 대시보드에 '꺼짐(기존) · 기본값'으로 보이게
        WEAK_HOUR_LIVE = str(c.get("BINANCE_WEAK_HOUR", "off")).strip().lower() == "on"  # 기본 꺼짐 = 기존 동작
        global REGIME_FOCUS_LIVE
        c.setdefault("BINANCE_REGIME_FOCUS", "off")                              # 대시보드에 '꺼짐(기존) · 기본값'으로 보이게
        REGIME_FOCUS_LIVE = str(c.get("BINANCE_REGIME_FOCUS", "off")).strip().lower() == "on"  # 기본 꺼짐 = 기존 동작
        global REENTRY_SKIP_LIVE
        c.setdefault("BINANCE_REENTRY_SKIP", "off")                              # 대시보드에 '꺼짐(기존) · 기본값'으로 보이게
        global REENTRY_SKIP_SIDES
        _rs = str(c.get("BINANCE_REENTRY_SKIP", "off")).strip().lower()
        REENTRY_SKIP_LIVE = _rs in ("on", "long")                                # 기본 꺼짐 = 기존 동작
        REENTRY_SKIP_SIDES = ("long",) if _rs == "long" else ("long", "short")   # long = 롱 재진입만 쉬기
        global EXCHANGE_STOP_BUFFER
        c.setdefault("BINANCE_STOP_BUFFER", "0.5")                               # 대시보드에 '0.5%p(기존) · 기본값'으로 보이게
        try:                                                                     # 거래소 보호 손절 여유폭: 0.2~0.5%p 만 허용, 그 밖·잘못된 값은 기존 0.5
            _sb = float(str(c.get("BINANCE_STOP_BUFFER", "0.5")).replace(",", "").strip() or 0.5)
        except ValueError:
            _sb = 0.5
        EXCHANGE_STOP_BUFFER = _sb if 0.2 <= _sb <= 0.5 else 0.5
        global AI_MODE, AI_MODEL, AI_EVERY_MIN, AI_GUARD_PCT, AI_STOP_PCT, AI_STYLE
        for _k, _d in (("BINANCE_AI_MODE", "off"), ("BINANCE_AI_MODEL", "claude-sonnet-5-5"), ("BINANCE_AI_EVERY_MIN", "60"),
                       ("BINANCE_AI_GUARD_PCT", "5"), ("BINANCE_AI_STOP_PCT", "10"), ("BINANCE_AI_STYLE", "active")):
            c.setdefault(_k, _d)                                                 # 대시보드에 기본값으로 보이게
        AI_MODE = str(c.get("BINANCE_AI_MODE", "off")).strip().lower() == "on"   # 기본 꺼짐 = 기존 동작
        _m = str(c.get("BINANCE_AI_MODEL", "")).strip()
        AI_MODEL = _m if _m in cb.APP_SETTINGS["BINANCE_AI_MODEL"][1] else "claude-sonnet-5-5"
        AI_STYLE = "careful" if str(c.get("BINANCE_AI_STYLE", "")).strip().lower() == "careful" else "active"
        global SLOW_MODE
        c.setdefault("BINANCE_SLOW_MODE", "off")                                 # 대시보드에 '꺼짐 · 기본값'으로 보이게
        SLOW_MODE = str(c.get("BINANCE_SLOW_MODE", "off")).strip().lower() == "on"   # 기본 꺼짐 = 기존 동작

        def _rng(k, d, lo, hi):                                                  # 범위 밖·잘못된 값은 기본값
            try:
                v = float(str(c.get(k, d)).replace(",", "").strip() or d)
            except ValueError:
                return d
            return v if lo <= v <= hi else d
        AI_EVERY_MIN = _rng("BINANCE_AI_EVERY_MIN", 60.0, 15, 240)
        AI_GUARD_PCT = _rng("BINANCE_AI_GUARD_PCT", 5.0, 1, 30)
        AI_STOP_PCT = _rng("BINANCE_AI_STOP_PCT", 10.0, 3, 50)
        c.setdefault("BINANCE_MONTH_LOSS_USDT", f"{MONTH_LOSS_DEFAULT:g}")      # 대시보드에 '기본값 40'으로 보이게
        self.month_loss = num("BINANCE_MONTH_LOSS_USDT", MONTH_LOSS_DEFAULT)
        self._last_exchange_check = 0
        self.live_basis = str(c.get("BINANCE_LIVE_BASIS", "rule")).strip().lower()   # rule(기본) | side | all
        key, sec = c.get("BINANCE_API_KEY", ""), c.get("BINANCE_SECRET_KEY", "")
        self.live = None
        has_key = key and sec and not key.startswith("여기에") and not sec.startswith("여기에")
        self.live_new = bool(has_key and c.get("BINANCE_TRADE_MODE", "paper").lower() == "live")   # 새 실주문 허용 여부
        holding = any(p.get("live") for p in self.state.get("positions", {}).values())
        if has_key and (self.live_new or holding):
            # 모의로 바꿔도 이미 들고 있는 실보유는 계좌 연결을 유지해 평소대로 익절·손절·보유시간 정리 (새 실주문만 멈춤)
            self.live = Live(key, sec)
        self.state.setdefault("liveLedger", {"trades": 0, "wins": 0, "pnlUsdt": 0.0, "day": "", "dayPnl": 0.0, "dayTrades": 0})
        self.curve_backfill()

    # --- 전략 ---
    def reselect(self):
        old = self.state.get("strategies") or {}
        for cur in old.values():                                  # 예전 규칙에도 유전자(spec)를 붙여 둠 → 진화 재료
            rb = self.state["ruleBook"].get(cur.get("rid"))
            if rb is not None and "spec" not in rb and cur.get("spec"):
                rb["spec"] = cur["spec"]
                rb.setdefault("origin", cur.get("origin", "rand"))
        self.refresh_pool()
        evo = self.state["evo"]
        log(f"종목·전략 선정 시작 (15분봉, {'확장형 · ' if STYLE == 'wide' else ''}상위 {WIDE_TOP_N if STYLE == 'wide' else TOP_N}종목, 롱·숏 각 {cb.BT_TRIALS}개 조합 · "
            f"진화 비율 {evo['share'] * 100:.0f}% · 유전자 풀 {len(self.state['genePool'])}개)")
        syms = top_symbols(WIDE_TOP_N if STYLE == "wide" else TOP_N)
        if self.state.get("style", "swing") != STYLE:                # 방식이 바뀌면 전략을 새로 고름(보유 포지션은 그대로 관리)
            log(f"[설정] 매매 방식 {self.state.get('style', 'swing')} → {STYLE}: 전략을 새로 고름")
            self.state["strategies"] = {}
            self.state["style"] = STYLE
            old = {}
        chosen, kept = {}, 0
        now = int(time.time())
        # 1) 검증이 진행 중인 규칙은 그대로 둠 — 4시간마다 새 규칙으로 바꾸면 어떤 규칙도 5회를 못 채움
        for sym, cur in old.items():
            if sym.replace("1000", "").replace("USDT", "") in cb.PROTECTED_COINS or sym in EXCLUDE:
                continue
            rb = self.state["ruleBook"].get(cur.get("rid")) or {}
            if rb.get("status") not in ("testing", "proven"):
                continue
            since = cur.get("since") or self.state.get("lastSelect") or now
            if rb.get("n", 0) == 0 and now - since > STICKY_IDLE_HOURS * 3600:
                continue                                        # 하루 넘게 신호가 없던 규칙은 교체
            cur.setdefault("since", since)
            chosen[sym] = cur
            kept += 1
            log(f"  유지 {sym}: {cur['desc']} · 모의 {rb.get('n', 0)}회 진행 중")
        for i, sym in enumerate(syms, 1):
            if sym in chosen:
                continue
            self.push_phase(f"전략 선정 {i}/{len(syms)} ({sym})")
            try:
                st = pick_for(sym, self.rng, self.state["genePool"], evo["share"])
            except Exception as e:
                log(f"[경고] {sym} 선정 실패: {e}")
                continue
            self.trial_note("picks")                              # 기록 전용: 시험한 규칙 수 장부
            self.trial_note("btTrials", 2 * cb.BT_TRIALS)
            if st:
                rb = self.state["ruleBook"].get(st["rid"])
                if rb and rb.get("status") == "retired":
                    continue
                st["since"] = now
                chosen[sym] = st
                if st["rid"] not in self.state["ruleBook"]:
                    self.trial_note("adopted")
                    self.trial_note("adoptedEvo" if st.get("origin") == "evo" else "adoptedRand")
                self.state["ruleBook"].setdefault(st["rid"], {"id": st["rid"], "symbol": sym, "side": st["side"],
                                                              "desc": st["desc"], "btEdge": st["btEdge"], "n": 0, "wins": 0,
                                                              "sumPct": 0.0, "sumSq": 0.0, "status": "testing",
                                                              "spec": st["spec"], "origin": st.get("origin", "rand"),
                                                              "gen": st.get("gen", 0), "parent": st.get("parent", "")})
                if st.get("origin") == "evo":
                    evo["born"] += 1
                    evo["maxGen"] = max(evo["maxGen"], st.get("gen", 0))
                tag = f" · 🧬진화 {st['gen']}세대(부모 {st['parent']})" if st.get("origin") == "evo" else ""
                log(f"  채택 {sym}: {st['desc']} · 백테스트 거래당 {st['btEdge']:+.2f}% ({st['btTrades']}회){tag}")
        self.prune_rules(chosen)
        self.state["strategies"] = chosen
        for sym in list(self.state["positions"]):              # 보호 코인으로 바뀐 종목의 모의 보유는 정리
            if sym.replace("1000", "").replace("USDT", "") in cb.PROTECTED_COINS and not self.state["positions"][sym].get("live"):
                self.close_paper(sym, prices([sym]).get(sym, self.state["positions"][sym]["entry"]), "보호 코인 제외")
        self.state["lastSelect"] = int(time.time())
        self.trial_note("reselects")
        save_state(self.state)
        log(f"전략 선정 완료: {len(chosen)}종목 (검증 중 유지 {kept})")
        self.push_phase("")

    def prune_rules(self, chosen):
        """한 번도 거래 안 한 채 버려진 규칙은 장부에서 지움 (장부가 수백 개로 불어나는 것 방지)"""
        live_rids = {v["rid"] for v in chosen.values()} | {p.get("rid") for p in self.state["positions"].values()}
        book = self.state["ruleBook"]
        for rid in [k for k, r in book.items() if r.get("n", 0) == 0 and r.get("status") == "testing" and k not in live_rids]:
            del book[rid]

    # --- 진화·확률 ---
    @staticmethod
    def rule_post(rb):
        """규칙의 '거래당 진짜 실력' 추정: (평균, 흩어짐, 이익일 확률). 거래가 적으면 0 쪽으로 당겨 봄"""
        n, s = rb.get("n", 0), rb.get("sumPct", 0.0)
        mean = s / (n + PRIOR_N)
        if n >= 3 and rb.get("sumSq") is not None and rb.get("sqN", 0) >= 3:
            m = n and s / n
            var = max(0.25, rb["sumSq"] / rb["sqN"] - m * m)
            sd = math.sqrt((var * n + PRIOR_SD ** 2 * PRIOR_N) / (n + PRIOR_N))
        else:
            sd = PRIOR_SD
        se = sd / math.sqrt(n + PRIOR_N)
        p = 0.5 * (1 + math.erf(mean / se / math.sqrt(2)))
        return mean, sd, p

    def refresh_pool(self):
        """유전자 풀 다시 짜기: 거래 3회 이상·추정 실력 플러스인 규칙의 조건 조합 (퇴출 규칙 제외), 실력 순 상위 40개"""
        genes = []
        for rb in self.state["ruleBook"].values():
            if not rb.get("spec") or rb.get("status") == "retired" or rb.get("n", 0) < GENE_MIN_N:
                continue
            mean, _, p = self.rule_post(rb)
            if mean <= 0:
                continue
            genes.append({"side": rb["side"], "spec": rb["spec"], "fit": round(mean, 4), "p": round(p, 3), "n": rb["n"],
                          "rid": rb["id"], "gen": rb.get("gen", 0), "symbol": rb.get("symbol", "").replace("USDT", "")})
        genes.sort(key=lambda g: -g["fit"])
        self.state["genePool"] = genes[:GENE_POOL_MAX]

    def evo_record(self, rb, pct):
        """진화 출신과 무작위 출신의 실제 성적을 따로 쌓고, 진화가 이기면 비율을 늘리고 지면 줄임"""
        evo = self.state["evo"]
        k = "evo" if rb.get("origin") == "evo" else "rand"
        evo[k]["n"] += 1
        evo[k]["sumPct"] = round(evo[k]["sumPct"] + pct, 4)
        e, r = evo["evo"], evo["rand"]
        if e["n"] >= EVO_JUDGE_N and r["n"] >= EVO_JUDGE_N:
            diff = e["sumPct"] / e["n"] - r["sumPct"] / r["n"]
            old = evo["share"]
            evo["share"] = round(min(EVO_SHARE_MAX, max(EVO_SHARE_MIN, old + max(-0.02, min(0.02, diff * 0.05)))), 3)
            if abs(evo["share"] - old) >= 0.01 and (e["n"] + r["n"]) % 10 == 0:
                log(f"[진화] 진화 출신 거래당 {e['sumPct'] / e['n']:+.2f}% vs 무작위 {r['sumPct'] / r['n']:+.2f}% "
                    f"→ 진화 비율 {old * 100:.0f}% → {evo['share'] * 100:.0f}%")

    def size_for(self, rb):
        """실주문 금액(USDT): 기본 × 확률 배수(0.5~2) × 판 크기(누적 실주문 이익 따라 0.5~2). 확률 40% 미만이면 0(모의로)"""
        _, _, p = self.rule_post(rb)
        if p < SIZE_SKIP_P:
            return 0.0, p
        conf = min(1.0, max(0.0, (p - 0.5) / 0.4))
        x = SIZE_MIN_X + (SIZE_MAX_X - SIZE_MIN_X) * conf if p >= 0.5 else SIZE_MIN_X
        bank = min(2.0, max(0.5, 1 + self.state["liveLedger"]["pnlUsdt"] / (self.order_usdt * BANK_X)))
        return round(min(self.order_usdt * x * bank, self.order_usdt * SIZE_MAX_X), 2), p   # 1회 최대 기본의 2배

    def side_ok(self, side, rb):
        """선택 설정 BINANCE_LIVE_BASIS=side: 그 방향(롱/숏) 모의 전체 성적이 충분하면 검증 중 규칙도 실주문"""
        if self.live_basis not in ("side", "all") or rb.get("status") == "retired":
            return False
        if rb.get("n", 0) and rb["sumPct"] / rb["n"] < 0:
            return False
        if self.live_basis == "all":                   # 롱·숏 모두: 퇴출·마이너스 규칙만 빼고 실주문
            return True
        s = self.state["ledger"].get(side) or {}
        return s.get("n", 0) >= SIDE_GATE_MIN_N and s["sumPct"] / s["n"] >= SIDE_GATE_MIN_AVG

    def skip_why(self, rb):
        """실주문 대신 모의로 간 이유를 실제 걸린 조건대로 나눠 적음(표시용, 판단은 side_ok 그대로)"""
        if self.live_basis in ("side", "all"):
            if rb.get("status") == "retired":
                return "퇴출 규칙"
            if rb.get("n", 0) and rb["sumPct"] / rb["n"] < 0:
                return "모의 평균 마이너스 규칙"
            if self.live_basis == "side":
                return "방향별 모의 성적 기준 미달"
        return "통과 전 규칙(모의 검증 중)"

    # --- 모의 진입·청산 ---
    def regime(self):
        """관찰 전용 시장 국면: BTC 최근 24시간 변화 → 상승/하락/횡보. 봉마다 한 번만 계산, 실패하면 None (매매에는 영향 없음)"""
        bar = int(time.time() // (TF * 60))
        if getattr(self, "_regime_bar", None) == bar:
            return self._regime
        self._regime_bar, self._regime, self._regime_chg = bar, None, None
        self._btc2h = None
        try:
            cl = klines("BTCUSDT", REGIME_BARS + 1)
            if len(cl) > BF_BARS:                        # 관찰 전용: BTC 최근 2시간 변화 (매매에는 안 씀)
                self._btc2h = round((cl[-1]["trade_price"] / cl[-1 - BF_BARS]["trade_price"] - 1) * 100, 2)
            if len(cl) > REGIME_BARS:
                chg = (cl[-1]["trade_price"] / cl[-1 - REGIME_BARS]["trade_price"] - 1) * 100
                self._regime_chg = round(chg, 2)
                self._regime = "상승" if chg >= REGIME_UP else ("하락" if chg <= REGIME_DOWN else "횡보")
        except Exception as e:
            log(f"[안내] 시장 국면(BTC 24시간) 확인 실패 (매매는 그대로): {str(e)[:100]}")
        return self._regime

    def regime_weak(self, side):
        """지금 국면에서 이 방향의 실주문 성적이 약한지(RF_MIN_N회 이상 + 평균 마이너스). 국면 모르면 False(기존 동작).
        설정 BINANCE_REGIME_FOCUS=on 일 때만 live_ok 에서 쓰고, 꺼져 있으면 대시보드 표시만 함"""
        try:
            reg = self.regime()
            if not reg:
                return False
            d = (self.state.get("regimeStats") or {}).get(f"live|{reg}|{side}")
            return bool(d and d["n"] >= RF_MIN_N and d["sumPct"] / d["n"] < 0)
        except Exception:
            return False

    def regime_record(self, kind, p, pct):
        """청산 1건을 국면×방향 표에 더함 (진입 때 국면을 모르는 포지션은 건너뜀)"""
        reg = p.get("regime")
        if not reg:
            return
        k = f"{kind}|{reg}|{p['side']}"
        d = self.state.setdefault("regimeStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0})
        d["n"] += 1
        d["wins"] += 1 if pct > 0 else 0
        d["sumPct"] = round(d["sumPct"] + pct, 4)
        try:                                             # 관찰 전용: 보유 중 국면이 바뀌었는지(진입 국면 ≠ 청산 때 국면) — 매매에는 안 씀
            now = getattr(self, "_regime", None)         # 이미 계산된 값만 씀(추가 시세 요청 없음)
            if now:
                fk = f"{kind}|{'same' if now == reg else 'flip'}|{p['side']}"
                f = self.state.setdefault("regimeFlipStats", {}).setdefault(fk, {"n": 0, "wins": 0, "sumPct": 0.0})
                f["n"] += 1
                f["wins"] += 1 if pct > 0 else 0
                f["sumPct"] = round(f["sumPct"] + pct, 4)
        except Exception:
            pass

    def side_weak(self, side):
        """관찰 전용: 같은 방향의 최근 모의 청산 SW_LOOK회 평균. SW_MIN회 미만이면 None.
        진입·청산·손익·규칙 판정·실주문 판단에는 전혀 쓰지 않음"""
        try:
            xs = [t["pct"] for t in self.state.get("tradeLog") or []
                  if not t.get("live") and t.get("side") == side and t.get("pct") is not None][-SW_LOOK:]
            if len(xs) < SW_MIN:
                return None
            return round(sum(xs) / len(xs), 3)
        except Exception:
            return None

    def side_weak_mark(self, sym, avg):
        try:
            p = self.state["positions"].get(sym)
            if p is None or avg is None or "sideAvg" in p:
                return
            p["sideAvg"] = avg
            p["sideWeak"] = avg < 0
            if p["sideWeak"]:
                log(f"[방향 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} 진입 · "
                    f"같은 방향 최근 모의 평균 {avg:+.2f}% → '약한 방향' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 방향 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def side_weak_record(self, kind, p, pct):
        """관찰 전용: 약한 방향 표시 거래 vs 보통 거래의 결과를 따로 누적"""
        try:
            if "sideWeak" not in p:
                return
            k = f"{kind}|{'weak' if p['sideWeak'] else 'ok'}|{p['side']}"
            d = self.state.setdefault("sideWeakStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
        except Exception as e:
            log(f"[안내] 방향 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def p_calib_record(self, p, pct, usdt):
        """관찰 전용: 실주문 진입 때 '이익 확률(p)' 구간별 실제 결과와, 확률로 키운 금액이 고정 금액보다 나았는지 누적.
        p 가 실제 결과를 잘 맞히는지(확률이 높을수록 성적이 좋은지) 보는 용도. 금액·주문·판정에는 전혀 안 씀"""
        try:
            pv = p.get("p")
            if pv is None:
                return
            b = "lo" if pv < 0.6 else ("mid" if pv < 0.8 else "hi")
            d = self.state.setdefault("pCalib", {}).setdefault(b, {"n": 0, "wins": 0, "sumPct": 0.0, "sumUsdt": 0.0,
                                                                   "sumFlat": 0.0, "sumSize": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["sumUsdt"] = round(d["sumUsdt"] + usdt, 4)
            d["sumFlat"] = round(d["sumFlat"] + self.order_usdt * pct / 100, 4)   # 같은 거래를 기본 금액 고정으로 했다면
            d["sumSize"] = round(d["sumSize"] + float(p.get("usdt") or 0), 2)
        except Exception as e:
            log(f"[안내] 확률 구간 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def stop_gap_record(self, sym, p, pct, reason):
        """관찰 전용: 실주문이 손절로 끝났을 때 '규칙 손절가대로 나갔다면' 대비 얼마나 더 잃었는지(손절 넘침) 누적.
        누가 닫았는지(봇 손절 / 거래소 보호 손절)로 나눔. 급하게 튄 가격을 봇이 못 따라간 비용을 보는 용도. 매매엔 전혀 안 씀"""
        try:
            rs = str(reason or "")
            if "손절" not in rs or "실패" in rs:
                return
            who = "exchange" if "거래소" in rs else "bot"
            sl_pct = abs(p["sl"] / p["entry"] - 1) * 100
            expect = -sl_pct - 2 * FEE * 100          # 규칙 손절가에 딱 나갔을 때의 결과(수수료 포함)
            over = pct - expect                        # 마이너스일수록 손절가보다 더 밀려 나감
            d = self.state.setdefault("stopGap", {}).setdefault(who, {"n": 0, "sumOver": 0.0, "worst": 0.0, "sumUsdt": 0.0})
            d["n"] += 1
            d["sumOver"] = round(d["sumOver"] + over, 4)
            d["worst"] = round(min(d["worst"], over), 3)
            d["sumUsdt"] = round(d["sumUsdt"] + float(p.get("usdt") or 0) * over / 100, 4)   # 넘친 만큼의 USDT
            if who == "exchange":                      # 종목별 '거래소 보호 손절 최악 넘침' 기억 (미끄러운 종목 관찰용)
                ss = self.state.setdefault("slipSym", {})
                ss[sym] = round(min(float(ss.get(sym, 0.0)), over), 3)
            rec = self.state.setdefault("stopGapRecent", [])
            rec.append({"t": datetime.now(KST).strftime("%m-%d %H:%M"), "symbol": sym, "side": p["side"],
                        "who": who, "sl": round(-sl_pct, 2), "pct": round(pct, 3), "over": round(over, 3)})
            del rec[:-10]
        except Exception as e:
            log(f"[안내] 손절 넘침 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def stop_gap_view(self):
        st = self.state.get("stopGap") or {}
        rows = [{"who": k, "n": v["n"], "avgOver": round(v["sumOver"] / v["n"], 3), "worst": v["worst"],
                 "usdt": round(v["sumUsdt"], 2)} for k, v in ((k, st.get(k)) for k in ("bot", "exchange")) if v and v.get("n")]
        return {"rows": rows, "buffer": EXCHANGE_STOP_BUFFER, "recent": (self.state.get("stopGapRecent") or [])[-5:]}

    # --- 미끄러운 종목 관찰: 예전에 거래소 보호 손절이 규칙보다 크게 넘쳐 나간 종목 (진입·청산·금액·실주문 판단에는 전혀 안 씀) ---
    SLIPSYM_HI = 1.0                                     # 그 종목 거래소 보호 손절 넘침 최악이 이만큼(%p) 이상이면 '미끄러운 종목'

    def slipsym_seed(self):
        """처음 한 번: 이 기능 전에 쌓인 최근 손절 넘침 기록(stopGapRecent)에서 종목별 최악 넘침을 채움"""
        try:
            if "slipSym" in self.state:
                return
            ss = self.state.setdefault("slipSym", {})
            for r in self.state.get("stopGapRecent") or []:
                if r.get("who") == "exchange" and r.get("symbol"):
                    ss[r["symbol"]] = round(min(float(ss.get(r["symbol"], 0.0)), float(r.get("over") or 0)), 3)
        except Exception as e:
            log(f"[안내] 미끄러운 종목 기록 준비 실패(매매엔 영향 없음): {str(e)[:120]}")

    def slipsym_mark(self, sym):
        try:
            p = self.state["positions"].get(sym)
            if p is None or "slipSym" in p:
                return
            w = float((self.state.get("slipSym") or {}).get(sym, 0.0))
            p["slipSym"] = round(w, 3)
            if -w >= self.SLIPSYM_HI:
                log(f"[미끄러짐 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} 진입 · "
                    f"이 종목은 예전에 거래소 보호 손절이 규칙보다 {abs(w)}%p 더 밀려 나간 적 있음 → '미끄러운 종목' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 미끄러운 종목 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def slipsym_record(self, kind, p, pct):
        try:
            if "slipSym" not in p:                        # 이 기능 전에 연 포지션은 건너뜀
                return
            k = f"{kind}|{'slip' if -float(p['slipSym']) >= self.SLIPSYM_HI else 'normal'}|{p['side']}"
            d = self.state.setdefault("slipSymStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["worst"] = round(min(d["worst"], pct), 3)
        except Exception as e:
            log(f"[안내] 미끄러운 종목 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def slipsym_view(self):
        try:
            rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None, "worst": v.get("worst")}
                    for k, v in sorted((self.state.get("slipSymStats") or {}).items())]
            ss = self.state.get("slipSym") or {}
            syms = sorted([(s, w) for s, w in ss.items() if -float(w) >= self.SLIPSYM_HI], key=lambda x: x[1])[:6]
            op = sum(1 for q in self.state["positions"].values() if "slipSym" in q and -float(q["slipSym"]) >= self.SLIPSYM_HI)
            return {"hi": self.SLIPSYM_HI, "rows": rows, "open": op,
                    "symbols": [{"symbol": s, "worst": w} for s, w in syms]}
        except Exception:
            return None

    def payoff_view(self):
        """관찰 전용: 최근 청산(tradeLog 최대 100건)의 손익비와 손익분기 승률. 읽기만 함 — 매매·판정·주문에는 전혀 안 씀"""
        try:
            rows = []
            log_all = self.state.get("tradeLog") or []
            # 넘겨받은 포지션(봇이 직접 연 게 아닌 것)은 진입가 기준이 달라 %가 크게 튈 수 있어 손익비 집계에서 뺌
            inh = lambda t: str(t.get("desc") or "").startswith("넘겨받은")
            excluded = sum(1 for t in log_all if t.get("pct") is not None and inh(t))
            for kind in ("live", "paper"):
                for side in ("all", "long", "short"):
                    xs = [t for t in log_all if t.get("pct") is not None and not inh(t)
                          and bool(t.get("live")) == (kind == "live") and (side == "all" or t.get("side") == side)]
                    if not xs:
                        continue
                    w = [t["pct"] for t in xs if t["pct"] > 0]
                    l = [-t["pct"] for t in xs if t["pct"] <= 0]
                    aw = sum(w) / len(w) if w else 0.0
                    al = sum(l) / len(l) if l else 0.0
                    row = {"kind": kind, "side": side, "n": len(xs), "wins": len(w),
                           "avgWin": round(aw, 3), "avgLoss": round(al, 3),
                           "ratio": round(aw / al, 2) if al > 0 else None,
                           "beWin": round(al / (aw + al), 3) if (aw + al) > 0 else None,
                           "winRate": round(len(w) / len(xs), 3),
                           "worst": round(min(t["pct"] for t in xs), 2)}
                    # 실주문은 진입 금액이 확률·판 크기로 달라지므로 실제 USDT 기준 손익비도 함께 (읽기 전용)
                    us = [float(t["usdt"]) for t in xs if t.get("usdt") is not None]
                    if kind == "live" and us:
                        wu = [u for u in us if u > 0]
                        lu = [-u for u in us if u <= 0]
                        awu = sum(wu) / len(wu) if wu else 0.0
                        alu = sum(lu) / len(lu) if lu else 0.0
                        row.update({"avgWinU": round(awu, 3), "avgLossU": round(alu, 3),
                                    "ratioU": round(awu / alu, 2) if alu > 0 else None,
                                    "beWinU": round(alu / (awu + alu), 3) if (awu + alu) > 0 else None,
                                    "sumU": round(sum(us), 2)})
                    rows.append(row)
            return {"rows": rows, "look": 100, "excluded": excluded}
        except Exception:
            return {"rows": [], "look": 100, "excluded": 0}

    def hour_view(self):
        """관찰 전용: 최근 청산(tradeLog 최대 100건)을 한국시간 4시간 구간별로 나눠 성적을 봄. 읽기만 함 — 매매·판정·주문에는 전혀 안 씀"""
        try:
            buckets = {}
            for t in self.state.get("tradeLog") or []:
                pct = t.get("pct")
                ts = str(t.get("t") or "")
                if pct is None or len(ts) < 8 or str(t.get("desc") or "").startswith("넘겨받은"):
                    continue
                try:
                    h = int(ts[6:8])
                except ValueError:
                    continue
                k = ("live" if t.get("live") else "paper", (h // 4) * 4)
                d = buckets.setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "sumU": 0.0})
                d["n"] += 1
                d["wins"] += 1 if pct > 0 else 0
                d["sumPct"] += float(pct)
                d["sumU"] += float(t.get("usdt") or 0)
            rows = [{"kind": k[0], "h": k[1], "n": v["n"], "wins": v["wins"], "avgPct": round(v["sumPct"] / v["n"], 3),
                     "usdt": round(v["sumU"], 2)} for k, v in sorted(buckets.items())]
            now = datetime.now(KST).hour // 4 * 4
            return {"rows": rows, "look": 100, "now": now, "weakNow": self.weak_hour_now(rows, now),
                    "minN": WH_MIN_N, "liveOn": WEAK_HOUR_LIVE}
        except Exception:
            return {"rows": [], "look": 100, "now": None}

    def symbol_view(self):
        """관찰 전용: 최근 청산(tradeLog 최대 100건)의 실주문을 종목·방향별로 묶어 성적과 쏠림(한 종목 비중)을 봄.
        읽기만 함 — 매매·판정·주문에는 전혀 안 씀"""
        try:
            g = {}
            total = 0
            for t in self.state.get("tradeLog") or []:
                pct = t.get("pct")
                if pct is None or not t.get("live") or str(t.get("desc") or "").startswith("넘겨받은"):
                    continue
                total += 1
                k = (str(t.get("symbol") or ""), str(t.get("side") or ""))
                d = g.setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "sumU": 0.0, "worst": 0.0})
                d["n"] += 1
                d["wins"] += 1 if pct > 0 else 0
                d["sumPct"] += float(pct)
                d["sumU"] += float(t.get("usdt") or 0)
                d["worst"] = min(d["worst"], float(pct))
            rows = [{"symbol": k[0], "side": k[1], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3), "usdt": round(v["sumU"], 2), "worst": round(v["worst"], 2)}
                    for k, v in g.items()]
            rows.sort(key=lambda r: r["usdt"])
            top = max(rows, key=lambda r: r["n"]) if rows else None
            return {"look": 100, "total": total, "symbols": len(rows),
                    "worst": rows[:3], "best": rows[::-1][:3] if len(rows) > 3 else [],
                    "top": top, "topShare": round(top["n"] / total, 3) if top and total else None}
        except Exception:
            return {"look": 100, "total": 0, "symbols": 0, "worst": [], "best": [], "top": None, "topShare": None}

    def weak_hour_now(self, rows=None, now=None):
        """지금 한국시간 4시간 구간이 '약한 시간대'인지: 최근 청산 100건 중 그 구간 실주문 WH_MIN_N회 이상·평균 마이너스·USDT 합계 마이너스.
        계산 실패하면 False(기존 동작). 설정 BINANCE_WEAK_HOUR=on 일 때만 live_ok 에서 쓰고, 꺼져 있으면 대시보드 표시만 함"""
        try:
            if rows is None:
                rows = self.hour_view().get("rows") or []
            if now is None:
                now = datetime.now(KST).hour // 4 * 4
            for r in rows:
                if r.get("kind") == "live" and r.get("h") == now:
                    return bool(r["n"] >= WH_MIN_N and r["avgPct"] < 0 and r["usdt"] < 0)
            return False
        except Exception:
            return False

    def p_calib_view(self):
        st = self.state.get("pCalib") or {}
        rows = [{"band": k, "n": v["n"], "wins": v["wins"], "avgPct": round(v["sumPct"] / v["n"], 3),
                 "usdt": round(v["sumUsdt"], 2), "flat": round(v["sumFlat"], 2), "avgSize": round(v["sumSize"] / v["n"], 1)}
                for k, v in ((k, st.get(k)) for k in ("lo", "mid", "hi")) if v and v.get("n")]
        return {"rows": rows, "base": self.order_usdt,
                "open": sum(1 for q in self.state["positions"].values() if q.get("live") and q.get("p") is not None)}

    def side_weak_view(self):
        rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                 "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None}
                for k, v in sorted((self.state.get("sideWeakStats") or {}).items())]
        return {"look": SW_LOOK, "now": {"long": self.side_weak("long"), "short": self.side_weak("short")},
                "rows": rows, "open": sum(1 for q in self.state["positions"].values() if q.get("sideWeak"))}

    def funding_track(self):
        """관찰 전용 펀딩비: 보유 포지션마다 정산 시각(nextFundingTime)이 지나면 직전에 읽은 예상 펀딩비를 누적.
        롱은 비율만큼 내고(-), 숏은 받음(+). 진입가 기준 금액에 대한 % — 손익·규칙 판정·실주문 판단에는 전혀 안 씀"""
        pos = self.state["positions"]
        if not pos or time.time() - getattr(self, "_fund_at", 0) < FUNDING_CHECK_SEC:
            return
        self._fund_at = time.time()
        try:
            data = get("/fapi/v1/premiumIndex")
        except Exception as e:
            log(f"[안내] 펀딩비 확인 실패 (매매는 그대로): {str(e)[:100]}")
            return
        now_ms = int(time.time() * 1000)
        info = {d["symbol"]: d for d in data if isinstance(d, dict) and "symbol" in d}
        paid = []
        for sym, p in pos.items():
            d = info.get(sym)
            if not d:
                continue
            nft, rate = p.get("fundNext"), p.get("fundRate")
            if nft and rate is not None and now_ms >= nft:          # 정산이 지나감 → 직전 예상치로 정산된 것으로 봄
                f = rate * 100 * (-1 if p["side"] == "long" else 1)
                p["fundPct"] = round(p.get("fundPct", 0.0) + f, 4)
                p["fundN"] = p.get("fundN", 0) + 1
                paid.append(f"{sym.replace('USDT', '')} {'롱' if p['side'] == 'long' else '숏'} {f:+.3f}%")
            try:
                p["fundRate"] = float(d.get("lastFundingRate") or 0)
                p["fundNext"] = int(d.get("nextFundingTime") or 0) or None
            except (TypeError, ValueError):
                pass
            self.fund_hot_mark(sym, p)
        if paid:
            log("[펀딩비 관찰] 정산 반영(손익 계산엔 안 넣음): " + ", ".join(paid[:12]) + (" 외" if len(paid) > 12 else ""))

    def giveback_watch(self, sym, p, price, fav):
        """관찰 전용: 익절 쪽으로 GB_ARM 이상 갔다가 진입가까지 되밀린 첫 순간의 손익(수수료·밀림 포함)을 표시만 해 둠.
        청산·손익·판정·주문에는 전혀 쓰지 않음. 실패해도 매매는 그대로."""
        try:
            if p.get("gbPct") is not None:
                return
            tpm = abs(p["tp"] / p["entry"] - 1) * 100
            if tpm <= 0 or p.get("maxFav", 0.0) < GB_ARM * tpm or fav > GB_FLOOR:
                return
            long_ = p["side"] == "long"
            ex = price * (1 - SLIP) if long_ else price * (1 + SLIP)
            gross = (ex / p["entry"] - 1) if long_ else (p["entry"] / ex - 1)
            p["gbPct"] = round((gross - 2 * FEE) * 100, 4)
            log(f"[청산 관찰] {sym} {'롱' if long_ else '숏'}{' 실주문' if p.get('live') else ''} 익절까지 "
                f"{p['maxFav'] / tpm * 100:.0f}% 갔다가 진입가로 되밀림 → 여기서 본전 정리했다면 {p['gbPct']:+.2f}% "
                f"(관찰만, 실제 청산은 그대로)")
        except Exception as e:
            log(f"[안내] 되밀림 관찰 기록 실패(매매엔 영향 없음): {str(e)[:120]}")

    def deepcut_watch(self, sym, p, price):
        """관찰 전용: 손절폭이 DC_SL% 이상인 거래가 순손익(수수료·밀림 포함) -DC_CUT% 이하로 처음 빠진 순간을 표시만 해 둠.
        청산·손익·판정·주문에는 전혀 쓰지 않음. 실패해도 매매는 그대로."""
        try:
            if p.get("dcPct") is not None:
                return
            if abs(p["sl"] / p["entry"] - 1) * 100 < DC_SL:
                return
            long_ = p["side"] == "long"
            ex = price * (1 - SLIP) if long_ else price * (1 + SLIP)
            net = ((ex / p["entry"] - 1) if long_ else (p["entry"] / ex - 1)) - 2 * FEE
            if net * 100 > -DC_CUT:
                return
            p["dcPct"] = round(net * 100, 4)
            log(f"[청산 관찰] {sym} {'롱' if long_ else '숏'}{' 실주문' if p.get('live') else ''} 넓은 손절 거래가 "
                f"{p['dcPct']:+.2f}%까지 빠짐 → 여기서 일찍 끊었다면 {p['dcPct']:+.2f}% (관찰만, 실제 청산은 그대로)")
        except Exception as e:
            log(f"[안내] 넓은 손절 관찰 기록 실패(매매엔 영향 없음): {str(e)[:120]}")

    def deepcut_record(self, kind, sym, p, pct):
        """관찰 전용: 넓은 손절 표시가 붙은 거래가 끝나면 '일찍 끊었다면' vs 실제 손익 차이를 누적"""
        try:
            dc = p.get("dcPct")
            if dc is None:
                return
            d = self.state.setdefault("dcStats", {}).setdefault(kind, {"n": 0, "sumDiff": 0.0, "better": 0,
                                                                        "sumActual": 0.0, "sumDc": 0.0})
            diff = dc - pct
            d["n"] += 1
            d["sumDiff"] = round(d["sumDiff"] + diff, 4)
            d["better"] += 1 if diff > 0 else 0
            d["sumActual"] = round(d["sumActual"] + pct, 4)
            d["sumDc"] = round(d["sumDc"] + dc, 4)
            self.state["dcRecent"] = (self.state.get("dcRecent") or [])[-9:] + [
                {"symbol": sym, "side": p["side"], "kind": kind, "dc": round(dc, 3), "actual": round(pct, 3)}]
        except Exception as e:
            log(f"[안내] 넓은 손절 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def deepcut_view(self):
        rows = [{"kind": k, "n": v["n"], "better": v["better"],
                 "avgDiff": round(v["sumDiff"] / v["n"], 3) if v["n"] else None,
                 "avgActual": round(v["sumActual"] / v["n"], 3) if v["n"] else None,
                 "avgDc": round(v["sumDc"] / v["n"], 3) if v["n"] else None}
                for k, v in sorted((self.state.get("dcStats") or {}).items())]
        return {"sl": DC_SL, "cut": DC_CUT, "liveOn": DEEP_CUT_LIVE, "rows": rows, "recent": (self.state.get("dcRecent") or [])[-5:],
                "open": sum(1 for q in self.state["positions"].values() if q.get("dcPct") is not None)}

    def giveback_record(self, kind, sym, p, pct):
        """관찰 전용: 되밀림 표시가 붙은 거래가 끝나면 '본전 정리했다면' vs 실제 손익 차이를 누적"""
        try:
            gb = p.get("gbPct")
            if gb is None:
                return
            d = self.state.setdefault("gbStats", {}).setdefault(kind, {"n": 0, "sumDiff": 0.0, "better": 0,
                                                                        "sumActual": 0.0, "sumGb": 0.0})
            diff = gb - pct
            d["n"] += 1
            d["sumDiff"] = round(d["sumDiff"] + diff, 4)
            d["better"] += 1 if diff > 0 else 0
            d["sumActual"] = round(d["sumActual"] + pct, 4)
            d["sumGb"] = round(d["sumGb"] + gb, 4)
            self.state["gbRecent"] = (self.state.get("gbRecent") or [])[-9:] + [
                {"symbol": sym, "side": p["side"], "kind": kind, "gb": round(gb, 3), "actual": round(pct, 3)}]
        except Exception as e:
            log(f"[안내] 되밀림 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def giveback_view(self):
        rows = [{"kind": k, "n": v["n"], "better": v["better"],
                 "avgDiff": round(v["sumDiff"] / v["n"], 3) if v["n"] else None,
                 "avgActual": round(v["sumActual"] / v["n"], 3) if v["n"] else None,
                 "avgGb": round(v["sumGb"] / v["n"], 3) if v["n"] else None}
                for k, v in sorted((self.state.get("gbStats") or {}).items())]
        return {"arm": GB_ARM, "rows": rows, "recent": (self.state.get("gbRecent") or [])[-5:],
                "open": sum(1 for q in self.state["positions"].values() if q.get("gbPct") is not None)}

    def tp_run_start(self, kind, sym, p, price):
        """관찰 전용: 익절로 끝난 거래의 청산 가격을 기억해 두고 TR_HOURS 동안 같은 방향으로 더 간 폭을 잼.
        청산·손익·판정·주문에는 전혀 쓰지 않음. 실패해도 매매는 그대로."""
        try:
            tpm = abs(p["tp"] / p["entry"] - 1) * 100
            tr = self.state.setdefault("tpRun", {"open": [], "stats": {}, "recent": []})
            tr["open"] = (tr.get("open") or [])[-(TR_MAX_OPEN - 1):] + [
                {"symbol": sym, "side": p["side"], "kind": kind, "px": price, "tpm": round(tpm, 3),
                 "at": int(time.time() * 1000), "until": int(time.time()) + TR_HOURS * 3600, "up": 0.0, "dn": 0.0}]
        except Exception as e:
            log(f"[안내] 익절 뒤 추적 시작 실패(매매엔 영향 없음): {str(e)[:120]}")

    def tp_run_track(self):
        """관찰 전용: 추적 중인 익절 건의 '그 뒤 더 간 폭(up)'·'되돌아간 폭(dn)'을 갱신하고, 끝나면 집계"""
        tr = self.state.get("tpRun")
        if not tr or not tr.get("open"):
            return
        try:
            px = prices(list({o["symbol"] for o in tr["open"]}))
        except Exception as e:
            log(f"[안내] 익절 뒤 추적 가격 확인 실패(매매엔 영향 없음): {str(e)[:100]}")
            return
        now, keep = int(time.time()), []
        for o in tr["open"]:
            price = px.get(o["symbol"])
            if price:
                mv = (price / o["px"] - 1) * 100 * (1 if o["side"] == "long" else -1)
                o["up"] = round(max(o.get("up", 0.0), mv), 3)
                o["dn"] = round(min(o.get("dn", 0.0), mv), 3)
                o["end"] = round(mv, 3)
            if now < o["until"]:
                keep.append(o)
                continue
            d = tr.setdefault("stats", {}).setdefault(o["kind"], {"n": 0, "sumUp": 0.0, "sumEnd": 0.0, "sumDn": 0.0,
                                                                  "half": 0, "full": 0})
            d["n"] += 1
            d["sumUp"] = round(d["sumUp"] + o["up"], 4)
            d["sumDn"] = round(d["sumDn"] + o["dn"], 4)
            d["sumEnd"] = round(d["sumEnd"] + o.get("end", 0.0), 4)
            d["half"] += 1 if o["up"] >= 0.5 * o["tpm"] else 0       # 익절폭의 절반 이상 더 감
            d["full"] += 1 if o["up"] >= o["tpm"] else 0             # 익절폭만큼 한 번 더 감
            tr["recent"] = (tr.get("recent") or [])[-9:] + [
                {"symbol": o["symbol"], "side": o["side"], "kind": o["kind"], "tpm": o["tpm"], "up": o["up"],
                 "dn": o["dn"], "end": o.get("end", 0.0)}]
            log(f"[청산 관찰] {o['symbol']} {'롱' if o['side'] == 'long' else '숏'}{' 실주문' if o['kind'] == 'live' else ''} "
                f"익절 뒤 {TR_HOURS}시간: 최대 {o['up']:+.2f}% 더 감 · 최저 {o['dn']:+.2f}% · 끝 {o.get('end', 0.0):+.2f}% "
                f"(익절폭 {o['tpm']:.1f}%, 관찰만)")
        tr["open"] = keep

    def tp_run_view(self):
        tr = self.state.get("tpRun") or {}
        rows = [{"kind": k, "n": v["n"], "avgUp": round(v["sumUp"] / v["n"], 3) if v["n"] else None,
                 "avgDn": round(v["sumDn"] / v["n"], 3) if v["n"] else None,
                 "avgEnd": round(v["sumEnd"] / v["n"], 3) if v["n"] else None, "half": v["half"], "full": v["full"]}
                for k, v in sorted((tr.get("stats") or {}).items())]
        return {"hours": TR_HOURS, "rows": rows, "recent": (tr.get("recent") or [])[-5:], "open": len(tr.get("open") or [])}

    def fund_hot_mark(self, sym, p):
        """관찰 전용: 다음 정산 예상 펀딩비가 내 방향에 FUND_HOT_PCT% 이상 불리하면(롱은 +펀딩, 숏은 -펀딩) 포지션에
        '펀딩 과열' 표시(fundHot)를 남기고 정산마다 한 번 로그로 알림. 청산·손익·판정·실주문에는 전혀 안 씀"""
        try:
            rate = p.get("fundRate")
            if rate is None:
                return
            f = rate * 100 * (-1 if p["side"] == "long" else 1)     # 내 쪽에서 본 다음 정산 예상(%) — 음수면 냄
            if f > -FUND_HOT_PCT:
                return
            p["fundHot"] = True
            p["fundWorst"] = round(min(p.get("fundWorst", 0.0), f), 4)
            nft = p.get("fundNext")
            if nft and p.get("fundHotWarned") != nft:
                p["fundHotWarned"] = nft
                tpm = abs(p["tp"] / p["entry"] - 1) * 100 if p.get("entry") else 0
                left = max(0, int((nft - time.time() * 1000) / 60000))
                share = f" (익절폭 {tpm:.1f}%의 {abs(f) / tpm * 100:.0f}%)" if tpm > 0 else ""
                log(f"[펀딩비 경고] {sym.replace('USDT', '')} {'롱' if p['side'] == 'long' else '숏'}"
                    f"{' 실주문' if p.get('live') else ''} · 다음 정산 예상 {f:+.3f}%{share} · 정산까지 약 {left}분 "
                    f"→ '펀딩 과열' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 펀딩 과열 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def funding_record(self, kind, p, pct):
        """청산 1건의 누적 펀딩비를 방향별 표에 더함 (관찰 전용)"""
        k = f"{kind}|{p['side']}"
        d = self.state.setdefault("fundStats", {}).setdefault(k, {"n": 0, "sumPct": 0.0, "sumFund": 0.0, "paidN": 0})
        d["n"] += 1
        d["sumPct"] = round(d["sumPct"] + pct, 4)
        d["sumFund"] = round(d["sumFund"] + p.get("fundPct", 0.0), 4)
        d["paidN"] += p.get("fundN", 0)
        try:                                              # 펀딩 과열(fundHot) / 보통 결과를 따로 (관찰 전용)
            h = self.state.setdefault("fundHotStats", {}).setdefault(
                f"{kind}|{'hot' if p.get('fundHot') else 'ok'}|{p['side']}",
                {"n": 0, "wins": 0, "sumPct": 0.0, "sumFund": 0.0})
            h["n"] += 1
            h["wins"] += 1 if pct > 0 else 0
            h["sumPct"] = round(h["sumPct"] + pct, 4)
            h["sumFund"] = round(h["sumFund"] + p.get("fundPct", 0.0), 4)
        except Exception as e:
            log(f"[안내] 펀딩 과열 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def events(self):
        """경제 일정표(bot/events.json, 업비트 봇과 같은 파일)를 30분마다 다시 받음. 실패하면 이전 값 (관찰 전용)"""
        if time.time() - getattr(self, "_events_at", 0) >= cb.EVENTS_REFRESH:
            self._events_at = time.time()
            try:
                res = requests.get(cb.EVENTS_URL, params={"t": int(time.time())}, timeout=10)
                if res.status_code == 200:
                    ev = res.json().get("events", [])
                    if isinstance(ev, list):
                        self.state["eventsCache"] = ev
            except Exception:
                pass
        return self.state.get("eventsCache") or []

    def event_now(self, ts=None):
        """관찰 전용: ts(기본 지금)가 일정(FOMC·CPI 등) 앞뒤 구간이면 (이름, 발표시각), 아니면 (None, None).
        진입·청산·금액·실주문 판단에는 전혀 쓰지 않음"""
        now = time.time() if ts is None else ts
        for e in self.events():
            try:
                at = datetime.fromisoformat(e["at"]).timestamp()
                if at - float(e.get("before_h", 2)) * 3600 <= now <= at + float(e.get("after_h", 2)) * 3600:
                    return e.get("name", "일정"), at
            except Exception:
                continue
        return None, None

    def event_mark(self, sym, name):
        try:
            p = self.state["positions"].get(sym)
            if p is None or "evt" in p:
                return
            p["evt"] = "in" if name else "out"
            if name:
                log(f"[일정 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} 진입 · "
                    f"{name} 앞뒤 구간 → '일정 구간 진입' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 일정 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def event_pass(self):
        """관찰 전용: 발표 시각을 들고 넘긴 포지션에 '일정 넘김' 표시 (일정 구간 진입이 아닌 것만)"""
        try:
            now = time.time()
            ats = []
            for e in self.events():
                try:
                    ats.append(datetime.fromisoformat(e["at"]).timestamp())
                except Exception:
                    continue
            for sym, p in self.state["positions"].items():
                t0 = (p.get("at") or 0) / 1000
                if t0 <= 0:
                    continue
                if "evt" not in p:                       # 이 기능 전에 연 포지션: 진입 시각으로 표시를 채움
                    p["evt"] = "in" if self.event_now(t0)[0] else "out"
                if p.get("evt") == "in" or p.get("evtThru"):
                    continue
                if any(t0 < at <= now for at in ats):
                    p["evtThru"] = True
                    log(f"[일정 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} "
                        f"발표 시각을 보유한 채 넘김 → '일정 넘김' 표시 (관찰만)")
        except Exception as e:
            log(f"[안내] 일정 넘김 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def event_record(self, kind, p, pct):
        """관찰 전용: 일정 구간 진입 / 발표 넘김 / 보통 거래 결과를 따로 누적 (표시가 없는 옛 포지션은 건너뜀)"""
        try:
            if "evt" not in p:
                return
            flag = "in" if p["evt"] == "in" else ("thru" if p.get("evtThru") else "out")
            k = f"{kind}|{flag}|{p['side']}"
            d = self.state.setdefault("eventStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
        except Exception as e:
            log(f"[안내] 일정 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def event_view(self):
        try:
            name, at = self.event_now()
            nxt = None
            now = time.time()
            for e in self.events():
                try:
                    t = datetime.fromisoformat(e["at"]).timestamp()
                except Exception:
                    continue
                if t > now and (nxt is None or t < nxt[0]):
                    nxt = (t, e.get("name", "일정"))
            rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None}
                    for k, v in sorted((self.state.get("eventStats") or {}).items())]
            pos = self.state["positions"].values()
            return {"now": name, "nowAt": int(at * 1000) if at else None,
                    "next": {"name": nxt[1], "at": int(nxt[0] * 1000)} if nxt else None, "rows": rows,
                    "openIn": sum(1 for q in pos if q.get("evt") == "in"), "openThru": sum(1 for q in pos if q.get("evtThru"))}
        except Exception:
            return None

    # --- 손절 직후 재진입 관찰 (진입·청산·금액·실주문 판단에는 전혀 안 씀) ---
    REENTRY_H = 6                                        # 같은 종목·같은 방향이 손절된 뒤 이 시간 안에 다시 들어가면 '재진입'

    def reentry_recent(self, sym, side, ts=None):
        """관찰 전용: sym·side 가 ts(기본 지금) 전 REENTRY_H 시간 안에 손절됐으면 그 손절 시각(초), 아니면 None"""
        try:
            now = time.time() if ts is None else ts
            ls = self.state.get("lastStop")
            if ls is None:                               # 처음 켤 때: 최근 거래 기록의 손절로 채움
                ls = {}
                for x in self.state.get("tradeLog") or []:
                    if "손절" in str(x.get("exit", "")):
                        try:
                            t = datetime.strptime(f"{datetime.now(KST).year}-{x['t']}", "%Y-%m-%d %H:%M").replace(tzinfo=KST).timestamp()
                        except Exception:
                            continue
                        k = f"{x['symbol']}|{x['side']}"
                        ls[k] = max(ls.get(k, 0), t)
                self.state["lastStop"] = ls
            t = ls.get(f"{sym}|{side}")
            return t if t and 0 <= now - t <= self.REENTRY_H * 3600 else None
        except Exception:
            return None

    def reentry_mark(self, sym):
        try:
            p = self.state["positions"].get(sym)
            if p is None or "reEnt" in p:
                return
            t = self.reentry_recent(sym, p["side"], (p.get("at") or 0) / 1000 or None)
            p["reEnt"] = bool(t)
            if t:
                log(f"[재진입 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} 진입 · "
                    f"같은 방향 손절 {round((time.time() - t) / 60)}분 뒤 다시 들어감 → '손절 후 재진입' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 재진입 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def reentry_record(self, kind, sym, p, pct, reason):
        """관찰 전용: 손절 후 재진입 / 보통 거래 결과를 따로 누적하고, 이번 청산이 손절이면 손절 시각을 남김"""
        try:
            if "손절" in str(reason or ""):
                self.reentry_recent(sym, p["side"])      # lastStop 초기화 보장
                self.state.setdefault("lastStop", {})[f"{sym}|{p['side']}"] = time.time()
            if "reEnt" not in p:                          # 이 기능 전에 연 포지션은 건너뜀
                return
            k = f"{kind}|{'re' if p['reEnt'] else 'normal'}|{p['side']}"
            d = self.state.setdefault("reentryStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["worst"] = round(min(d["worst"], pct), 3)
        except Exception as e:
            log(f"[안내] 재진입 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    CROWD_HI = 5                                         # 진입 때 같은 방향 실보유가 이 개수 이상이면 '몰림'

    def crowd_mark(self, sym):
        """관찰 전용: 진입 때 같은 방향으로 이미 들고 있던 다른 포지션 수(실주문은 실보유끼리, 모의는 모의끼리)를 표시.
        한쪽으로 몰렸을 때 성적이 나빠지는지(함께 손절되는지) 보는 용도. 진입·청산·금액·실주문 판단에는 전혀 안 씀"""
        try:
            p = self.state["positions"].get(sym)
            if p is None or "crowd" in p:
                return
            live = bool(p.get("live"))
            n = sum(1 for k, q in self.state["positions"].items()
                    if k != sym and q.get("side") == p["side"] and bool(q.get("live")) == live)
            p["crowd"] = n
            if n >= self.CROWD_HI:
                log(f"[몰림 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if live else ''} 진입 · "
                    f"같은 방향 {'실보유' if live else '모의 보유'} 이미 {n}개 → '한쪽 몰림' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 몰림 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def crowd_record(self, kind, p, pct):
        """관찰 전용: 몰림(같은 방향 CROWD_HI개 이상) / 보통 진입의 결과를 따로 누적"""
        try:
            if "crowd" not in p:                          # 이 기능 전에 연 포지션은 건너뜀
                return
            k = f"{kind}|{'hi' if p['crowd'] >= self.CROWD_HI else 'lo'}|{p['side']}"
            d = self.state.setdefault("crowdStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["worst"] = round(min(d["worst"], pct), 3)
        except Exception as e:
            log(f"[안내] 몰림 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def crowd_view(self):
        try:
            rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None, "worst": v.get("worst")}
                    for k, v in sorted((self.state.get("crowdStats") or {}).items())]
            pos = self.state["positions"].values()
            now = {s: sum(1 for q in pos if q.get("live") and q.get("side") == s) for s in ("long", "short")}
            return {"hi": self.CROWD_HI, "rows": rows, "liveNow": now}
        except Exception:
            return None

    # --- BTC 단기 흐름 역행 관찰 (진입·청산·금액·실주문 판단에는 전혀 안 씀) ---
    def btcflow_mark(self, sym):
        """관찰 전용: 진입 때 BTC 최근 2시간 변화를 표시. 숏인데 BTC가 BF_HI% 이상 오르는 중이거나
        롱인데 BF_HI% 이상 빠지는 중이면 '역행', 같은 쪽으로 BF_HI% 이상이면 '순행', 나머지는 '잔잔'.
        급락 뒤 반등 때 숏이 줄줄이 손절되는지(또는 반대) 보는 용도"""
        try:
            p = self.state["positions"].get(sym)
            if p is None or "btc2h" in p:
                return
            self.regime()                                # 봉마다 한 번만 BTC 시세를 받음(이미 받았으면 재사용)
            v = getattr(self, "_btc2h", None)
            if v is None:
                return
            p["btc2h"] = v
            up = v if p["side"] == "long" else -v        # 내 방향 기준으로 BTC가 도와주는 정도
            if up <= -BF_HI:
                log(f"[BTC 흐름 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} 진입 · "
                    f"BTC 2시간 {v:+.2f}% (내 방향과 반대) → '역행' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] BTC 흐름 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    @staticmethod
    def _btcflow_flag(p):
        v = p.get("btc2h")
        if v is None:
            return None
        up = v if p["side"] == "long" else -v
        return "against" if up <= -BF_HI else ("with" if up >= BF_HI else "flat")

    def btcflow_record(self, kind, p, pct):
        """관찰 전용: 역행 / 순행 / 잔잔 진입의 결과를 따로 누적"""
        try:
            f = self._btcflow_flag(p)
            if f is None:                                # 이 기능 전에 연 포지션은 건너뜀
                return
            k = f"{kind}|{f}|{p['side']}"
            d = self.state.setdefault("btcFlowStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["worst"] = round(min(d["worst"], pct), 3)
        except Exception as e:
            log(f"[안내] BTC 흐름 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def btcflow_view(self):
        try:
            rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None, "worst": v.get("worst")}
                    for k, v in sorted((self.state.get("btcFlowStats") or {}).items())]
            opn = sum(1 for q in self.state["positions"].values() if self._btcflow_flag(q) == "against")
            return {"hi": BF_HI, "now": getattr(self, "_btc2h", None), "rows": rows, "openAgainst": opn}
        except Exception:
            return None

    # --- 손절폭/익절폭 비대칭 관찰 (진입·청산·금액·실주문 판단에는 전혀 안 씀) ---
    ASYM_HI = 2.5                                        # 손절폭이 익절폭의 이 배 이상이면 '비대칭' (예: 익절+1.5%/손절-5%)

    @staticmethod
    def _asym_ratio_desc(desc):
        m = re.search(r"익절\+([\d.]+)% / 손절-([\d.]+)%", desc or "")
        if not m or float(m.group(1)) <= 0:
            return None
        return float(m.group(2)) / float(m.group(1))

    def _asym_ratio_pos(self, p):
        try:
            e, tp, sl = float(p["entry"]), float(p["tp"]), float(p["sl"])
            if abs(tp - e) > 0:
                return abs(sl - e) / abs(tp - e)
        except Exception:
            pass
        return self._asym_ratio_desc(p.get("desc"))

    def _asym_add(self, kind, ratio, side, pct):
        k = f"{kind}|{'hi' if ratio >= self.ASYM_HI else 'lo'}|{side}"
        d = self.state["asymStats"].setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0, "sumR": 0.0})
        d["n"] += 1
        d["wins"] += 1 if pct > 0 else 0
        d["sumPct"] = round(d["sumPct"] + pct, 4)
        d["worst"] = round(min(d["worst"], pct), 3)
        d["sumR"] = round(d["sumR"] + ratio, 3)

    def _asym_seed(self):
        """처음 한 번: 이미 끝난 거래 기록(tradeLog)으로 집계를 채워 바로 비교할 수 있게 함"""
        if "asymStats" in self.state:
            return
        self.state["asymStats"] = {}
        for t in self.state.get("tradeLog") or []:
            r = self._asym_ratio_desc(t.get("desc"))
            if r is None or t.get("pct") is None:
                continue
            self._asym_add("live" if t.get("live") else "paper", r, t.get("side") or "long", float(t["pct"]))

    def asym_record(self, kind, p, pct):
        """관찰 전용: 손절폭/익절폭 비율이 큰(비대칭) 규칙과 보통 규칙의 결과를 따로 누적"""
        try:
            self._asym_seed()
            r = self._asym_ratio_pos(p)
            if r is None:
                return
            self._asym_add(kind, r, p["side"], pct)
        except Exception as e:
            log(f"[안내] 비대칭 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def asym_view(self):
        try:
            self._asym_seed()
            rows = []
            for k, v in sorted((self.state.get("asymStats") or {}).items()):
                kind, flag, side = k.split("|")
                n = v["n"]
                rows.append({"kind": kind, "flag": flag, "side": side, "n": n, "wins": v["wins"],
                             "avgPct": round(v["sumPct"] / n, 3) if n else None, "worst": v.get("worst"),
                             # 이 비율로 본전이 되려면 필요한 승률 ≈ R/(1+R) (수수료 제외)
                             "beWin": round((v["sumR"] / n) / (1 + v["sumR"] / n), 3) if n else None})
            op = [q for q in self.state["positions"].values() if (self._asym_ratio_pos(q) or 0) >= self.ASYM_HI]
            return {"hi": self.ASYM_HI, "rows": rows, "open": len(op), "openLive": sum(1 for q in op if q.get("live"))}
        except Exception:
            return None

    # --- 실주문 건너뛴 신호의 결과 관찰 (진입·청산·금액·실주문 판단에는 전혀 안 씀) ---
    def skip_mark(self, sym):
        """관찰 전용: 실주문 대신 모의로 간 신호에 그 이유를 표시 — 건너뛴 게 잘한 일이었는지 나중에 이유별로 확인"""
        try:
            p = self.state["positions"].get(sym)
            why = getattr(self, "_skip_why", None)
            if p is None or p.get("live") or "skipWhy" in p or not why:
                return
            p["skipWhy"] = str(why)[:40]
        except Exception as e:
            log(f"[안내] 건너뜀 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def skip_record(self, p, pct):
        """관찰 전용: 건너뛴 이유별로 그 신호의 모의 결과를 누적(n·승·평균·최악)"""
        try:
            why = p.get("skipWhy")
            if not why:                                   # 이 기능 전에 연 포지션·이유 없는 모의는 건너뜀
                return
            k = f"{why}|{p['side']}"
            d = self.state.setdefault("skipOutStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["worst"] = round(min(d["worst"], pct), 3)
        except Exception as e:
            log(f"[안내] 건너뜀 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def skip_view(self):
        try:
            rows = [{"why": k.rsplit("|", 1)[0], "side": k.rsplit("|", 1)[1], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None, "worst": v.get("worst")}
                    for k, v in sorted((self.state.get("skipOutStats") or {}).items())]
            return {"rows": rows, "open": sum(1 for q in self.state["positions"].values() if q.get("skipWhy"))}
        except Exception:
            return None

    # --- 종목 자체 24시간 역방향 큰 움직임 관찰 (진입·청산·금액·실주문 판단에는 전혀 안 씀) ---
    COINRUN_HI = 8.0                                     # 진입 때 그 종목 최근 24시간이 내 방향과 이만큼(%) 이상 반대로 움직였으면 '역주행'(예: +8% 급등 중 숏)

    def coinrun_mark(self, sym, cl):
        """관찰 전용: 진입 직전 그 종목 15분봉 96개(24시간) 변화율을 포지션에 표시. 숏은 상승, 롱은 하락이 '역주행'"""
        try:
            p = self.state["positions"].get(sym)
            if p is None or "run24" in p or not cl or len(cl) < 97:
                return
            a, b = float(cl[-97]["trade_price"]), float(cl[-1]["trade_price"])
            if a <= 0:
                return
            ch = round((b / a - 1) * 100, 2)
            p["run24"] = ch
            against = ch if p["side"] == "short" else -ch
            if against >= self.COINRUN_HI:
                log(f"[역주행 관찰] {sym} {'롱' if p['side'] == 'long' else '숏'}{' 실주문' if p.get('live') else ''} 진입 · "
                    f"이 종목 24시간 {'+' if ch > 0 else ''}{ch}% (내 방향과 반대 {self.COINRUN_HI}% 이상) → '역주행 진입' 표시 (관찰만, 매매는 그대로)")
        except Exception as e:
            log(f"[안내] 역주행 관찰 표시 실패(매매엔 영향 없음): {str(e)[:120]}")

    def coinrun_record(self, kind, p, pct):
        try:
            if "run24" not in p:                          # 이 기능 전에 연 포지션은 건너뜀
                return
            against = p["run24"] if p["side"] == "short" else -p["run24"]
            k = f"{kind}|{'against' if against >= self.COINRUN_HI else 'normal'}|{p['side']}"
            d = self.state.setdefault("coinRunStats", {}).setdefault(k, {"n": 0, "wins": 0, "sumPct": 0.0, "worst": 0.0})
            d["n"] += 1
            d["wins"] += 1 if pct > 0 else 0
            d["sumPct"] = round(d["sumPct"] + pct, 4)
            d["worst"] = round(min(d["worst"], pct), 3)
        except Exception as e:
            log(f"[안내] 역주행 관찰 집계 실패(매매엔 영향 없음): {str(e)[:120]}")

    def coinrun_view(self):
        try:
            rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None, "worst": v.get("worst")}
                    for k, v in sorted((self.state.get("coinRunStats") or {}).items())]
            op = 0
            for q in self.state["positions"].values():
                if "run24" in q and (q["run24"] if q.get("side") == "short" else -q["run24"]) >= self.COINRUN_HI:
                    op += 1
            return {"hi": self.COINRUN_HI, "rows": rows, "open": op}
        except Exception:
            return None

    def reentry_view(self):
        try:
            rows = [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"], "wins": v["wins"],
                     "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None, "worst": v.get("worst")}
                    for k, v in sorted((self.state.get("reentryStats") or {}).items())]
            return {"hours": self.REENTRY_H, "rows": rows,
                    "open": sum(1 for q in self.state["positions"].values() if q.get("reEnt"))}
        except Exception:
            return None

    def scan(self):
        st = self.state
        bar = int(time.time() // (TF * 60))
        if st.get("scannedBar") == bar or time.time() % (TF * 60) < 20:   # 새 봉이 닫힌 뒤 한 번만 확인
            return
        st["scannedBar"] = bar
        self.regime()                                    # 관찰 전용: 신호가 없어도 봉마다 국면을 계산해 대시보드에 지금 국면 표시 (매매 영향 없음)
        self.event_pass()                                # 관찰 전용: 발표 시각을 들고 넘긴 포지션 표시 (매매 영향 없음)
        n_paper = lambda: sum(1 for p in st["positions"].values() if not p.get("live"))
        n_live = lambda: sum(1 for p in st["positions"].values() if p.get("live"))
        # 모의 칸(10)과 실주문 칸(BINANCE_MAX_LIVE)을 따로 셈 — 모의가 칸을 다 채워도 실주문 신호는 계속 확인
        if n_paper() >= self.max_open and (not self.live_on() or n_live() >= self.max_live):
            return
        for sym, strat in list(st["strategies"].items()):
            if sym in st["positions"]:
                continue
            if n_paper() >= self.max_open and (not self.live_on() or n_live() >= self.max_live):
                break
            cl = klines(sym, 300)
            if len(cl) < 100:
                continue
            last_t = cl[-1]["t"]
            if st["lastBar"].get(sym) == last_t:
                continue
            st["lastBar"][sym] = last_t
            ser = series_of(cl if strat["side"] == "long" else inverted(cl))
            if not ser.signal(strat["spec"])[-1]:
                continue
            px = prices([sym]).get(sym)
            if not px:
                continue
            reg = self.regime()                          # 관찰 전용 기록 (진입 판단에는 안 씀)
            sw = self.side_weak(strat["side"])           # 관찰 전용: 약한 방향 표시 (진입 판단에는 안 씀)
            evn, _ = self.event_now()                    # 관찰 전용: 경제 일정 구간 표시 (진입 판단에는 안 씀)
            self._skip_why = None
            usdt = self.live_ok(strat, sym)
            if usdt and self.open_live(sym, strat, px, usdt):
                if sym in st["positions"] and reg:
                    st["positions"][sym].setdefault("regime", reg)
                self.side_weak_mark(sym, sw)
                self.event_mark(sym, evn)
                self.reentry_mark(sym)
                self.crowd_mark(sym)
                self.btcflow_mark(sym)
                self.coinrun_mark(sym, cl)
                self.slipsym_mark(sym)
                self.mkt_mark(sym)                       # 기록 전용: 진입 때 시장 지표
                continue
            if n_paper() < self.max_open:
                self.open_paper(sym, strat, px)
                if sym in st["positions"] and reg:
                    st["positions"][sym].setdefault("regime", reg)
                self.side_weak_mark(sym, sw)
                self.event_mark(sym, evn)
                self.reentry_mark(sym)
                self.crowd_mark(sym)
                self.btcflow_mark(sym)
                self.coinrun_mark(sym, cl)
                self.slipsym_mark(sym)
                self.skip_mark(sym)
                self.mkt_mark(sym)                       # 기록 전용: 진입 때 시장 지표
        save_state(st)

    # --- 실주문 ---
    def live_day(self):
        ll = self.state["liveLedger"]
        d = cb.today_key()
        if ll["day"] != d:
            ll.update({"day": d, "dayPnl": 0.0, "dayTrades": 0})
        m = datetime.now(KST).strftime("%Y-%m")
        if ll.get("month") != m:
            ll.update({"month": m, "monthPnl": 0.0, "monthTrades": 0})
        ll.setdefault("peak", max(0.0, ll.get("pnlUsdt", 0.0)))
        return ll

    def owner_paused(self):
        """업비트 봇이 대시보드에서 일시정지 상태면 바이낸스 실주문도 새로 하지 않음"""
        try:
            h = self.cloud._auth()
            r = requests.get(f"{cb.FS_BASE}/users/{self.cloud.uid}/status/current", headers=h, timeout=10)
            f = r.json().get("fields", {}) if r.status_code == 200 else {}
            return cb.from_fs(f.get("botState", {"stringValue": ""})) == "paused"
        except Exception:
            return False

    def live_skip(self, why):
        """신호가 나왔는데 실주문 대신 모의로 간 이유를 세어 둠(대시보드 '실주문 안 한 이유' 표시용, 판단에는 안 씀)"""
        sk = self.state.setdefault("liveSkip", {})
        d = cb.today_key()
        if sk.get("day") != d:
            sk.clear()
            sk.update({"day": d, "counts": {}})
        sk["counts"][why] = sk["counts"].get(why, 0) + 1
        sk["last"] = why
        sk["lastAt"] = int(time.time() * 1000)
        self._skip_why = why                             # 관찰 전용: 이 신호가 모의로 갈 때 이유를 표시하려고 남김
        return 0.0

    def live_on(self):
        """새 실주문을 내도 되는 상태(설정 live + 계좌 연결 정상)"""
        return bool(self.live and getattr(self, "live_new", True))

    def live_ok(self, strat, sym=None):
        """실주문 해도 되면 금액(USDT), 아니면 0 — 돈 지키기 조건을 모두 통과해야 함"""
        if not self.live_on():
            return self.live_skip("실주문 꺼짐(설정 paper·키 확인 실패)")
        if self.ai_on():
            return self.live_skip("AI 판단 방식(설정)")            # AI가 실주문을 맡는 동안 규칙 신호는 모의로만 기록
        if self.slow_mode():
            return self.live_skip("느린 추세 방식(설정)")          # 느린 추세 방식이 실주문을 맡는 동안 규칙 신호는 모의로만 기록
        rb = self.state["ruleBook"].get(strat["rid"]) or {}
        if rb.get("status") != "proven" and not self.side_ok(strat["side"], rb):
            return self.live_skip(self.skip_why(rb))
        g, now = self.state["guard"], time.time()
        if g.get("paused"):
            return self.live_skip("일시정지(대시보드)")
        if g.get("blockUntil", 0) > now:
            return self.live_skip("보호 손절 주문 실패 후 쉬는 중")
        if g.get("restUntil", 0) > now:
            return self.live_skip(f"연속 {LOSS_STREAK_MAX}번 손실 후 쉬는 중")
        ll = self.live_day()
        if ll["monthPnl"] <= -self.month_loss:
            return self.live_skip("월 손실 한도 도달")
        if ll["dayPnl"] <= -self.daily_loss:
            return self.live_skip("하루 손실 한도 도달")
        if sum(1 for p in self.state["positions"].values() if p.get("live")) >= self.max_live:
            return self.live_skip("동시 실보유 최대")
        if SIDE_CAP_LIVE and sum(1 for p in self.state["positions"].values()
                                 if p.get("live") and p["side"] == strat["side"]) >= SIDE_CAP_LIVE:
            return self.live_skip("같은 방향 실보유 최대(설정)")
        if WEAK_HOUR_LIVE and self.weak_hour_now():
            return self.live_skip("약한 시간대(설정)")
        if REENTRY_SKIP_LIVE and sym and strat["side"] in REENTRY_SKIP_SIDES and self.reentry_recent(sym, strat["side"]):
            return self.live_skip("손절 직후 재진입(설정)")
        if REGIME_FOCUS_LIVE and self.regime_weak(strat["side"]):
            return self.live_skip("지금 국면에서 약한 방향(설정)")
        usdt, p = self.size_for(rb)
        if not usdt:
            return self.live_skip("이익 확률 낮은 규칙(40% 미만)")
        strat["_p"] = p
        return usdt

    def open_live(self, sym, strat, px, usdt):
        """실주문 진입 + 거래소 보호 손절. 성공하면 True, 실주문을 못 하면 False(→ 모의로)"""
        side = strat["side"]
        long_ = side == "long"
        try:
            if not self.live.filters:
                self.live.sync()
                self.live.load_filters()
            qty, need = self.live.qty_for(sym, usdt, px)
            if not qty and need:
                # 확률 배수로 줄인 금액이 최소 주문보다 작으면 최소 수량(수량 단위 올림)으로 — 내림 때문에 다시 미달되던 문제 수정
                mq, mv = self.live.min_qty(sym, px)
                if mq > 0 and mv <= self.order_usdt * SIZE_MAX_X:
                    qty, usdt = mq, mv
                else:
                    need = mv
            if not qty:
                log(f"[실주문 건너뜀] {sym} 최소 주문 {need:.0f} USDT > 허용 {self.order_usdt * SIZE_MAX_X:.0f} USDT → 모의로 처리")
                self.live_skip("최소 주문 금액 부족")
                return False
            self.live.prepare(sym)
            avg, filled = self.live.market(sym, "BUY" if long_ else "SELL", qty)
        except Exception as e:
            log(f"[실주문 실패] {sym}: {e} → 모의로 처리")
            # 바이낸스 -2019(증거금 부족)은 '주문 오류'와 따로 세어 둠 — 동시 실보유·금액이 잔고를 넘는지 대시보드에서 바로 보이게(판단에는 안 씀)
            self.live_skip("증거금 부족(가용 잔고 모자람)" if "-2019" in str(e) else "주문 오류")
            return False
        if filled <= 0 or avg <= 0:
            log(f"[실주문 확인 실패] {sym} 체결 수량 0 → 모의로 처리")
            self.live_skip("체결 확인 실패")
            return False
        sp = strat["spec"]
        cost = 2 * FEE * 100
        mv = sp.get("tp", 0.5) + cost
        tp = avg * (1 + mv / 100) if long_ else avg * (1 - mv / 100)
        sl = avg * (1 + sp["sl"] / 100) if long_ else avg * (1 - sp["sl"] / 100)
        p = {"side": side, "entry": avg, "tp": tp, "sl": sl, "usdt": filled * avg, "qty": filled,
             "live": True, "at": int(time.time() * 1000), "deadline": int(time.time()) + sp["hold"] * TF * 60,
             "rid": strat["rid"], "desc": strat["desc"], "maxFav": 0.0, "p": round(strat.get("_p", 0.5), 3),
             "sigPx": px}
        self.state["positions"][sym] = p
        save_state(self.state)
        log(f"★[실주문 진입] {sym} {'롱' if long_ else '숏'} {filled} ({filled * avg:.1f} USDT · 이익 확률 {p['p'] * 100:.0f}%) "
            f"@ {avg:.6g} · 익절 {tp:.6g} · 손절 {sl:.6g} · {strat['desc']}")
        if not self.arm_stop(sym, p):
            self.state["guard"].update({"blockUntil": time.time() + STOP_FAIL_BLOCK_HOURS * 3600,
                                        "blockWhy": "보호 손절 주문 실패"})
            log(f"[돈 지키기] {sym} 거래소 보호 손절을 못 걸어서 바로 정리 → {STOP_FAIL_BLOCK_HOURS}시간 실주문 쉼")
            self.close_live(sym, px, "보호 손절 실패로 즉시 정리", record=False)
        return True

    def arm_stop(self, sym, p):
        """거래소에 보호 손절 걸기 (봇 손절가보다 EXCHANGE_STOP_BUFFER%p 바깥, 기본 0.5). PC·봇이 멈춰도 거래소가 손실을 끊어 줌"""
        long_ = p["side"] == "long"
        move = abs((p["sl"] / p["entry"] - 1) * 100) + EXCHANGE_STOP_BUFFER
        trig = p["entry"] * (1 - move / 100) if long_ else p["entry"] * (1 + move / 100)
        trig = self.live.round_price(sym, trig, up=not long_)
        try:
            p["stopId"] = self.live.stop_order(sym, "SELL" if long_ else "BUY", trig)
            p["stopPx"] = trig
            save_state(self.state)
            log(f"[돈 지키기] {sym} 거래소 보호 손절 걸림 @ {trig:.6g} (-{move:.2f}%, 여유 {EXCHANGE_STOP_BUFFER:g}%p)")
            return True
        except Exception as e:
            log(f"[경고] {sym} 거래소 보호 손절 실패: {str(e)[:160]}")
            return False

    def slip_record(self, sym, p, exit_px):
        """관찰 전용: 실주문 체결가가 신호 가격보다 얼마나 불리했는지(+면 불리) 누적.
        모의는 한쪽 SLIP(0.02%)만 가정하므로, 실제 밀림이 더 크면 모의 성적이 실주문보다 좋게 보임.
        손익·판정·주문에는 전혀 쓰지 않음. 실패해도 매매는 그대로."""
        try:
            long_ = p["side"] == "long"
            st = self.state.setdefault("liveSlip", {"entryN": 0, "entrySum": 0.0, "entryWorse": 0,
                                                    "exitN": 0, "exitSum": 0.0, "exitWorse": 0, "recent": []})
            ent = ext = None
            sig, avg = p.get("sigPx"), p.get("entry")
            if sig and avg:
                ent = ((avg / sig - 1) if long_ else (sig / avg - 1)) * 100
                st["entryN"] += 1; st["entrySum"] += ent; st["entryWorse"] += 1 if ent > 0 else 0
            xs = p.pop("exitSigPx", None)
            if xs and exit_px:
                ext = ((xs / exit_px - 1) if long_ else (exit_px / xs - 1)) * 100
                st["exitN"] += 1; st["exitSum"] += ext; st["exitWorse"] += 1 if ext > 0 else 0
            if ent is not None or ext is not None:
                st["recent"] = (st.get("recent") or [])[-9:] + [{"symbol": sym, "side": p["side"],
                                "entry": None if ent is None else round(ent, 3), "exit": None if ext is None else round(ext, 3)}]
        except Exception as e:
            log(f"[안내] 체결 밀림 기록 실패(매매엔 영향 없음): {str(e)[:120]}")

    def curve_record(self, usdt):
        """관찰 전용: 실주문 1건마다 [시각, 손익 USDT(수수료 뺀 값), 그때 총자산]을 기록 → 대시보드 '거래 수익률(이체 제외)' 그래프.
        입금·출금은 거래 손익이 아니므로 이 곡선에 안 들어감. 매매·판정·주문에는 전혀 안 씀. 실패해도 매매는 그대로."""
        try:
            ex = getattr(self, "_exsnap", None) or {}
            eq = (ex.get("balance") or 0) + (ex.get("upnl") or 0)
            cv = self.state.setdefault("liveCurve", [])
            cv.append([int(time.time() * 1000), round(usdt, 4), round(eq, 2)])
            del cv[:-1500]
        except Exception as e:
            log(f"[안내] 거래 수익률 기록 실패(매매엔 영향 없음): {str(e)[:120]}")

    def curve_backfill(self):
        """처음 한 번만: 기록 기능이 생기기 전 실주문(tradeLog 최근 100건 안의 것)으로 곡선을 채움. 매매엔 영향 없음."""
        try:
            if "liveCurve" in self.state:
                return
            now = datetime.now(KST)
            hist = self.state.get("balHist") or []
            out = []
            for t in self.state.get("tradeLog") or []:
                if not t.get("live") or not t.get("t"):
                    continue
                d = datetime.strptime(f"{now.year}-{t['t']}", "%Y-%m-%d %H:%M").replace(tzinfo=KST)
                if d > now:
                    d = d.replace(year=now.year - 1)
                ts = int(d.timestamp() * 1000)
                eq = next((h[1] for h in reversed(hist) if h[0] <= ts), hist[0][1] if hist else 0)
                out.append([ts, round(float(t.get("usdt") or 0), 4), round(eq, 2)])
            self.state["liveCurve"] = out[-1500:]
            log(f"[안내] 거래 수익률 곡선 준비: 지난 실주문 {len(out)}건으로 채움")
        except Exception as e:
            self.state["liveCurve"] = []
            log(f"[안내] 거래 수익률 곡선 준비 실패(매매엔 영향 없음): {str(e)[:120]}")

    def book_live(self, sym, p, exit_px, reason, record=True):
        """실주문 1건 정리 결과를 장부에 반영 (봇이 닫았든 거래소 보호 손절이 닫았든)"""
        long_ = p["side"] == "long"
        self.slip_record(sym, p, exit_px)
        gross = (exit_px / p["entry"] - 1) if long_ else (p["entry"] / exit_px - 1)
        pct = (gross - 2 * FEE) * 100
        usdt = p["usdt"] * pct / 100
        ll = self.live_day()
        ll["trades"] += 1
        ll["wins"] += 1 if pct > 0 else 0
        ll["pnlUsdt"] = round(ll["pnlUsdt"] + usdt, 4)
        ll["dayPnl"] = round(ll["dayPnl"] + usdt, 4)
        ll["dayTrades"] += 1
        ll["monthPnl"] = round(ll["monthPnl"] + usdt, 4)
        ll["monthTrades"] += 1
        ll["peak"] = max(ll.get("peak", 0.0), ll["pnlUsdt"])
        self.curve_record(usdt)
        self.state["positions"].pop(sym, None)
        if record:
            self.rule_record(p["rid"], pct, "live")
        self.regime_record("live", p, pct)
        self.funding_record("live", p, pct)
        self.giveback_record("live", sym, p, pct)
        self.deepcut_record("live", sym, p, pct)
        self.side_weak_record("live", p, pct)
        self.event_record("live", p, pct)
        self.reentry_record("live", sym, p, pct, reason)
        self.crowd_record("live", p, pct)
        self.btcflow_record("live", p, pct)
        self.coinrun_record("live", p, pct)
        self.slipsym_record("live", p, pct)
        self.asym_record("live", p, pct)
        self.p_calib_record(p, pct, usdt)
        self.stop_gap_record(sym, p, pct, reason)
        if reason == "익절":
            self.tp_run_start("live", sym, p, exit_px)
        g = self.state["guard"]
        if reason != MANUAL_CLOSE and not self.ai_on() and not p.get("slow"):          # 사람이 끊은 거래와 AI 판단 방식 중의 거래는 '연속 손실 쉼' 계산에서 뺌(쉼은 규칙 신호에만 쓰는 장치)
            g["streak"] = g.get("streak", 0) + 1 if pct <= 0 else 0
        rest = ""
        if g.get("streak", 0) >= LOSS_STREAK_MAX:
            g["restUntil"] = time.time() + LOSS_STREAK_REST_HOURS * 3600
            g["restStart"] = int(time.time() * 1000)
            g["streak"] = 0
            rest = f" · 연속 {LOSS_STREAK_MAX}번 손실 → {LOSS_STREAK_REST_HOURS}시간 실주문 쉼 (대시보드에서 승인하면 바로 재개)"
        tl = self.state["tradeLog"]
        tl.append({"t": datetime.now(KST).strftime("%m-%d %H:%M"), "symbol": sym, "side": p["side"], "pct": round(pct, 3),
                   "usdt": round(usdt, 3), "exit": reason, "desc": p["desc"], "live": True, "regime": p.get("regime"),
                   "heldMin": round((time.time() * 1000 - p["at"]) / 60000), "maxFav": round(p.get("maxFav", 0), 2),
                   "fund": round(p.get("fundPct", 0.0), 4), "p": p.get("p"), "size": round(p.get("usdt", 0.0), 2)})
        del tl[:-100]
        save_state(self.state)
        log(f"★[실주문 청산] {sym} {'롱' if long_ else '숏'} {pct:+.2f}% ({usdt:+.2f} USDT, {reason}) · "
            f"오늘 실주문 {ll['dayTrades']}회 {ll['dayPnl']:+.2f} USDT · 이번 달 {ll['monthPnl']:+.2f} USDT"
            + (" · 하루 손실 한도 도달 → 9시까지 실주문 중지" if ll["dayPnl"] <= -self.daily_loss else "")
            + (" · 월 손실 한도 도달 → 다음 달까지 실주문 중지" if ll["monthPnl"] <= -self.month_loss else "") + rest)
        self.ledger_trade(sym, p, exit_px, pct, usdt, reason, True)      # 기록 전용: 거래 장부
        if p.get("ai"):
            try:
                self.ai_note_close(sym, p, pct, usdt, reason)
            except Exception as e:
                self.ai_warn("거래 기록 실패", e)
        if p.get("slow"):
            try:
                self.slow_note_close(sym, p, pct, usdt, reason)
            except Exception as e:
                self.slow_warn("거래 기록 실패", e)

    def close_live(self, sym, price, reason, record=True):
        p = self.state["positions"][sym]
        long_ = p["side"] == "long"
        try:
            avg, filled = self.live.market(sym, "SELL" if long_ else "BUY", p["qty"], reduce=True)
        except Exception as e:
            if "-2022" in str(e):
                # 코드 -2022(ReduceOnly 거절) = 대부분 거래소 보호 손절이 이미 체결돼 포지션이 없는 경우.
                # 예전엔 20초마다 같은 실패를 되풀이하다 1분 간격 확인 2번(약 80초) 뒤에야 장부에 반영했음.
                # 이제 거절을 '없어진 것 같음' 1번으로 세고 바로 거래소 포지션을 확인 → 거기서도 없으면 즉시 반영.
                # 거래소에 포지션이 남아 있으면 지금처럼 다음 확인 때 다시 청산 시도(보호 손절은 그대로).
                if not p.get("rejN"):
                    log(f"[실주문 청산 실패] {sym}: {e} — 거래소 보호 손절이 먼저 체결됐을 수 있어 바로 포지션 확인")
                p["rejN"] = p.get("rejN", 0) + 1
                p["missing"] = max(p.get("missing", 0), 1)
                self.check_exchange(force=True)
                return
            log(f"[실주문 청산 실패] {sym}: {e} — 다음 확인 때 다시 시도 (거래소 보호 손절은 그대로 걸려 있음)")
            return
        self.live.cancel_stops(sym)
        if avg:
            p["exitSigPx"] = price                                  # 관찰용: 청산 판단 때 가격(체결 밀림 비교)
        self.book_live(sym, p, avg or price, reason, record)

    def dash_fields(self):
        """대시보드 버튼 값(binanceTestOrderAt·binanceResumeAt·binanceCmds) 읽기. 쉼 해제·테스트 주문·대응 명령 확인이
        같은 문서를 같이 씀(CMD_POLL_SEC 안엔 다시 안 읽음). status/settings 1개만, 예비 문서는 가끔만"""
        now = time.time()
        if now - getattr(self, "_dash_at", 0) < CMD_POLL_SEC - 2 and getattr(self, "_dash_cache", None) is not None:
            return self._dash_cache
        if now < getattr(self, "_dash_backoff", 0):
            return None
        self._dash_n = getattr(self, "_dash_n", 0) + 1
        urls = [f"{cb.FS_BASE}/users/{self.cloud.uid}/status/settings"]
        if self._dash_n % DASH_READ_FALLBACK_EVERY == 1:
            urls.append(f"{cb.FS_BASE}/users/{self.cloud.uid}")
        out = {}
        h = self.cloud._auth()
        for url in urls:
            r = requests.get(url, headers=h, timeout=10)
            if r.status_code == 429:
                self._dash_backoff = now + DASH_READ_BACKOFF_SEC
                self.state["readLimitedUntil"] = int((now + DASH_READ_BACKOFF_SEC) * 1000)
                log(f"[경고] 웹페이지 읽기 한도 초과(429) → 대시보드 버튼(테스트 실주문·쉼 해제) 확인을 {DASH_READ_BACKOFF_SEC // 60}분 쉼 (매매·보유 관리는 계속)")
                self.upload(force=True)
                return None
            if r.status_code != 200:
                continue
            fields = r.json().get("fields", {})
            for k in ("binanceTestOrderAt", "binanceResumeAt"):
                v = fields.get(k)
                if v:
                    out[k] = max(out.get(k, 0), int(float(cb.from_fs(v) or 0)))
            v = fields.get("binanceCmds")                       # 대응 명령: {명령번호: {type, arg, at}}
            if v:
                try:
                    cmds = cb.from_fs(v)
                    if isinstance(cmds, dict):
                        out.setdefault("cmds", {}).update({str(k): c for k, c in cmds.items() if isinstance(c, dict)})
                except Exception:
                    pass
        self.state.pop("readLimitedUntil", None)
        self._dash_at, self._dash_cache = now, out
        return out

    def check_resume(self):
        """연속 손실로 쉬는 동안만 1분마다: 대시보드에서 '쉼 해제 승인'을 눌렀으면 바로 다시 실주문
        (보호 손절 실패 쉼·하루·월 손실 한도는 승인으로 풀지 않음)"""
        g = self.state["guard"]
        if g.get("restUntil", 0) <= time.time() or time.time() - getattr(self, "_last_resume_check", 0) < RESUME_CHECK_SEC:
            return
        self._last_resume_check = time.time()
        try:
            f = self.dash_fields()
        except Exception as e:
            log(f"[경고] 쉼 해제 승인 확인 실패(다음에 다시): {str(e)[:100]}")
            return
        if f is None:
            return
        at = f.get("binanceResumeAt", 0)
        if at > g.get("restStart", 0):
            g.update({"restUntil": 0, "streak": 0, "resumedAt": at})
            save_state(self.state)
            log("[돈 지키기] 대시보드에서 쉼 해제 승인 → 연속 손실 쉼을 풀고 바로 실주문 재개 (하루·월 손실 한도는 그대로)")
            self.upload(force=True)

    def check_test_order(self):
        """대시보드 '테스트 실주문' 버튼: 사용자가 누른 시각(binanceTestOrderAt)이 새로 생기면 한 번만,
        거래대금 1위 종목(보호 코인 제외, 이미 보유 중이거나 최소 주문 금액이 너무 크면 다음 순위)에 숏으로 BINANCE_ORDER_USDT 만큼 실주문.
        익절 +1% / 손절 -1% / 최대 4시간, 거래소 보호 손절도 평소처럼 걺. 하루·월 손실 한도와 쉼 상태는 그대로 지킴"""
        if time.time() - getattr(self, "_last_test_check", 0) < TEST_CHECK_SEC:
            return
        self._last_test_check = time.time()
        try:
            f = self.dash_fields()
        except Exception as e:
            log(f"[경고] 테스트 실주문 요청 확인 실패(다음에 다시): {str(e)[:100]}")
            return
        if f is None:
            return
        at = f.get("binanceTestOrderAt", 0)
        to = self.state.setdefault("testOrder", {})
        if not at or at <= to.get("at", 0):
            return

        def done(status, msg):
            self.state["testOrder"] = {"at": at, "status": status, "msg": msg, "doneAt": int(time.time() * 1000)}
            save_state(self.state)
            log(f"[테스트 실주문] {msg}")
            self.upload(force=True)

        if time.time() - at / 1000 > TEST_MAX_AGE_SEC:
            return done("expired", f"누른 지 {TEST_MAX_AGE_SEC // 60}분이 지난 요청이라 실행하지 않음 · 다시 눌러 주세요")
        if not self.live_on():
            return done("skipped", "실주문이 꺼져 있어 실행하지 않음 (bot_config.env BINANCE_TRADE_MODE=live·키 확인)")
        g, now = self.state["guard"], time.time()
        ll = self.live_day()
        if g.get("blockUntil", 0) > now:
            return done("skipped", "보호 손절 실패 후 쉬는 중이라 실행하지 않음")
        if ll["monthPnl"] <= -self.month_loss or ll["dayPnl"] <= -self.daily_loss:
            return done("skipped", "하루 또는 월 손실 한도에 닿아 실행하지 않음")
        skipped = []
        try:
            if not self.live.filters:
                self.live.sync()
                self.live.load_filters()
            cap = self.order_usdt * SIZE_MAX_X                   # 평소 실주문과 같은 최대 금액 안에서만
            sym = None
            for s_ in top_symbols(TOP_N):
                if s_ in self.state["positions"]:
                    continue
                need = (self.live.filters.get(s_) or {}).get("minNotional", 5)
                if need * 1.05 > cap:                            # 예: BTC 는 최소 주문이 커서 기본 금액으로는 못 삼
                    skipped.append(f"{s_.replace('USDT', '')} 최소 {need:g} USDT")
                    continue
                sym = s_
                break
            px = prices([sym]).get(sym) if sym else None
        except Exception as e:
            return done("failed", f"시세 확인 실패: {str(e)[:100]}")
        note = f" (건너뜀: {', '.join(skipped[:3])})" if skipped else ""
        if not sym or not px:
            return done("failed", "주문할 종목을 찾지 못함" + note)
        strat = {"side": "short", "rid": "manual-test", "_p": 0.5,
                 "desc": f"숏 테스트 실주문 (익절 +{TEST_TP:g}% · 손절 {TEST_SL:g}%)",
                 "spec": {"tp": TEST_TP, "sl": TEST_SL, "hold": TEST_HOLD_BARS}}
        log(f"[테스트 실주문] 대시보드 요청 받음 → {sym} 숏 {self.order_usdt:.0f} USDT 시도{note}")
        self.open_live(sym, strat, px, self.order_usdt)
        p = self.state["positions"].get(sym) or {}
        if p.get("live") and p.get("rid") == "manual-test":
            done("opened", f"{sym} 숏 진입 {p['qty']} @ {p['entry']:.6g} · 익절 {p['tp']:.6g} · 손절 {p['sl']:.6g}"
                 + (f" · 거래소 보호 손절 {p['stopPx']:.6g}" if p.get("stopPx") else "") + note)
        else:
            done("failed", f"{sym} 주문이 체결되지 않음 · 마지막 기록: {ACT[-1][15:] if ACT else '-'}")

    # ---------- 대시보드 대응 명령 (사용자가 화면에서 직접 누른 것만 실행) ----------
    def server_now(self):
        """명령이 얼마나 오래됐는지 볼 때 쓰는 시각(초): 실계좌가 연결돼 있으면 바이낸스 서버 시각 기준(PC 시계가 틀려도 됨)"""
        return time.time() + (getattr(self.live, "offset", 0) if self.live else 0) / 1000

    def check_commands(self):
        """대시보드 대응 버튼(status/settings 문서의 binanceCmds): 새 진입 멈춤·재개, 종목/방향/전체 정리, 본전 손절 올리기.
        한 명령은 한 번만 · 누른 지 CMD_MAX_AGE_SEC 넘은 것은 실행하지 않음 · 결과는 대시보드(cmd·cmdLog)로 돌려줌"""
        try:
            f = self.dash_fields()
        except Exception as e:
            if not getattr(self, "_cmd_warned", False):
                self._cmd_warned = True
                log(f"[경고] 대시보드 명령 확인 실패(다음에 다시): {str(e)[:100]}")
            return
        self._cmd_warned = False
        if not f:
            return
        seen = self.state.setdefault("cmdSeen", [])
        todo = sorted(((cid, c) for cid, c in (f.get("cmds") or {}).items() if cid not in seen),
                      key=lambda x: self._num(x[1].get("at")))
        if not todo:
            return
        for cid, c in todo:
            seen.append(cid)
            del seen[:-200]
            save_state(self.state)                              # 실행 전에 '봤음'부터 저장 → 중간에 꺼져도 같은 명령을 두 번 실행하지 않음
            try:
                status, msg = self.run_command(c)
            except Exception as e:
                status, msg = "failed", f"실행 중 오류: {type(e).__name__}: {str(e)[:100]}"
            typ, arg = str(c.get("type") or ""), str(c.get("arg") or "")
            rec = {"id": cid, "type": typ, "arg": arg, "status": status, "msg": msg,
                   "at": int(self._num(c.get("at"))), "doneAt": int(time.time() * 1000)}
            self.state["cmd"] = rec
            cl = self.state.setdefault("cmdLog", [])
            cl.append(rec)
            del cl[:-12]
            log(f"[대응 명령] {CMD_NAMES.get(typ, typ or '?')}{(' ' + arg) if arg else ''} → {msg}")
        save_state(self.state)
        self.upload(force=True)

    @staticmethod
    def _num(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    def run_command(self, c):
        typ, arg = str(c.get("type") or ""), str(c.get("arg") or "").strip()
        if typ not in CMD_NAMES:
            return "rejected", "모르는 명령이라 실행하지 않음"
        age = self.server_now() - self._num(c.get("at")) / 1000
        if age > CMD_MAX_AGE_SEC:
            return "expired", f"누른 지 {CMD_MAX_AGE_SEC // 60}분이 지나 실행하지 않음 · 필요하면 다시 눌러 주세요"
        g, now = self.state["guard"], time.time()
        if typ == "pause":
            g.update({"paused": True, "pausedAt": int(now * 1000)})
            return "done", "새 실주문 멈춤 · 들고 있는 포지션은 익절·손절·보유시간대로 계속 관리"
        if typ == "resume":
            rested = g.get("restUntil", 0) > now
            g["paused"] = False
            g.pop("pausedWhy", None)
            if rested:
                g.update({"restUntil": 0, "streak": 0, "resumedAt": int(now * 1000)})
            ll = self.live_day()
            note = (" · 연속 손실 쉼도 해제" if rested else "") \
                + (" · 보호 손절 실패 쉼은 시간이 지나야 풀림" if g.get("blockUntil", 0) > now else "") \
                + (" · 단, 손실 한도에 닿아 있어 새 실주문은 안 나감" if ll["monthPnl"] <= -self.month_loss or ll["dayPnl"] <= -self.daily_loss else "")
            return "done", "새 실주문 재개" + note
        live_syms = [s_ for s_, p in self.state["positions"].items() if p.get("live")]
        if typ == "close":
            sym = arg.upper()
            if sym not in live_syms:
                return "rejected", f"{sym or '종목'} 실보유가 봇 장부에 없음(이미 정리됐을 수 있음)"
            return self.manual_close([sym])
        if typ == "closeSide":
            if arg not in ("long", "short"):
                return "rejected", "방향(long/short)이 없어 실행하지 않음"
            syms = [s_ for s_ in live_syms if self.state["positions"][s_]["side"] == arg]
            if not syms:
                return "done", f"{'롱' if arg == 'long' else '숏'} 실보유 없음"
            return self.manual_close(syms)
        if typ == "closeAll":
            if arg == "pause":                                    # 비상 정지: 먼저 새 진입부터 막고 정리
                g.update({"paused": True, "pausedAt": int(now * 1000)})
            if not live_syms:
                return "done", "실보유 없음" + (" · 새 실주문 멈춤" if arg == "pause" else "")
            st, msg = self.manual_close(live_syms)
            return st, msg + (" · 새 실주문 멈춤(재개를 누를 때까지)" if arg == "pause" else "")
        if typ == "breakeven":
            syms = live_syms if arg in ("", "all") else [arg.upper()]
            if not [s_ for s_ in syms if s_ in live_syms]:
                return "rejected", "대상 실보유 없음"
            return self.manual_breakeven([s_ for s_ in syms if s_ in live_syms])
        return "rejected", "모르는 명령이라 실행하지 않음"

    def manual_close(self, syms):
        """사용자가 누른 정리: 실보유를 시장가(reduceOnly)로 닫고 장부에 반영.
        규칙 성적(통과·퇴출 판정)과 연속 손실 쉼에는 넣지 않음 — 규칙이 아니라 사람이 끊은 거래라서"""
        if not self.live:
            return "failed", "실계좌 연결이 꺼져 있어 정리하지 못함 → 바이낸스 앱에서 직접 정리 필요"
        try:
            px = prices(syms)
        except Exception as e:
            return "failed", f"시세 확인 실패로 정리하지 못함: {str(e)[:80]}"
        ok, fail, usdt = [], [], 0.0
        for sym in syms:
            p = self.state["positions"].get(sym)
            if not p or not p.get("live"):
                continue
            price = px.get(sym) or p["entry"]
            before = self.state["liveLedger"]["pnlUsdt"]
            try:
                self.close_live(sym, price, MANUAL_CLOSE, record=False)
            except Exception as e:
                log(f"[경고] {sym} 수동 정리 실패: {type(e).__name__}: {str(e)[:100]}")
            if sym in self.state["positions"]:
                fail.append(sym)                                  # 못 닫음 → 거래소 보호 손절·봇 규칙은 그대로 살아 있음
            else:
                ok.append(sym)
                usdt += self.state["liveLedger"]["pnlUsdt"] - before
        save_state(self.state)
        short = lambda xs: ", ".join(x.replace("USDT", "") for x in xs)
        msg = (f"{len(ok)}건 정리({short(ok)}) · 손익 {usdt:+.2f} USDT" if ok else "정리된 것 없음") \
            + (f" · 실패 {len(fail)}건({short(fail)}) → 다시 누르거나 바이낸스 앱에서 확인" if fail else "")
        return ("done" if ok and not fail else ("failed" if not ok else "partial")), msg

    def manual_breakeven(self, syms):
        """수익 중인 실보유의 손절을 본전(수수료 포함) 위로 올림 — 봇 손절가와 거래소 보호 손절 둘 다. 손절을 넓히는 일은 없음"""
        try:
            px = prices(syms)
        except Exception as e:
            return "failed", f"시세 확인 실패: {str(e)[:80]}"
        moved, skip = [], []
        for sym in syms:
            p = self.state["positions"].get(sym)
            price = px.get(sym)
            if not p or not p.get("live") or not price:
                continue
            name = sym.replace("USDT", "")
            if self.move_stop_to_even(sym, p, price):
                moved.append(name)
            else:
                skip.append(name)
        save_state(self.state)
        if not moved:
            return "rejected", f"올린 것 없음 · 순손익 +{BE_MIN_PCT:g}% 이상인 실보유만 가능 ({', '.join(skip) or '대상 없음'})"
        return "done", f"{len(moved)}건 손절을 본전 위로 올림({', '.join(moved)})" + (f" · 조건 미달 {len(skip)}건" if skip else "")

    def move_stop_to_even(self, sym, p, price):
        """한 종목 손절을 본전 위로. 올렸으면 True (순손익 BE_MIN_PCT 미만·이미 올라가 있음·거래소 손절 변경 실패면 False)"""
        long_ = p["side"] == "long"
        gross = (price / p["entry"] - 1) if long_ else (p["entry"] / price - 1)
        if (gross - 2 * FEE) * 100 < BE_MIN_PCT:
            return False
        lock = 2 * FEE + BE_LOCK_PCT / 100
        new_sl = p["entry"] * (1 + lock) if long_ else p["entry"] * (1 - lock)
        if not (new_sl > p["sl"] if long_ else new_sl < p["sl"]):
            return False
        old = p["sl"]
        p["sl"], p["beMoved"] = new_sl, True
        p.setdefault("slOrig", old)
        if self.live and p.get("stopId"):                        # 거래소 보호 손절도 새 손절 기준으로 다시 걺
            self.live.cancel_stops(sym)
            if not self.arm_stop(sym, p):
                p["sl"] = old                                     # 못 걸면 원래 손절로 되돌리고 다시 걺
                p.pop("beMoved", None)
                self.arm_stop(sym, p)
                return False
        log(f"[돈 지키기] {sym} 손절을 본전 위로 올림 {old:.6g} → {new_sl:.6g} (걸려도 수수료 빼고 +{BE_LOCK_PCT:g}%)")
        return True

    # ---------- 승인·요청 연결 (운영자 PC만 · 업비트 봇이 하던 일을 11-23부터 엔진이 맡음) ----------
    def bridge_on(self):
        return self.cfg.get("ROLE", "owner") == "owner"

    def bridge_init(self):
        """처음 한 번: 업비트 봇 장부(bot_state.json)에 있던 승인·요청 기록과 '이미 본 것' 목록을 넘겨받음(읽기만)"""
        st = self.state
        if st.get("bridgeInit"):
            return
        src = {}
        try:
            with open(os.path.join(BASE_DIR, "bot_state.json"), encoding="utf-8") as f:
                src = json.load(f)
        except Exception:
            pass
        st["aiDecisions"] = dict(src.get("aiDecisions") or {})
        st["userRequests"] = list(src.get("userRequests") or [])[-40:]
        st["inboxSeen"] = [str(x) for x in (src.get("inboxSeen") or [])][-300:]
        st["sugSeen"] = [str(x) for x in (src.get("sugSeen") or [])][-500:]
        st["bridgeInit"] = int(time.time() * 1000)
        st["bridgeFresh"] = not src.get("inboxSeen")             # 넘겨받은 목록이 없으면 첫 확인 때 오래된 항목은 '이미 처리됨'으로 둠
        save_state(st)
        log(f"[연결] 승인·요청 확인을 바이낸스 엔진이 맡음 · 넘겨받은 기록: 승인 {len(st['aiDecisions'])}건 · 요청 {len(st['userRequests'])}건")

    def bridge_poll(self):
        """대시보드 승인함·요청함(1분마다)과 친구 제안함(30분마다) 확인 → 장부(aiDecisions·userRequests)에 기록.
        AI 점검이 보고서 파일에서 읽어 PR 병합·답변에 씀. 실패해도 매매에는 영향 없음"""
        if not self.bridge_on():
            return
        now = time.time()
        if now < getattr(self, "_bridge_backoff", 0):
            return
        self.bridge_init()
        st, changed = self.state, False
        try:
            if now - getattr(self, "_inbox_at", 0) >= BRIDGE_INBOX_SEC:
                self._inbox_at = now
                changed |= self.bridge_inbox(self.cloud.inbox_items())
            if now - getattr(self, "_sug_at", 0) >= BRIDGE_SUG_SEC:
                self._sug_at = now
                try:
                    changed |= self.bridge_suggestions(self.cloud.suggestions())
                except Exception as e:
                    if "429" in str(e):
                        raise
        except Exception as e:
            if "429" in str(e):
                self._bridge_backoff = now + DASH_READ_BACKOFF_SEC
                log(f"[경고] 웹페이지 읽기 한도 초과(429) → 승인·요청 확인을 {DASH_READ_BACKOFF_SEC // 60}분 쉼 (매매는 계속)")
            elif not getattr(self, "_bridge_warned", False):
                self._bridge_warned = True
                log(f"[경고] 승인·요청함 확인 실패 (매매는 계속): {str(e)[:120]}")
            return
        self._bridge_warned = False
        if changed:
            save_state(st)
            self.upload(force=True)

    def bridge_inbox(self, items):
        st = self.state
        seen, reqs, dec = st.setdefault("inboxSeen", []), st.setdefault("userRequests", []), st.setdefault("aiDecisions", {})
        changed = False
        fresh = st.pop("bridgeFresh", False)
        for iid, it in sorted(items.items(), key=lambda x: self._num(x[1].get("at"))):
            if iid in seen:
                continue
            seen.append(iid)
            changed = True
            at = int(self._num(it.get("at")) or time.time() * 1000)
            if fresh and time.time() * 1000 - at > 6 * 3600 * 1000:
                continue                                          # 넘겨받은 목록 없이 처음 볼 때: 6시간 넘은 항목은 예전에 처리된 것으로 봄
            kind = it.get("kind")
            if kind == "request":
                rid = "req-" + iid[-12:]
                if not any(r.get("id") == rid for r in reqs):
                    reqs.append({"id": rid, "text": str(it.get("text", ""))[:600], "at": at})
                    log(f"[연결] 요청 접수: {str(it.get('text', ''))[:60]} → 다음 AI 점검에서 검토")
            elif kind in ("approve", "reject") and str(it.get("target") or "").startswith("ai-"):
                dec[str(it["target"])] = {"decision": kind, "at": at}
                log(f"[연결] 개선안 {it['target']} {'승인' if kind == 'approve' else '거절'} 기록 → 다음 AI 점검 때 반영")
        if changed:
            del seen[:-300]
            del reqs[:-40]
        return changed

    def bridge_suggestions(self, items):
        st = self.state
        seen, reqs = st.setdefault("sugSeen", []), st.setdefault("userRequests", [])
        new = 0
        for it in sorted(items, key=lambda x: self._num(x.get("at"))):
            sid = str(it.get("_id") or "")
            if not sid or sid in seen:
                continue
            seen.append(sid)
            text, who = str(it.get("text", ""))[:600], str(it.get("nick") or "친구")[:20]
            rid = "sug-" + sid[-16:]
            if not any(r.get("id") == rid for r in reqs):
                reqs.append({"id": rid, "text": text, "at": int(self._num(it.get("at")) or time.time() * 1000),
                             "from": who, "friend": True})
                new += 1
                log(f"[연결] 친구 제안 접수({who}): {text[:60]} → 다음 AI 점검에서 검토")
        if new or len(seen) > 500:
            del seen[:-500]
            del reqs[:-40]
        return bool(new)

    def check_exchange(self, force=False):
        """실보유가 거래소에서 이미 정리됐는지(보호 손절 체결·직접 정리) 1분마다 확인. 두 번 연속 없을 때만 정리로 봄"""
        live_pos = {s: p for s, p in self.state["positions"].items() if p.get("live")}
        if not self.live or not live_pos or (not force and time.time() - self._last_exchange_check < EXCHANGE_CHECK_SEC):
            return
        self._last_exchange_check = time.time()
        try:
            ex = self.live.positions()
        except Exception as e:
            log(f"[경고] 거래소 포지션 확인 실패(다음에 다시): {str(e)[:120]}")
            return
        for sym, p in live_pos.items():
            if sym in ex:
                p.pop("missing", None)
                continue
            p["missing"] = p.get("missing", 0) + 1
            if p["missing"] < 2:
                continue
            exit_px, why = self.exchange_exit_px(sym, p)
            log(f"[돈 지키기] {sym} 실보유가 거래소에서 정리됨(보호 손절 체결 또는 직접 정리) → "
                + ("실제 체결가" if why == "실제 체결가" else "손절가") + f" 기준으로 장부 반영 ({exit_px:.6g})")
            self.live.cancel_stops(sym)
            self.book_live(sym, p, exit_px, f"거래소 보호 손절({why})")
        save_state(self.state)

    def exchange_exit_px(self, sym, p):
        """거래소에서 이미 닫힌 실보유의 청산가: 실제 체결 내역을 먼저 보고, 못 찾으면 예전처럼 거래소 보호 손절가로 추정.
        조회 실패해도 장부 반영은 그대로 진행(손절가 추정)"""
        est = p.get("stopPx") or p["sl"]
        try:
            real = self.live.close_fill(sym, p["side"] == "long", p.get("at"), float(p.get("qty") or 0))
            if real and real > 0:
                return real, "실제 체결가"
        except Exception as e:
            log(f"[안내] {sym} 실제 청산 체결가 조회 실패 → 손절가로 추정 반영: {str(e)[:120]}")
        return est, "추정가"

    def reconcile(self):
        """시작할 때: 장부의 실보유와 거래소 실제 포지션 맞춰 보기 (모르는 포지션은 건드리지 않음) + 보호 손절 확인"""
        if not self.live:
            return
        try:
            self.live.sync()
            self.live.load_filters()
            ex = self.live.positions()
        except Exception as e:
            log(f"[경고] 바이낸스 실계좌 확인 실패: {e} — 키·IP·선물 허용 확인 필요. 실주문은 계속 시도하지 않고 모의로 처리")
            self.live = None
            return
        for sym, p in list(self.state["positions"].items()):
            if p.get("live") and sym not in ex:
                log(f"[경고] {sym} 실보유가 거래소에 없음(꺼져 있는 동안 보호 손절 체결 또는 직접 정리) → 손절가 기준으로 장부 반영")
                self.live.cancel_stops(sym)
                exit_px, why = self.exchange_exit_px(sym, p)
                self.book_live(sym, p, exit_px, f"꺼져 있는 동안 정리됨({why})")
            elif p.get("live") and not p.get("stopId"):
                self.arm_stop(sym, p)                           # 이번 버전 전에 들어간 실보유에도 보호 손절을 걸어 둠
        mine = {s for s, p in self.state["positions"].items() if p.get("live")}
        foreign = []
        for sym, amt in ex.items():
            if sym not in mine:
                log(f"[안내] 봇이 열지 않은 포지션 {sym} {amt} — 봇은 건드리지 않음")
                foreign.append({"symbol": sym, "amt": amt})
        # 대시보드 경고용(표시만): 봇이 관리하지 않는 실포지션 — 손절·하루 손실 한도 밖에 있음
        self.state["foreign"] = {"at": int(time.time() * 1000), "list": foreign}
        save_state(self.state)
        basis = {"side": f"통과 규칙 + 방향별 모의 {SIDE_GATE_MIN_N}회·거래당 +{SIDE_GATE_MIN_AVG:.2f}% 이상인 쪽",
                 "all": "롱·숏 모두 (퇴출·평균 마이너스 규칙 제외)"}.get(self.live_basis, "통과 규칙만")
        basis += " · 업비트 봇과 별개 운용"
        if not self.live_on():
            n = sum(1 for p in self.state["positions"].values() if p.get("live"))
            log(f"바이낸스 실계좌 연결됨 · 설정이 모의라 새 실주문은 안 함 · 남은 실보유 {n}개만 평소대로 정리(거래소 보호 손절 유지)")
            return
        log(f"바이낸스 실계좌 연결됨 · 실주문 켜짐({basis}) · 기본 {self.order_usdt:.0f} USDT(확률·판 크기로 "
            f"{SIZE_MIN_X * 0.5:g}~{SIZE_MAX_X:g}배) · 하루 손실 한도 {self.daily_loss:.0f} · 월 {self.month_loss:.0f} USDT · "
            f"동시 실보유 최대 {self.max_live} · 거래소 보호 손절 켜짐")

    def open_paper(self, sym, strat, px):
        side, sp = strat["side"], strat["spec"]
        fill = px * (1 + SLIP) if side == "long" else px * (1 - SLIP)
        tp_pct, sl_pct = sp.get("tp", 0.5), sp["sl"]
        # 순익 기준 목표 → 가격 움직임 기준으로 환산 (왕복 수수료·밀림 포함)
        cost = 2 * (FEE + SLIP) * 100
        move_tp, move_sl = tp_pct + cost, sl_pct
        if side == "long":
            tp, sl = fill * (1 + move_tp / 100), fill * (1 + move_sl / 100)
        else:
            tp, sl = fill * (1 - move_tp / 100), fill * (1 - move_sl / 100)
        self.state["positions"][sym] = {"side": side, "entry": fill, "tp": tp, "sl": sl, "usdt": PAPER_USDT,
                                        "at": int(time.time() * 1000), "deadline": int(time.time()) + sp["hold"] * TF * 60,
                                        "rid": strat["rid"], "desc": strat["desc"], "maxFav": 0.0}
        log(f"[모의 진입] {sym} {'롱' if side == 'long' else '숏'} {PAPER_USDT:.0f} USDT @ {fill:.6g} · "
            f"익절 {tp:.6g} · 손절 {sl:.6g} · {strat['desc']}")

    def manage(self):
        pos = self.state["positions"]
        if not pos:
            return
        px = prices(list(pos.keys()))
        for sym, p in list(pos.items()):
            price = px.get(sym)
            if not price or sym not in pos:                  # 같은 순회 중 거래소 확인으로 이미 장부 반영된 종목은 건너뜀
                continue
            long_ = p["side"] == "long"
            fav = (price / p["entry"] - 1) * 100 * (1 if long_ else -1)
            p["maxFav"] = max(p.get("maxFav", 0.0), fav)
            self.giveback_watch(sym, p, price, fav)
            self.deepcut_watch(sym, p, price)
            hit_tp = price >= p["tp"] if long_ else price <= p["tp"]
            hit_sl = price <= p["sl"] if long_ else price >= p["sl"]
            reason = "익절" if hit_tp else ("손절" if hit_sl else ("보유시간 초과" if time.time() >= p["deadline"] else None))
            if reason == "손절" and p.get("ai") and fav > 0:
                reason = "수익 지킴"                              # AI가 손절가를 이익 쪽으로 당겨 둔 자리에서 끝남
            if reason == "손절" and p.get("beMoved"):
                reason = "본전 정리"                              # 본전 위로 올린 손절에 걸림 — 손절 관찰(넘침·재진입)에 섞이지 않게 따로 부름
            if not reason and DEEP_CUT_LIVE and p.get("live") and not p.get("ai") and not p.get("slow") and p.get("dcPct") is not None:
                # 설정 BINANCE_DEEP_CUT=on: 손절폭 4%↑ 실주문이 순손익 -2.5% 이하로 빠지면 끝까지 기다리지 않고 정리
                # (사유에 '손절'을 넣지 않음 → 손절 넘침·재진입 관찰에 섞이지 않게)
                reason = "깊은 손실 조기 정리"
            if reason:
                if p.get("live"):
                    if self.live:
                        self.close_live(sym, price, reason)
                    else:
                        log(f"[경고] {sym} 실보유 청산 시점이지만 실계좌 연결이 꺼져 있음 → 바이낸스 앱에서 직접 정리 필요")
                else:
                    self.close_paper(sym, price, reason)
        save_state(self.state)

    def close_paper(self, sym, price, reason):
        p = self.state["positions"].pop(sym)
        long_ = p["side"] == "long"
        exit_px = price * (1 - SLIP) if long_ else price * (1 + SLIP)
        gross = (exit_px / p["entry"] - 1) if long_ else (p["entry"] / exit_px - 1)
        pct = (gross - 2 * FEE) * 100
        usdt = p["usdt"] * pct / 100
        lg = self.state["ledger"]
        lg["trades"] += 1
        lg["wins"] += 1 if pct > 0 else 0
        lg["pnlUsdt"] = round(lg["pnlUsdt"] + usdt, 4)
        lg["sumPct"] = round(lg["sumPct"] + pct, 4)
        lg[p["side"]]["n"] += 1
        lg[p["side"]]["sumPct"] = round(lg[p["side"]]["sumPct"] + pct, 4)
        self.rule_record(p["rid"], pct)
        self.regime_record("paper", p, pct)
        self.funding_record("paper", p, pct)
        self.giveback_record("paper", sym, p, pct)
        self.deepcut_record("paper", sym, p, pct)
        self.side_weak_record("paper", p, pct)
        self.event_record("paper", p, pct)
        self.reentry_record("paper", sym, p, pct, reason)
        self.crowd_record("paper", p, pct)
        self.btcflow_record("paper", p, pct)
        self.coinrun_record("paper", p, pct)
        self.slipsym_record("paper", p, pct)
        self.asym_record("paper", p, pct)
        self.skip_record(p, pct)
        if reason == "익절":
            self.tp_run_start("paper", sym, p, price)
        tl = self.state["tradeLog"]
        tl.append({"t": datetime.now(KST).strftime("%m-%d %H:%M"), "symbol": sym, "side": p["side"], "pct": round(pct, 3),
                   "usdt": round(usdt, 3), "exit": reason, "desc": p["desc"], "regime": p.get("regime"),
                   "heldMin": round((time.time() * 1000 - p["at"]) / 60000), "maxFav": round(p.get("maxFav", 0), 2),
                   "fund": round(p.get("fundPct", 0.0), 4)})
        del tl[:-100]
        log(f"[모의 청산] {sym} {'롱' if long_ else '숏'} {pct:+.2f}% ({usdt:+.2f} USDT, {reason}) · "
            f"누적 {lg['trades']}회 거래당 {lg['sumPct'] / lg['trades']:+.3f}%")
        self.ledger_trade(sym, p, exit_px, pct, usdt, reason, False)     # 기록 전용: 거래 장부

    def rule_record(self, rid, pct, kind="paper"):
        rb = self.state["ruleBook"].get(rid)
        if not rb:
            return
        # 통과 '이후' 성적(관찰 전용): 이 거래 직전 규칙 상태(통과/검증 중)별로 실주문·모의를 따로 쌓음 — 매매에는 안 씀
        st0 = "proven" if rb.get("status") == "proven" else ("testing" if rb.get("status") == "testing" else None)
        if st0:
            pa = self.state.setdefault("passAfter", {})
            c = pa.setdefault(f"{kind}:{st0}", {"n": 0, "wins": 0, "sumPct": 0.0})
            c["n"] += 1
            c["wins"] += 1 if pct > 0 else 0
            c["sumPct"] = round(c["sumPct"] + pct, 4)
        rb["n"] += 1
        rb["wins"] += 1 if pct > 0 else 0
        rb["sumPct"] = round(rb["sumPct"] + pct, 4)
        rb["sumSq"] = round(rb.get("sumSq", 0.0) + pct * pct, 4)
        rb["sqN"] = rb.get("sqN", 0) + 1
        self.evo_record(rb, pct)
        n, avg = rb["n"], rb["sumPct"] / rb["n"]
        if n == RULE_EVAL or n in (10, 20, 40):
            rb["status"] = "proven" if avg >= RULE_PROMOTE_MIN_AVG else ("retired" if avg <= 0 else "testing")
            self.trial_note(f"judge{n}:{rb['status']}")              # 기록 전용: 시험한 규칙 수 장부
            log(f"[규칙 판정] {rb['symbol']} {rb['desc']} 모의 {n}회 거래당 {avg:+.2f}% → "
                + {"proven": "통과(2단계 실주문 후보)", "retired": "퇴출", "testing": "검증 계속"}[rb["status"]])
            if rb["status"] == "retired":
                self.state["strategies"].pop(rb["symbol"], None)
        self.refresh_pool()

    # --- 거래 장부·채점 기록 (기록 전용: 주문·규칙 판정·실주문 판단에는 전혀 안 씀) ---
    def note_skip(self, what, e):
        """기록 기능이 실패해도 매매는 그대로 — 같은 안내는 1시간에 한 번만 남김"""
        try:
            seen = self.__dict__.setdefault("_note_at", {})
            if time.time() - seen.get(what, 0) >= 3600:
                seen[what] = time.time()
                log(f"[안내] {what} 기록 건너뜀(매매엔 영향 없음): {str(e)[:120]}")
        except Exception:
            pass

    def trial_note(self, key, n=1):
        """시험한 규칙 수 장부: 백테스트로 따져 본 후보 수·채택 수·판정 결과를 누적.
        많이 시험할수록 우연히 좋아 보이는 규칙이 늘어나므로, 통과 기준을 볼 때 이 숫자를 함께 봄"""
        try:
            tb = self.state.setdefault("trialBook", {"since": int(time.time() * 1000)})
            tb[key] = tb.get(key, 0) + n
        except Exception:
            pass

    @staticmethod
    def score_zero():
        return {"n": 0, "wins": 0, "pnl": 0.0, "nMkt": 0, "pnlMkt": 0.0, "mktBtc": 0.0, "mktIdx": 0.0, "fee": 0.0, "fund": 0.0}

    def score_book(self):
        sc = self.state.setdefault("score", {})
        sc.setdefault("since", int(time.time() * 1000))
        sc.setdefault("day", cb.today_key())
        for part in ("total", "today"):
            d = sc.setdefault(part, {})
            for kind in ("live", "paper"):
                z = self.score_zero()
                z.update(d.get(kind) or {})
                d[kind] = z
        return sc

    def mkt_now(self):
        """(BTC 가격, 거래 대상 평균 지수) — 최근 값이 없거나 오래됐으면 (None, None)"""
        m = self.state.get("mkt") or {}
        if not m.get("at") or time.time() * 1000 - m["at"] > MKT_STALE_SEC * 1000:
            return None, None
        return m.get("btc"), m.get("idx")

    def mkt_tick(self):
        """1분마다 BTC 가격과 '거래 대상 평균 지수'를 갱신. 평균 지수 = 지금 거래 대상 종목들의 직전 대비 평균 등락을
        이어 붙인 값(시작 100). 거래 한 건의 손익에서 '시장이 움직인 몫'을 떼어 보려고 진입·청산 때 이 값을 장부에 적음"""
        now = time.time()
        if now - getattr(self, "_mkt_at", 0) < MKT_TICK_SEC:
            return
        self._mkt_at = now
        px = {}
        for d in get("/fapi/v1/ticker/price"):
            try:
                px[d["symbol"]] = float(d["price"])
            except (KeyError, TypeError, ValueError):
                continue
        m = self.state.setdefault("mkt", {"idx": 100.0, "btc": None, "at": 0, "px": {}})
        uni = [s for s in self.state.get("strategies", {}) if px.get(s)]
        prev = m.get("px") or {}
        rets = [px[s] / prev[s] - 1 for s in uni if prev.get(s)]
        if len(rets) >= MKT_MIN_SYMS:
            m["idx"] = round(float(m.get("idx") or 100.0) * (1 + sum(rets) / len(rets)), 6)
        m["px"] = {s: px[s] for s in uni}
        m["n"] = len(rets)
        if px.get("BTCUSDT"):
            m["btc"] = px["BTCUSDT"]
        m["at"] = int(now * 1000)
        sc = self.score_book()
        if sc.get("btc0") is None and m.get("btc"):
            sc["btc0"], sc["idx0"] = m["btc"], m["idx"]
        nl = sum(1 for p in self.state["positions"].values() if p.get("live") and p["side"] == "long")
        ns = sum(1 for p in self.state["positions"].values() if p.get("live") and p["side"] == "short")
        net = sum((1 if p["side"] == "long" else -1) * float(p.get("usdt") or 0)
                  for p in self.state["positions"].values() if p.get("live"))
        sc["peakSame"] = max(sc.get("peakSame", 0), nl, ns)
        if abs(net) > abs(sc.get("peakNet", 0.0)):
            sc["peakNet"] = round(net, 2)
        self.day_roll()

    def mkt_mark(self, sym):
        """진입 때의 BTC 가격·평균 지수를 포지션에 적어 둠"""
        try:
            p = self.state["positions"].get(sym)
            if p is None or "mktIn" in p:
                return
            p["btcIn"], p["mktIn"] = self.mkt_now()
        except Exception as e:
            self.note_skip("시장 지표 표시", e)

    def day_roll(self):
        """거래일(09시 기준)이 바뀌면 지난 하루를 하루 장부(binance_days_연도.jsonl)에 한 줄로 적고 오늘 칸을 비움"""
        sc = self.score_book()
        today = cb.today_key()
        if sc["day"] == today:
            return
        btc, idx = self.mkt_now()
        ex = getattr(self, "_exsnap", None) or {}
        eq = round((ex.get("balance") or 0) + (ex.get("upnl") or 0), 3) if ex.get("balance") is not None else None
        sk = self.state.get("liveSkip") or {}
        chg = lambda a, b: round((b / a - 1) * 100, 3) if a and b else None
        row = {"v": 1, "day": sc["day"], "live": sc["today"]["live"], "paper": sc["today"]["paper"],
               "btc0": sc.get("btc0"), "btc1": btc, "btcChgPct": chg(sc.get("btc0"), btc),
               "idx0": sc.get("idx0"), "idx1": idx, "idxChgPct": chg(sc.get("idx0"), idx),
               "equity": eq, "peakSame": sc.get("peakSame", 0), "peakNet": sc.get("peakNet", 0.0),
               "skip": sk.get("counts") if sk.get("day") == sc["day"] else {},
               "trial": {k: v for k, v in (self.state.get("trialBook") or {}).items()},
               "liveTotal": {"trades": self.state["liveLedger"].get("trades"), "pnlUsdt": self.state["liveLedger"].get("pnlUsdt")},
               "at": int(time.time() * 1000)}
        ledger_append(f"binance_days_{sc['day'][:4]}.jsonl", row)
        sc["day"] = today
        sc["today"] = {"live": self.score_zero(), "paper": self.score_zero()}
        sc["btc0"], sc["idx0"] = btc, idx
        sc["peakSame"], sc["peakNet"] = 0, 0.0

    def ledger_trade(self, sym, p, exit_px, pct, usdt, reason, live):
        """청산된 거래 한 건을 거래 장부(binance_trades_연-월.jsonl)에 한 줄로 적고, 시장 몫을 뺀 손익을 누적.
        시장 몫 = 방향(롱 +1, 숏 -1) × 금액 × 보유 구간의 시장 수익률(BTC 기준·평균 지수 기준 둘 다)"""
        try:
            now_ms = int(time.time() * 1000)
            d = 1 if p["side"] == "long" else -1
            size = float(p.get("usdt") or 0)
            btc1, idx1 = self.mkt_now()
            share = lambda a, b: round(d * size * (b / a - 1), 4) if a and b else None
            mb, mi = share(p.get("btcIn"), btc1), share(p.get("mktIn"), idx1)
            fee = round(2 * FEE * size, 4)
            fund = round(size * float(p.get("fundPct") or 0.0) / 100, 4)
            rb = self.state["ruleBook"].get(p.get("rid")) or {}
            kst = lambda ms: datetime.fromtimestamp(ms / 1000, KST).strftime("%Y-%m-%d %H:%M:%S")
            row = {"v": 1, "id": f"{sym}-{p.get('at')}", "live": bool(live), "symbol": sym, "side": p["side"],
                   "day": cb.today_key(), "openAt": p.get("at"), "closeAt": now_ms,
                   "openKst": kst(p["at"]) if p.get("at") else None, "closeKst": kst(now_ms),
                   "usdt": round(size, 4), "qty": p.get("qty"), "entry": p.get("entry"), "exit": exit_px,
                   "pct": round(pct, 4), "pnl": round(usdt, 4), "fee": fee, "fundPct": round(float(p.get("fundPct") or 0.0), 4),
                   "fund": fund, "reason": reason, "rid": p.get("rid"), "desc": p.get("desc"), "p": p.get("p"),
                   "ruleStatus": rb.get("status"), "ruleN": rb.get("n"), "origin": rb.get("origin"), "gen": rb.get("gen"),
                   "regime": p.get("regime"), "regimeOut": getattr(self, "_regime", None), "skipWhy": p.get("skipWhy"),
                   "sigPx": p.get("sigPx"), "exitSigPx": p.get("exitSigPx"), "stopPx": p.get("stopPx"),
                   "maxFav": round(float(p.get("maxFav") or 0.0), 3),
                   "heldMin": round((now_ms - p["at"]) / 60000) if p.get("at") else None,
                   "btcIn": p.get("btcIn"), "btcOut": btc1, "mktIn": p.get("mktIn"), "mktOut": idx1,
                   "mktBtc": mb, "mktIdx": mi}
            sc = self.score_book()
            for part in ("total", "today"):
                z = sc[part]["live" if live else "paper"]
                z["n"] += 1
                z["wins"] += 1 if pct > 0 else 0
                z["pnl"] = round(z["pnl"] + usdt, 4)
                z["fee"] = round(z["fee"] + fee, 4)
                z["fund"] = round(z["fund"] + fund, 4)
                if mb is not None and mi is not None:
                    z["nMkt"] += 1
                    z["pnlMkt"] = round(z["pnlMkt"] + usdt, 4)
                    z["mktBtc"] = round(z["mktBtc"] + mb, 4)
                    z["mktIdx"] = round(z["mktIdx"] + mi, 4)
            ledger_append(f"binance_trades_{datetime.fromtimestamp(now_ms / 1000, KST).strftime('%Y-%m')}.jsonl", row)
        except Exception as e:
            self.note_skip("거래 장부", e)

    def income_day(self, day):
        """거래일 하루(09시~다음 날 09시) 동안 바이낸스가 실제로 매긴 내역을 종류별로 합침 (읽기 전용 조회)"""
        start = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=KST).timestamp() * 1000) + 9 * 3600 * 1000
        end = start + 86400 * 1000 - 1
        sums, seen, cur, full = {}, set(), start, False
        for _ in range(10):
            rows = self.live.call("GET", "/fapi/v1/income", {"startTime": cur, "endTime": end, "limit": 1000})
            if not isinstance(rows, list):
                break
            for r in rows:
                k = (r.get("tranId"), r.get("incomeType"), r.get("symbol"), r.get("income"), r.get("time"))
                if k in seen:
                    continue
                seen.add(k)
                name = str(r.get("incomeType") or "OTHER")
                if (r.get("asset") or "USDT") != "USDT":
                    name += ":" + str(r.get("asset"))
                sums[name] = sums.get(name, 0.0) + float(r.get("income") or 0)
            if len(rows) < 1000:
                break
            nxt = max(int(r.get("time") or 0) for r in rows)
            if nxt <= cur:
                full = True                                   # 같은 시각에 1000건이 넘음 — 더 못 넘김(합계가 모자랄 수 있음)
                break
            cur = nxt
        else:
            full = True
        return {"v": 1, "day": day, "rows": len(seen), "sum": {k: round(v, 6) for k, v in sorted(sums.items())},
                "partial": full, "at": int(time.time() * 1000)}

    def income_tick(self):
        """끝난 거래일마다 실제 실현손익·수수료·펀딩비·입출금 합계를 받아 수입 장부(binance_income_연도.jsonl)에 적음.
        엔진 장부의 손익(수수료는 계산값, 펀딩비는 넣지 않음)과 실제 자산 변화가 얼마나 다른지 맞춰 보는 용도"""
        if not self.live or not cb.REPORT_DIR:
            return
        now = time.time()
        if now < getattr(self, "_income_next", 0):
            return
        self._income_next = now + INCOME_FAIL_SEC             # 아래에서 실패하면 이만큼 쉼
        inc = self.state.setdefault("income", {})
        today = datetime.strptime(cb.today_key(), "%Y-%m-%d")
        day = (datetime.strptime(inc["lastDay"], "%Y-%m-%d") + timedelta(days=1)) if inc.get("lastDay") \
            else today - timedelta(days=INCOME_BACKFILL_DAYS)
        done = 0
        while day < today and done < INCOME_DAYS_PER_TICK:
            key = day.strftime("%Y-%m-%d")
            ledger_append(f"binance_income_{key[:4]}.jsonl", self.income_day(key))
            inc["lastDay"] = key
            done += 1
            day += timedelta(days=1)
        self._income_next = now + (INCOME_TICK_SEC if day < today else INCOME_IDLE_SEC)
        if done:
            save_state(self.state)

    # --- 대시보드·보고서 ---
    # ---------------- AI 판단 거래 (설정 BINANCE_AI_MODE=on + bot_config.env 의 ANTHROPIC_API_KEY 가 있을 때만) ----------------
    # 종목·방향·금액·청산을 AI가 정함. 규칙 엔진의 1회 금액·칸 수·익절·손절·손실 한도는 AI 주문에 적용하지 않음.
    # 기계가 지키는 것은 위험 대비뿐: ① 24시간 총자산 낙폭 차단 ② 종목별 거래소 보호 손절 ③ 레버리지 1배(코드 고정)
    # ---------------- 느린 추세 방식 ----------------
    def slow_mode(self):
        """설정이 켜져 있는가(AI 판단 방식이 실제로 도는 중이면 AI가 우선)"""
        return bool(SLOW_MODE and not self.ai_on())

    def slow_on(self):
        """실제 주문까지 하는가(거래 방식이 '실제 주문'일 때만). 모의일 때는 계획만 계산해 기록"""
        return bool(self.slow_mode() and self.live_on())

    def slow_warn(self, what, e=None):
        k = getattr(self, "_slow_warned", {})
        if time.time() - k.get(what, 0) >= 600:
            k[what] = time.time()
            self._slow_warned = k
            log(f"[느린 추세] {what}" + (f": {str(e)[:140]}" if e is not None else ""))
        self.state.setdefault("slow", {})["err"] = {"at": int(time.time() * 1000), "what": what, "msg": str(e)[:140] if e is not None else ""}

    def slow_plan(self, now):
        """종목마다 일봉을 읽어 점수·지금 단계·새 단계를 계산. 주문은 하지 않음"""
        day0 = int(now // 86400) * 86400 * 1000              # 오늘 UTC 00:00 — 이 뒤에 시작한 봉은 아직 진행 중
        pos, items = self.state["positions"], []
        for sym in SLOW_SYMS:
            it = {"symbol": sym, "cur": 0.0, "new": 0.0}
            items.append(it)
            p = pos.get(sym)
            if p and p.get("live") and not p.get("slow"):
                it["skip"] = "다른 방식의 실보유가 있음"     # AI·규칙이 열어 둔 포지션은 건드리지 않고 그 종목은 이번에 쉼
                continue
            cur = float(p.get("slowLv", 0.0)) if (p and p.get("slow")) else 0.0
            it["cur"] = it["new"] = cur
            if sym.replace("1000", "").replace("USDT", "") in cb.PROTECTED_COINS or sym in EXCLUDE:
                it["skip"] = "보호·제외 종목"
                continue
            try:
                k = get("/fapi/v1/klines", {"symbol": sym, "interval": "1d", "limit": 100})
                done = [x for x in k if int(x[0]) < day0]
                if not done or int(done[-1][0]) != day0 - 86400000:
                    it["skip"] = "어제 일봉이 아직 없음"
                    continue
                sc = slow_score([float(x[4]) for x in done])
            except Exception as e:
                it["skip"] = f"시세 읽기 실패: {str(e)[:60]}"
                continue
            if sc is None:
                it["skip"] = "일봉이 모자람"
                continue
            it.update({"score": round(sc[0], 4), "sc": round(sc[1], 4), "close": float(done[-1][4]), "new": slow_level(sc[0], cur)})
            time.sleep(0.03)
        return items

    def slow_open(self, sym, side, usdt, px, level, score):
        """느린 추세 진입: 시장가 + 거래소 비상 손절(-SLOW_STOP_PCT% 바깥). 익절·시간 제한 없음 — 단계가 바뀔 때만 정리"""
        long_ = side == "long"
        if not self.live.filters:
            self.live.sync()
            self.live.load_filters()
        qty, need = self.live.qty_for(sym, usdt, px)
        if not qty:
            return 0.0, f"최소 주문 {need:.0f} USDT 미달" if need else "수량 계산 실패"
        cur = self.state["positions"].get(sym)
        if cur and not cur.get("live"):
            self.close_paper(sym, px, "느린 추세 진입으로 모의 정리")
        self.live.prepare(sym)
        avg, filled = self.live.market(sym, "BUY" if long_ else "SELL", qty)
        if filled <= 0 or avg <= 0:
            return 0.0, "체결 확인 실패"
        sl_px = avg * (1 - SLOW_STOP_PCT / 100) if long_ else avg * (1 + SLOW_STOP_PCT / 100)
        p = {"side": side, "entry": avg, "tp": avg * 1000 if long_ else avg / 1000, "sl": sl_px, "usdt": filled * avg, "qty": filled,
             "live": True, "slow": True, "slowLv": float(level), "slowScore": round(score, 3), "at": int(time.time() * 1000),
             "deadline": int(time.time()) + 3650 * 86400, "rid": None,
             "desc": f"느린 추세 / 단계 {level:+g} / 점수 {score:+.2f} / 비상 손절 -{SLOW_STOP_PCT:g}%", "maxFav": 0.0, "sigPx": px}
        self.state["positions"][sym] = p
        save_state(self.state)
        log(f"★[실주문 진입] {sym} {'롱' if long_ else '숏'} {filled} ({filled * avg:.1f} USDT · 느린 추세 단계 {level:+g}, 점수 {score:+.2f}) @ {avg:.6g}")
        try:
            self.mkt_mark(sym)                                   # 기록 전용: 진입 때 시장 지표
        except Exception:
            pass
        if not self.arm_stop(sym, p):
            log(f"[돈 지키기] {sym} 거래소 보호 손절을 못 걸어서 바로 정리")
            self.close_live(sym, px, "보호 손절 실패로 즉시 정리", record=False)
            return 0.0, "보호 손절을 못 걸어 바로 정리함"
        return filled * avg, ""

    def slow_tick(self):
        """하루 한 번(UTC 00:10 = 한국 09:10 뒤 첫 바퀴, 켠 날은 켠 직후): 단계가 바뀐 종목만 정리 → 진입.
        거래 방식이 모의면 계획만 계산해 기록(주문 없음). 멈춤 중이면 정리만 하고, 재개되면 진입을 다시 봄"""
        if not self.slow_mode():
            return
        t, now = self.state.setdefault("slow", {}), time.time()
        if now % 86400 < SLOW_AFTER_SEC:
            return
        live = self.slow_on()
        key = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d") + ("/live" if live else "/plan")
        paused = bool(self.state["guard"].get("paused"))
        if t.get("doneKey") != key:
            t["retry"] = 0
        elif not (live and t.get("redo") and not paused and t.get("retry", 0) < SLOW_RETRY_MAX):
            return
        if now - t.get("tryAt", 0) < SLOW_RETRY_SEC and t.get("tryKey") == key:
            return
        t["tryAt"], t["tryKey"] = now, key
        eq, _avail, _ = self.ai_equity()
        if live and not eq:
            return self.slow_warn("계좌를 읽지 못해 이번 점검을 미룸(10분 뒤 다시)")
        items = self.slow_plan(now)
        n, pos, redo = len(SLOW_SYMS), self.state["positions"], False
        if live:
            syms = [it["symbol"] for it in items if it["new"] != it["cur"]]
            px = prices(syms) if syms else {}
            for it in items:                                     # 1) 정리 먼저
                sym, p = it["symbol"], pos.get(it["symbol"])
                if it["new"] == it["cur"] or not (p and p.get("slow") and p.get("live")):
                    continue
                p["slowOut"] = f"단계 {it['cur']:+g} → {it['new']:+g}"
                self.close_live(sym, px.get(sym) or p["entry"], "추세 변경", record=False)
                if sym in pos:
                    it["did"], it["new"], redo = "정리 주문 실패(다음에 다시)", it["cur"], True
                else:
                    it["did"] = "정리"
            used = sum(p.get("usdt", 0.0) for p in pos.values() if p.get("live"))
            left = max(0.0, eq * 0.97 - used)
            for it in items:                                     # 2) 진입
                sym = it["symbol"]
                if it.get("skip") or it["new"] == 0 or it["new"] == it["cur"] or sym in pos and pos[sym].get("live"):
                    continue
                usdt = eq * it["sc"] * abs(it["new"]) / n
                it["usdt"] = round(usdt, 1)
                why = ("새 진입 멈춤 중" if paused else "금액이 작음" if usdt < SLOW_MIN_USDT else "증거금 부족" if usdt > left else
                       "시세 없음" if not px.get(sym) else "")
                got = 0.0
                if not why:
                    try:
                        got, why = self.slow_open(sym, "long" if it["new"] > 0 else "short", usdt, px[sym], it["new"], it["score"])
                    except Exception as e:
                        why = f"주문 실패: {str(e)[:80]}"
                if got > 0:
                    left -= got
                    it["did"], it["usdt"] = (it.get("did", "") + " → " if it.get("did") else "") + "진입", round(got, 1)
                else:
                    it["did"] = (it.get("did", "") + " → " if it.get("did") else "") + f"진입 안 함({why})"
                    it["new"] = 0.0
                    redo = redo or paused or why.startswith(("주문 실패", "체결 확인", "시세 없음"))
        else:
            for it in items:
                if not it.get("skip") and it["new"] != 0 and eq:
                    it["usdt"] = round(eq * it["sc"] * abs(it["new"]) / n, 1)
        t["retry"] = t.get("retry", 0) + (1 if t.get("doneKey") == key else 0)
        held = [p for p in pos.values() if p.get("slow") and p.get("live")]
        summ = {"at": int(now * 1000), "live": live, "dataDay": datetime.fromtimestamp(now - 86400, timezone.utc).strftime("%Y-%m-%d"),
                "equity": round(eq, 2) if eq else None, "items": items,
                "changed": sum(1 for it in items if it.get("did")), "nLong": sum(1 for p in held if p["side"] == "long"),
                "nShort": sum(1 for p in held if p["side"] == "short"), "gross": round(sum(p.get("usdt", 0.0) for p in held), 1)}
        t.update({"doneKey": key, "redo": redo, "last": summ, "err": {}})
        lg = t.setdefault("log", [])
        lg.append({k: v for k, v in summ.items() if k != "items"} | {"did": [f"{it['symbol'].replace('USDT', '')} {it['did']}" for it in items if it.get("did")]})
        del lg[:-30]
        ledger_append(f"binance_slow_{datetime.now(KST):%Y}.jsonl", {"v": 1, "kind": "run" if live else "plan", **summ})
        want = [it for it in items if not it.get("skip") and it["new"] != 0]
        if live:
            log(f"[느린 추세] 점검: 바뀐 종목 {summ['changed']}개 · 보유 롱 {summ['nLong']}·숏 {summ['nShort']} · 합 {summ['gross']:.0f} USDT"
                + (" · 못 한 것이 있어 10분 뒤 다시 봄" if redo and not paused else ""))
        else:
            log(f"[느린 추세] 계획만 계산(거래 방식이 모의): 롱 {sum(1 for it in want if it['new'] > 0)}개 · 숏 {sum(1 for it in want if it['new'] < 0)}개 · "
                + ", ".join(f"{it['symbol'].replace('USDT', '')} {it['new']:+g}(점수 {it['score']:+.2f}, 비중 {it['sc']:.2f})" for it in want)[:900])
        save_state(self.state)

    def slow_note_close(self, sym, p, pct, usdt, reason):
        t = self.state.setdefault("slow", {})
        h = t.setdefault("hist", [])
        h.append({"t": datetime.now(KST).strftime("%m-%d %H:%M"), "symbol": sym, "side": p["side"], "usdt": round(p.get("usdt", 0), 1),
                  "pnlPct": round(pct, 2), "pnlUsdt": round(usdt, 2), "heldDays": round((time.time() * 1000 - p["at"]) / 86400000, 1),
                  "lv": p.get("slowLv"), "out": reason + (f": {p['slowOut']}" if p.get("slowOut") else "")})
        del h[:-40]
        s = t.setdefault("stat", {"n": 0, "wins": 0, "pnlUsdt": 0.0})
        s["n"] += 1
        s["wins"] += 1 if pct > 0 else 0
        s["pnlUsdt"] = round(s["pnlUsdt"] + usdt, 3)

    def slow_view(self):
        t = self.state.get("slow") or {}
        last = t.get("last") or {}
        return {"mode": bool(SLOW_MODE), "on": self.slow_on(), "symN": len(SLOW_SYMS), "stopPct": SLOW_STOP_PCT, "guardPct": AI_GUARD_PCT,
                "at": last.get("at") or 0, "live": bool(last.get("live")), "dataDay": last.get("dataDay") or "", "equity": last.get("equity"),
                "nLong": last.get("nLong", 0), "nShort": last.get("nShort", 0), "gross": last.get("gross", 0), "changed": last.get("changed", 0),
                "items": [{k: it.get(k) for k in ("symbol", "score", "sc", "cur", "new", "usdt", "did", "skip") if it.get(k) is not None}
                          for it in (last.get("items") or [])],
                "stat": t.get("stat") or {"n": 0, "wins": 0, "pnlUsdt": 0.0}, "hist": (t.get("hist") or [])[-20:], "log": (t.get("log") or [])[-10:],
                "drop24": (self.state.get("ai") or {}).get("drop24"), "err": t.get("err") or {}}

    def ai_on(self):
        return bool(AI_MODE and self.cfg.get("ANTHROPIC_API_KEY") and self.live_on())

    def ai_warn(self, what, e=None):
        """AI 쪽 문제는 10분에 한 번만 적음 (매매 반복문은 계속 돎)"""
        k = getattr(self, "_ai_warned", {})
        if time.time() - k.get(what, 0) >= 600:
            k[what] = time.time()
            self._ai_warned = k
            log(f"[AI 판단] {what}" + (f": {str(e)[:140]}" if e is not None else ""))
        self.state.setdefault("ai", {})["err"] = {"at": int(time.time() * 1000), "what": what, "msg": str(e)[:140] if e is not None else ""}

    def ai_equity(self):
        """총자산(지갑 + 평가손익). 조회가 실패했거나 5분 넘게 오래된 값이면 None"""
        ex = getattr(self, "_exsnap", None) or {}
        if ex.get("err") or ex.get("balance") is None or time.time() * 1000 - (ex.get("at") or 0) > 5 * 60 * 1000:
            return None, None, None
        return (ex.get("balance") or 0) + (ex.get("upnl") or 0), ex.get("available") or 0.0, ex.get("at")

    def ai_guard(self):
        """위험 차단: 최근 24시간 총자산 최고점에서 AI_GUARD_PCT% 넘게 줄면 실보유를 모두 정리하고 새 진입을 멈춤(대시보드 '거래 재개'를 누를 때까지).
        한 번 잘못 읽힌 값으로 발동하지 않게 서로 다른 조회 2번 연속일 때만 발동"""
        if not (self.ai_on() or self.slow_on()):
            return
        eq, _, at = self.ai_equity()
        if not eq or eq <= 0:
            return
        a = self.state.setdefault("ai", {})
        h, now = a.setdefault("eqHist", []), time.time()
        if not h or now - h[-1][0] >= 300:
            h.append([int(now), round(eq, 2)])
        while h and h[0][0] < now - 24 * 3600:
            h.pop(0)
        peak = max([x[1] for x in h] + [eq])
        drop = (eq / peak - 1) * 100
        a["drop24"], a["peak24"] = round(drop, 2), round(peak, 2)
        g = self.state["guard"]
        if drop > -AI_GUARD_PCT or g.get("paused"):
            a["guardN"] = 0
            return
        if a.get("guardSeen") != at:
            a["guardSeen"], a["guardN"] = at, a.get("guardN", 0) + 1
        if a["guardN"] < 2:
            return
        g.update({"paused": True, "pausedAt": int(now * 1000), "pausedWhy": f"24시간 총자산 {drop:.1f}% (한도 -{AI_GUARD_PCT:g}%)"})
        log(f"★[위험 차단] 24시간 총자산 {peak:.1f} → {eq:.1f} USDT ({drop:.1f}%, 한도 -{AI_GUARD_PCT:g}%) → 실보유 전부 정리하고 새 진입 멈춤 · 대시보드 '거래 재개'를 누르면 다시 시작")
        syms = [s for s, p in self.state["positions"].items() if p.get("live")]
        try:
            px = prices(syms) if syms else {}
        except Exception:
            px = {}
        for s in syms:
            p = self.state["positions"].get(s)
            if not p:
                continue
            p["aiOut"] = "위험 차단"
            try:
                self.close_live(s, px.get(s) or p["entry"], "위험 차단(24시간 손실)", record=False)
            except Exception as e:
                log(f"[경고] {s} 위험 차단 정리 실패(거래소 보호 손절은 그대로): {str(e)[:120]}")
        left = [s for s in syms if s in self.state["positions"]]
        if SLOW_MODE:
            self.state.setdefault("slow", {}).update({"redo": True, "retry": 0})   # 재개되면 느린 추세가 빈 상태에서 다시 봄
        a.update({"guardAt": int(now * 1000), "guardN": 0, "eqHist": [[int(now), round(eq, 2)]]})   # 재개 뒤에는 지금 총자산부터 다시 잼
        ev = {"at": int(now * 1000), "guard": True, "view": f"위험 차단 발동: 24시간 총자산 {peak:.1f} → {eq:.1f} USDT ({drop:.1f}%, 한도 -{AI_GUARD_PCT:g}%). 실보유를 모두 정리하고 멈춤",
              "done": [{"do": "close", "symbol": s, "why": "위험 차단"} for s in syms if s not in left], "skipped": []}
        for key, keep in (("log", 40), ("acts", 30)):
            a.setdefault(key, []).append(ev)
            del a[key][:-keep]
        ledger_append(f"binance_ai_{datetime.now(KST):%Y-%m}.jsonl",
                      {"v": 1, "at": int(now * 1000), "kind": "guard", "peak": round(peak, 2), "equity": round(eq, 2),
                       "dropPct": round(drop, 2), "limitPct": AI_GUARD_PCT, "closed": [s for s in syms if s not in left], "left": left})
        save_state(self.state)

    def ai_snapshot(self):
        """AI에게 보여 줄 재료: 시세 표(1시간봉 7일) + 계좌·보유 + 지난 AI 거래 + AI가 스스로 남긴 메모"""
        eq, avail, _ = self.ai_equity()
        if not eq:
            return None
        st = self.state
        held = {s for s, p in st["positions"].items() if p.get("live")}
        try:
            top = set(top_symbols(AI_TOP_N))                     # 보호 코인·제외 종목은 여기서 이미 빠짐
        except Exception:
            top = set(st["strategies"])
        syms = sorted(top | held | {"BTCUSDT", "ETHUSDT"})       # BTC·ETH 는 대상이 아니어도 시장 흐름을 보라고 표에 넣음
        try:
            fund = {d["symbol"]: float(d.get("lastFundingRate") or 0) * 100 for d in get("/fapi/v1/premiumIndex")}
        except Exception:
            fund = {}
        rows, px = [], {}
        for s in syms:
            try:
                k = get("/fapi/v1/klines", {"symbol": s, "interval": "1h", "limit": 169})
            except Exception:
                continue
            if len(k) < 30:
                continue
            c = [float(x[4]) for x in k]
            cur = c[-1]
            hi, lo = max(float(x[2]) for x in k[-24:]), min(float(x[3]) for x in k[-24:])
            qv = [float(x[7]) for x in k]
            day = sum(qv) / max(1.0, len(qv) / 24)
            r = lambda n: (cur / c[-1 - n] - 1) * 100 if len(c) > n else 0.0
            px[s] = cur
            h1, h4 = r(1), r(4)                                  # 1시간봉으로 세면 '이번 정시 이후'라 8분치가 1시간%로 적히기도 함 → 아래 15분봉으로 다시 셈(못 구하면 이 값)
            m15 = "-"                                            # 최근 15분봉 4개 + 지금 진행 중인 봉의 등락(%) — 짧은 흐름을 보라고
            try:
                c15 = [float(x[4]) for x in get("/fapi/v1/klines", {"symbol": s, "interval": "15m", "limit": 18})]
                if len(c15) >= 6 and all(v > 0 for v in c15):
                    m15 = "/".join(f"{(b / a - 1) * 100:+.1f}" for a, b in zip(c15[-6:-1], c15[-5:-1] + [cur]))
                    h1 = (cur / c15[-6] - 1) * 100               # 60~75분 전 대비 — 위 15분봉 5개를 이은 값과 같음
                    if len(c15) >= 18:
                        h4 = (cur / c15[-18] - 1) * 100          # 4시간~4시간 15분 전 대비
            except Exception:
                pass
            rows.append(f"{s.replace('USDT', '')},{cur:.6g},{m15},"
                        f"1h:{h1:+.1f},4h:{h4:+.1f},24h:{r(24):+.1f},7d:{(cur / c[0] - 1) * 100:+.1f},"   # 이름표: AI가 24시간 값을 4시간으로 읽는 일이 잦았음
                        f"{(cur - lo) / (hi - lo) * 100 if hi > lo else 50:.0f},{(hi / lo - 1) * 100 if lo > 0 else 0:.1f},"
                        f"{sum(qv[-24:]) / day if day else 1:.1f},{fund.get(s, 0):+.3f}")
            time.sleep(0.03)
        if not rows:
            return None
        now = time.time()
        pos = []
        for s, p in st["positions"].items():
            if not p.get("live"):
                continue
            cur = px.get(s) or p["entry"]
            g = (cur / p["entry"] - 1) if p["side"] == "long" else (p["entry"] / cur - 1)
            pos.append({"symbol": s, "side": p["side"], "usdt": round(p.get("usdt", 0), 1), "entry": p["entry"], "now": cur,
                        "pnlPct": round(g * 100, 2), "pnlUsdt": round(p.get("usdt", 0) * g, 2),
                        "heldHours": round((now * 1000 - p["at"]) / 3600000, 1), "by": "ai" if p.get("ai") else "rule",
                        "why": p.get("aiWhy") or p.get("desc", ""), "stopPx": p.get("stopPx")})
            if p.get("ai") and (p.get("aiTp") or p.get("aiSl")):  # AI가 정한 익절·손절·남은 시간 — 엔진이 닿는 즉시 정리함
                pos[-1].update({"tpPx": float(f"{p['tp']:.6g}") if p.get("aiTp") else None, "slPx": float(f"{p['sl']:.6g}"),
                                "leftMin": max(0, round((p["deadline"] - now) / 60))})
        a = st.setdefault("ai", {})
        tradable = sorted(s for s in top if s in px)
        return {"at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"), "equity": round(eq, 2), "available": round(avail, 2),
                "drop24": a.get("drop24", 0.0), "paused": bool(st["guard"].get("paused")), "rows": rows, "px": px, "positions": pos,
                "tradable": tradable, "minOrder": self.ai_min_orders(tradable, px),
                "symRec": {s: v for s, v in self.ai_sym_rec().items() if s in px}, "flowRec": self.ai_flow_rec(),
                "hist": (a.get("hist") or [])[-15:], "stat": a.get("stat") or {}, "notes": a.get("notes") or ""}

    def ai_min_orders(self, syms, px):
        """거래소 최소 주문이 AI 최소 금액(AI_MIN_USDT)보다 큰 종목과 그 금액(올림). AI가 모르고 작게 내면 주문이 통째로 빠지므로 재료로 알려 줌"""
        out = {}
        try:
            if not self.live.filters:
                self.live.load_filters()
            for s in syms:
                if s in self.live.filters and px.get(s):
                    need = math.ceil(self.live.min_qty(s, px[s])[1])
                    if need > AI_MIN_USDT:
                        out[s] = need
        except Exception:                                        # 참고 정보라 못 구해도 판단은 그대로 진행
            return {}
        return out

    def ai_sym_rec(self):
        """AI가 연 거래의 종목·방향별 누적 성적 {종목: {long|short: [횟수, 익절 수, 손익% 합]}}. 처음 한 번은 거래 장부에서 채우고 그 뒤로는 청산 때마다 더함.
        최근 15건과 메모만으로는 AI가 종목별 과거 성적을 잘못 기억하므로 사실을 재료로 알려 줌(매매 제한 아님)"""
        a = self.state.setdefault("ai", {})
        if "symRec" in a:
            return a["symRec"]
        rec = {}
        try:
            names = sorted(n for n in os.listdir(cb.REPORT_DIR) if n.startswith("binance_trades_") and n.endswith(".jsonl")) \
                if cb.REPORT_DIR and os.path.isdir(cb.REPORT_DIR) else []
            for n in names:
                with open(os.path.join(cb.REPORT_DIR, n), encoding="utf-8") as f:
                    for line in f:
                        if '"AI 판단 /' not in line:             # AI가 연 거래만(장부 desc 의 머리말)
                            continue
                        try:
                            t = json.loads(line)
                            if t.get("live") and str(t.get("desc") or "").startswith("AI 판단 /"):
                                self.ai_sym_add(rec, t["symbol"], t["side"], float(t["pct"]))
                        except (ValueError, KeyError, TypeError):   # 깨진 줄은 건너뜀
                            continue
        except Exception as e:                                   # 참고 정보라 못 읽어도 판단은 그대로, 다음 판단 때 다시 시도
            self.ai_warn("종목별 성적을 장부에서 읽지 못함", e)
            return {}
        a["symRec"] = rec
        return rec

    @staticmethod
    def ai_sym_add(rec, sym, side, pct):
        r = rec.setdefault(sym, {}).setdefault(side, [0, 0, 0.0])
        r[0] += 1
        r[1] += 1 if pct > 0 else 0
        r[2] = round(r[2] + pct, 2)

    def ai_flow_rec(self):
        """AI가 연 거래를 '들어갈 때 1시간 등락'으로 나눈 성적 {long|short: {구간: [횟수, 익절 수, 손익% 합, 판단 수]}}.
        거래가 AI_FLOW_RECENT 건을 넘는 구간은 끝에 최근 그만큼의 같은 네 값을 하나 더 붙임 — 누적만 보면 요즘 안 통하게 된 자리가 본전으로 가려짐.
        AI 메모가 실제로는 잃은 자리를 '통한 자리'로 적는 일이 있어 사실을 재료로 알려 줌(매매 제한 아님).
        AI 장부(진입 때의 시세 표 한 줄)와 거래 장부를 판단 때마다 다시 읽어 맞춤 — 최근 두 달 파일만"""
        out = {}
        try:
            if not cb.REPORT_DIR or not os.path.isdir(cb.REPORT_DIR):
                return {}

            def lines(kind, mark):
                for n in sorted(n for n in os.listdir(cb.REPORT_DIR) if re.fullmatch(kind + r"_\d{4}-\d{2}\.jsonl", n))[-2:]:
                    with open(os.path.join(cb.REPORT_DIR, n), encoding="utf-8") as f:
                        for line in f:
                            if mark not in line:
                                continue
                            try:
                                yield json.loads(line)
                            except ValueError:                   # 깨진 줄은 건너뜀
                                continue
            opens = {}
            for d in lines("binance_ai", '"row"'):
                for x in d.get("done") or []:
                    m = re.search(r",1h:([+-]?\d+(?:\.\d+)?),", str(x.get("row") or ""))   # 이름표가 붙기 전의 줄은 뜻이 달라 세지 않음
                    if m and x.get("do") == "open":
                        opens.setdefault((x.get("symbol"), x.get("side")), []).append((d["at"], float(m.group(1))))
            seen, last = {}, {}
            for t in lines("binance_trades", '"AI 판단 /'):
                if not t.get("live") or not str(t.get("desc") or "").startswith("AI 판단 /"):
                    continue
                near = min(opens.get((t.get("symbol"), t.get("side"))) or [(0, 0.0)], key=lambda o: abs(o[0] - t["openAt"]))
                if abs(near[0] - t["openAt"]) > 240000:          # 같은 판단의 진입이 아니면 제외
                    continue
                h = near[1]
                b = 0 if h <= -1 else 1 if h < 0 else 2 if h < 1 else 3
                r = out.setdefault(t["side"], {}).setdefault(b, [0, 0, 0.0, 0])
                r[0] += 1
                r[1] += 1 if float(t["pct"]) > 0 else 0
                r[2] = round(r[2] + float(t["pct"]), 2)
                seen.setdefault((t["side"], b), set()).add(near[0])
                r[3] = len(seen[(t["side"], b)])
                last.setdefault((t["side"], b), []).append((float(t["pct"]), near[0]))   # 장부는 청산 순서대로 쌓임
            for (side, b), v in last.items():
                if len(v) > AI_FLOW_RECENT:
                    v = v[-AI_FLOW_RECENT:]
                    out[side][b].append([len(v), sum(1 for p, _ in v if p > 0), round(sum(p for p, _ in v), 2), len({j for _, j in v})])
        except Exception as e:                                   # 참고 정보라 못 구해도 판단은 그대로 진행
            self.ai_warn("진입 때 흐름별 성적을 장부에서 읽지 못함", e)
            return {}
        return out

    def ai_prompt(self, snap):
        head = ("너는 바이낸스 USDⓈ-M 선물 계좌 하나를 맡은 자율 트레이더다. 사람은 개입하지 않는다. "
                "아래 시세·계좌·네 지난 거래와 메모를 보고 진입·청산·관망을 스스로 정한다.\n"
                "정해진 지표 규칙(볼린저밴드, 골든크로스 같은 틀)을 따를 필요는 없다. 무엇을 근거로 삼을지도 네가 정한다. ")
        facts = ("바꿀 수 없는 사실:\n"
                 "- 레버리지 1배·격리. 새 진입 금액의 합은 가용 증거금(available) 이내여야 한다.\n"
                 "- 종목당 포지션은 하나. 이미 든 종목에 더 넣을 수는 없다(늘리려면 정리 뒤 다시 진입).\n")
        guard = (f"- 최근 24시간 총자산 최고점에서 {AI_GUARD_PCT:g}% 넘게 줄면 모든 포지션이 강제 정리되고, 사람이 다시 켤 때까지 멈춘다.\n"
                 f"- 다음 판단은 약 {AI_EVERY_MIN:g}분 뒤다.\n"
                 "- paused 가 true 이면 새 진입은 실행되지 않는다(정리는 된다).\n")
        if AI_STYLE == "careful":
            system = (
                head + "손실 중인 포지션을 더 들고 갈지 끊을지도 그때의 판단으로 정한다.\n"
                + facts +
                "- 시장가 주문이다. 수수료는 왕복 약 0.1%이고 체결 밀림이 더 있다. 잦은 매매는 그만큼 깎인다.\n"
                f"- 진입마다 거래소 손절이 진입가 대비 -{AI_STOP_PCT:g}% 부근에 자동으로 걸린다. 그 전에 네가 정리할 수 있다.\n"
                + guard +
                "- 아무것도 하지 않는 것도 정상적인 선택이다. 근거가 약하면 쉰다.\n"
                "목표: 총자산을 지키면서 불린다.\n"
                "notes 는 다음 판단 때 네가 다시 읽는 유일한 기억이다. 배운 것, 지금 보는 관점, 다음에 확인할 것을 2000자 안으로 전체를 다시 써라.\n"
                "출력은 JSON 하나만 쓴다. 다른 글은 쓰지 않는다. 형식:\n"
                '{"view":"지금 시장을 어떻게 보는지 2~3문장","actions":[{"do":"open","symbol":"BTCUSDT","side":"long","usdt":50,"why":"근거"},'
                '{"do":"close","symbol":"ETHUSDT","why":"근거"}],"notes":"다음에 읽을 메모"}\n'
                "actions 는 비워도 된다. side 는 long 또는 short. usdt 는 진입 금액(최소 10).")
        else:
            system = (
                head + "통한 것과 안 통한 것을 네 거래 결과로 확인하면서 방식을 스스로 고쳐 나간다.\n"
                "계좌 주인이 정한 운용 방침: 공격적으로 운용해 작은 수익을 여러 번 쌓는다.\n"
                "- 큰 움직임이나 완벽한 근거를 기다리며 쉬지 않는다. 매 판단마다 표 전체를 훑어, 앞으로 15분~몇 시간 안에 움직일 가능성이 가장 높아 보이는 자리를 골라 진입한다.\n"
                "- 가용 증거금이 많이 남아 있는데 아무것도 하지 않는 것은 방침에 어긋난다. 들어갈 자리가 정말 하나도 없다고 볼 때만 쉬고, 그 이유를 view 에 구체적으로 쓴다.\n"
                "- 진입할 때 tp(익절 폭 %), sl(손절 폭 %), holdMin(최대 보유 시간, 분)을 함께 정한다. 엔진이 약 20초마다 가격을 보고 tp·sl 에 닿거나 holdMin 이 지나면 바로 정리한다. 다음 판단을 기다리지 않는다.\n"
                "- tp 는 작게 잡아 자주 챙긴다. 다만 수수료와 체결 밀림이 왕복 약 0.15%이므로 그보다 충분히 커야 남는다. 종목의 최근 15분봉 움직임과 24시간 변동폭에 맞춰 정한다.\n"
                "- 여러 종목에 나눠 들어간다. 한 건의 손절이 총자산을 크게 흔들지 않게 금액과 sl 을 정하고, 롱이나 숏 한쪽으로만 쏠리지 않는지 본다.\n"
                "- 생각과 다르게 가면 미련 없이 끊고 다음 자리로 간다. 이익 중인 포지션은 set 으로 손절가를 당겨 수익을 지키거나 익절가를 바꿀 수 있다.\n"
                "- 방금 손절로 끝난 종목에 같은 근거로 곧바로 다시 들어가지 않는다.\n"
                + facts +
                "- 시장가 주문이다.\n"
                f"- tp 는 {AI_TP_RANGE[0]:g}~{AI_TP_RANGE[1]:g}, sl 은 {AI_SL_MIN:g}~{AI_STOP_PCT:g}, holdMin 은 {AI_HOLD_MIN}분 이상이어야 한다. "
                f"sl 을 주지 않으면 -{AI_STOP_PCT:g}%에 걸리고, tp·holdMin 을 주지 않으면 네가 직접 정리할 때까지 둔다. 거래소에도 sl 보다 조금 바깥에 손절이 자동으로 걸린다.\n"
                "- set 은 네가 연 포지션(by=ai)에만 쓸 수 있다. tpPx·slPx 는 가격이다. slPx 는 지금 가격보다 불리한 쪽(롱이면 아래, 숏이면 위), tpPx 는 유리한 쪽이어야 한다. set 에 holdMin 을 주면 남은 보유 시간을 지금부터 그만큼(분)으로 다시 정한다.\n"
                "- leftMin 이 다음 판단 전에 끝나는 포지션은 저절로 정리된다. 같은 방향으로 계속 들고 싶으면 정리된 뒤 다시 사지 말고 set 의 holdMin 으로 이어 간다(다시 사면 왕복 비용을 한 번 더 낸다). 근거가 사라졌으면 그대로 끝나게 둔다.\n"
                "- by=rule 포지션은 예전 규칙 엔진이 연 것으로 자기 익절·손절이 따로 걸려 있다. 정리는 네가 할 수 있다.\n"
                + guard +
                "목표: 총자산을 불린다. 작은 수익을 자주 쌓되 강제 정리에는 걸리지 않게 한다.\n"
                "notes 는 다음 판단 때 네가 다시 읽는 유일한 기억이다. 네 거래 결과에서 배운 것(어떤 자리와 tp·sl 이 통했고 무엇이 안 통했는지), 지금 보는 관점, 다음에 확인할 것을 2000자 안으로 전체를 다시 써라. "
                "피할 종목 목록만 늘리지 말고 다음에 노릴 자리를 적어라.\n"
                "출력은 JSON 하나만 쓴다. 다른 글은 쓰지 않는다. 형식:\n"
                '{"view":"지금 시장을 어떻게 보고 무엇을 노리는지 2~3문장","actions":['
                '{"do":"open","symbol":"BTCUSDT","side":"long","usdt":50,"tp":0.8,"sl":1.0,"holdMin":120,"why":"근거"},'
                '{"do":"set","symbol":"ETHUSDT","tpPx":2600,"slPx":2520,"why":"근거"},'
                '{"do":"close","symbol":"SOLUSDT","why":"근거"}],"notes":"다음에 읽을 메모"}\n'
                "side 는 long 또는 short. usdt 는 진입 금액(최소 10).")
        user = (
            f"시각: {snap['at']}\n계좌: 총자산 {snap['equity']} USDT · 가용 증거금 {snap['available']} USDT · "
            f"24시간 최고점 대비 {snap['drop24']:+.2f}% · paused={str(snap['paused']).lower()}\n\n"
            "보유 포지션(by=ai 는 네가 연 것, rule 은 예전 규칙 엔진이 연 것 — 둘 다 네가 정리할 수 있다):\n"
            + (json.dumps(snap["positions"], ensure_ascii=False) if snap["positions"] else "없음") + "\n\n"
            "네가 한 지난 거래(최근 15건): " + (json.dumps(snap["hist"], ensure_ascii=False) if snap["hist"] else "아직 없음") + "\n"
            "누적: " + (json.dumps(snap["stat"], ensure_ascii=False) if snap["stat"] else "없음") + "\n"
            + (("종목별 네 누적 성적(방향 횟수·익절 수·손익% 합, 장부 기준): "
                + ", ".join(f"{s.replace('USDT', '')} " + " ".join(f"{'롱' if k == 'long' else '숏'} {v[0]}회 {v[1]}승 {v[2]:+.1f}%" for k, v in sorted(d.items()))
                            for s, d in sorted(snap["symRec"].items())) + "\n") if snap.get("symRec") else "")
            + (("진입할 때 1시간% 구간별 네 누적 성적(횟수·익절 수·건당 평균 손익%, 장부 기준. 한 판단에서 함께 연 거래는 같이 움직이므로 판단 수도 함께 봄): "
                + " · ".join(f"{'롱' if k == 'long' else '숏'} " + ", ".join(
                    f"{('-1 이하', '-1~0', '0~+1', '+1 이상')[b]} {v[0]}회 {v[1]}승 {v[2] / v[0]:+.2f}%(판단 {v[3]}번)"
                    + (f" → 그중 최근 {v[4][0]}회 {v[4][1]}승 {v[4][2] / v[4][0]:+.2f}%(판단 {v[4][3]}번)" if len(v) > 4 else "") for b, v in sorted(d.items()))
                    for k, d in sorted(snap["flowRec"].items())) + "\n") if snap.get("flowRec") else "") + "\n"
            "네 메모(지난 판단 때 남긴 것):\n" + (snap["notes"] or "아직 없음") + "\n\n"
            "새로 진입할 수 있는 종목: 표에 있는 종목 중 " + (", ".join(s.replace("USDT", "") for s in snap["px"] if s not in set(snap.get("tradable") or snap["px"])) or "없음")
            + " 을(를) 뺀 전부(뺀 종목은 흐름 참고용)\n"
            + (("최소 진입 금액이 더 큰 종목(USDT, 이보다 작으면 주문이 실행되지 않음): "
                + ", ".join(f"{s.replace('USDT', '')} {v}" for s, v in snap["minOrder"].items()) + "\n") if snap.get("minOrder") else "") +
            "시세 표 — 종목(USDT 선물),현재가,최근 15분봉 등락%(오래된 것→지금, 마지막은 진행 중인 봉),1시간%(1h:),4시간%(4h:),24시간%(24h:),7일%(7d:),"
            "24시간 고저 안 위치(0=저점·100=고점),24시간 변동폭%,24시간 거래대금÷7일 하루 평균,직전 펀딩비%\n"
            + "\n".join(snap["rows"]))
        return system, user

    def ai_call(self, snap):
        system, user = self.ai_prompt(snap)
        res = requests.post("https://api.anthropic.com/v1/messages", timeout=90, headers={
            "x-api-key": self.cfg["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": AI_MAX_TOKENS, "system": system, "messages": [{"role": "user", "content": user}]})
        if res.status_code != 200:
            raise RuntimeError(f"AI 응답 실패 {res.status_code}: {res.text[:120]}")
        d = res.json()
        a = self.state.setdefault("ai", {})
        u = d.get("usage") or {}
        tk = a.setdefault("tok", {"calls": 0, "in": 0, "out": 0})
        tk["calls"] += 1
        tk["in"] += int(u.get("input_tokens") or 0)
        tk["out"] += int(u.get("output_tokens") or 0)
        text = "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")
        if d.get("stop_reason") == "max_tokens":         # 길이 상한에 걸려 잘린 답은 판단이 깨졌을 수 있으므로 쓰지 않음
            tk["cut"] = int(tk.get("cut") or 0) + 1
            raise RuntimeError(f"AI 답이 길이 상한({AI_MAX_TOKENS} 토큰)에 걸려 잘림 — 이번 판단은 쓰지 않음")
        i, j = text.find("{"), text.rfind("}")
        if i < 0 or j <= i:
            raise RuntimeError("AI 답에서 판단(JSON)을 찾지 못함")
        out = json.loads(text[i:j + 1])
        if not isinstance(out, dict):
            raise RuntimeError("AI 답 형식이 다름")
        return out

    def ai_open(self, sym, side, usdt, px, why, tp=None, sl=None, hold=None):
        """AI 진입: 시장가 + 거래소 보호 손절. tp·sl(%)·hold(분)는 AI가 정한 값이고 범위 안이면 엔진이 닿는 즉시 정리(manage).
        안 주거나 범위 밖이면: 손절 -AI_STOP_PCT%, 익절선·시간 제한 없이 AI가 다음 판단 때 정함"""
        def _num(v, lo, hi):
            try:
                v = float(v)
            except (TypeError, ValueError):
                return None
            return v if lo <= v <= hi else None
        tp, hold = _num(tp, *AI_TP_RANGE), _num(hold, AI_HOLD_MIN, AI_MAX_HOLD_DAYS * 1440)
        sl = _num(sl, AI_SL_MIN, AI_STOP_PCT) or AI_STOP_PCT
        long_ = side == "long"
        if not self.live.filters:
            self.live.sync()
            self.live.load_filters()
        qty, need = self.live.qty_for(sym, usdt, px)
        if not qty:
            return 0.0, f"최소 주문 {need:.0f} USDT 미달" if need else "수량 계산 실패"
        cur = self.state["positions"].get(sym)
        if cur and not cur.get("live"):
            self.close_paper(sym, px, "AI 진입으로 모의 정리")
        self.live.prepare(sym)
        avg, filled = self.live.market(sym, "BUY" if long_ else "SELL", qty)
        if filled <= 0 or avg <= 0:
            return 0.0, "체결 확인 실패"
        sl_px = avg * (1 - sl / 100) if long_ else avg * (1 + sl / 100)
        tp_px = (avg * (1 + tp / 100) if long_ else avg * (1 - tp / 100)) if tp else (avg * 1000 if long_ else avg / 1000)
        plan = " / ".join(x for x in (f"익절+{tp:g}%" if tp else "", f"손절-{sl:g}%", f"최대{hold:g}분" if hold else "") if x)
        p = {"side": side, "entry": avg, "tp": tp_px, "sl": sl_px, "usdt": filled * avg, "qty": filled,
             "live": True, "ai": True, "at": int(time.time() * 1000),
             "deadline": int(time.time() + hold * 60) if hold else int(time.time()) + AI_MAX_HOLD_DAYS * 86400,
             "rid": None, "desc": f"AI 판단 / {plan}: " + why[:80], "aiWhy": why[:300], "aiTp": tp, "aiSl": sl, "maxFav": 0.0, "sigPx": px}
        self.state["positions"][sym] = p
        save_state(self.state)
        log(f"★[실주문 진입] {sym} {'롱' if long_ else '숏'} {filled} ({filled * avg:.1f} USDT · AI 판단) @ {avg:.6g} · {plan} · {why[:120]}")
        try:
            self.mkt_mark(sym)                                   # 기록 전용: 진입 때 시장 지표
        except Exception:
            pass
        if not self.arm_stop(sym, p):
            log(f"[돈 지키기] {sym} 거래소 보호 손절을 못 걸어서 바로 정리")
            self.close_live(sym, px, "보호 손절 실패로 즉시 정리", record=False)
            return 0.0, "보호 손절을 못 걸어 바로 정리함"
        return filled * avg, ""

    def ai_apply(self, out, snap):
        """AI 판단을 검사한 뒤 실행: 정리 먼저, 그다음 진입. 대상 밖 종목·잘못된 값·가용 증거금 초과는 실행하지 않고 사유를 남김"""
        st, a = self.state, self.state.setdefault("ai", {})
        acts = out.get("actions") if isinstance(out.get("actions"), list) else []
        done, skipped = [], []
        ok_syms = set(snap.get("tradable") or snap["px"])
        for x in acts[:30]:
            if not isinstance(x, dict) or x.get("do") != "close":
                continue
            sym, why = str(x.get("symbol") or "").upper(), str(x.get("why") or "")[:200]
            p = st["positions"].get(sym)
            if not p or not p.get("live"):
                skipped.append({"do": "close", "symbol": sym, "why": "실보유 없음"})
                continue
            p["aiOut"] = why
            self.close_live(sym, snap["px"].get(sym) or p["entry"], "AI 정리", record=False)
            (skipped if sym in st["positions"] else done).append({"do": "close", "symbol": sym, "why": why if sym not in st["positions"] else "정리 주문 실패"})
        for x in acts[:30]:                                      # 익절가·손절가·남은 보유 시간 바꾸기: AI가 연 실보유만, 엔진 쪽 기준만 바꿈(거래소 손절은 처음 자리에 그대로 = 더 바깥 안전판)
            if not isinstance(x, dict) or x.get("do") != "set":
                continue
            sym, why = str(x.get("symbol") or "").upper(), str(x.get("why") or "")[:200]
            if not sym.endswith("USDT"):
                sym += "USDT"
            p, cur = st["positions"].get(sym), snap["px"].get(sym)
            if not p or not p.get("live") or not p.get("ai") or not cur:
                skipped.append({"do": "set", "symbol": sym, "why": "AI가 연 실보유 없음"})
                continue
            long_, ch = p["side"] == "long", {}

            def _px(k):
                try:
                    v = float(x.get(k))
                except (TypeError, ValueError):
                    return None
                return v if v > 0 else None
            tpx, slx = _px("tpPx"), _px("slPx")
            if tpx and (tpx > cur if long_ else tpx < cur):
                p["tp"], p["aiTp"], ch["tpPx"] = tpx, round(abs(tpx / p["entry"] - 1) * 100, 2), tpx
            lim = p.get("stopPx")                                # 거래소 손절보다 바깥으로는 못 보냄
            if slx and (slx < cur if long_ else slx > cur) and (not lim or (slx >= lim if long_ else slx <= lim)):
                p["sl"], p["aiSl"], ch["slPx"] = slx, round((1 - slx / p["entry"] if long_ else slx / p["entry"] - 1) * 100, 2), slx
            try:
                hold = float(x.get("holdMin"))
            except (TypeError, ValueError):
                hold = 0.0
            last = p["at"] / 1000 + AI_MAX_HOLD_DAYS * 86400     # 이어 가도 진입 뒤 최대 보유 일수는 넘지 않음
            if AI_HOLD_MIN <= hold <= AI_MAX_HOLD_DAYS * 1440 and time.time() < last:
                p["deadline"], ch["holdMin"] = int(min(time.time() + hold * 60, last)), round(hold)
            if ch:
                done.append({"do": "set", "symbol": sym, **ch, "why": why})
                log(f"[AI 판단] {sym} 기준 변경 {ch} · {why[:120]}")
            else:
                skipped.append({"do": "set", "symbol": sym, "why": f"바꿀 값이 맞지 않음(익절가는 유리한 쪽, 손절가는 불리한 쪽·거래소 손절 안쪽, 보유 시간은 {AI_HOLD_MIN}분 이상)"})
        left = max(0.0, float(snap["available"]) * 0.97)
        for x in acts[:30]:
            if not isinstance(x, dict) or x.get("do") != "open":
                continue
            sym, side, why = str(x.get("symbol") or "").upper(), str(x.get("side") or "").lower(), str(x.get("why") or "")[:300]
            if not sym.endswith("USDT"):
                sym += "USDT"
            try:
                usdt = float(x.get("usdt"))
            except (TypeError, ValueError):
                usdt = 0.0
            bad = ("새 진입 멈춤 상태" if st["guard"].get("paused") else
                   "대상 종목이 아님" if sym not in ok_syms or sym.replace("1000", "").replace("USDT", "") in cb.PROTECTED_COINS else
                   "방향 값이 다름" if side not in ("long", "short") else
                   "이미 실보유 중" if (st["positions"].get(sym) or {}).get("live") else
                   "금액 값이 다름" if not (usdt > 0) else "")
            if not bad:
                ask, usdt = usdt, min(usdt, left)
                if usdt < AI_MIN_USDT:                           # AI가 애초에 최소보다 작게 낸 것과 남은 돈이 모자란 것을 구분해 남김
                    bad = f"요청 {ask:g} USDT가 최소 {AI_MIN_USDT:g} USDT 미만" if ask < AI_MIN_USDT else "가용 증거금 부족"
            if bad:
                skipped.append({"do": "open", "symbol": sym, "why": bad})
                continue
            try:
                got, err = self.ai_open(sym, side, usdt, snap["px"][sym], why, x.get("tp"), x.get("sl"), x.get("holdMin"))
            except Exception as e:
                got, err = 0.0, ("증거금 부족" if "-2019" in str(e) else f"주문 오류: {str(e)[:80]}")
            if got:
                left = max(0.0, left - got)
                np_ = st["positions"].get(sym) or {}
                done.append({"do": "open", "symbol": sym, "side": side, "usdt": round(got, 1),
                             **({"tp": np_["aiTp"]} if np_.get("aiTp") else {}), **({"sl": np_["aiSl"]} if np_.get("aiSl") else {}), "why": why})
            else:
                skipped.append({"do": "open", "symbol": sym, "why": err})
        if isinstance(out.get("notes"), str) and out["notes"].strip():
            a["notes"] = out["notes"].strip()[:2000]
        view = str(out.get("view") or "")[:600]
        a["last"] = {"at": int(time.time() * 1000), "view": view, "done": done, "skipped": skipped}
        lg = a.setdefault("log", [])                             # 화면의 '판단 기록'용: 최근 판단 40개
        lg.append(a["last"])
        del lg[:-40]
        if done:                                                 # 실제로 사고판 판단은 따로 30개까지 더 오래 둠(관망에 밀려나지 않게)
            ac = a.setdefault("acts", [])
            ac.append(a["last"])
            del ac[:-30]
        a.pop("err", None)
        log(f"[AI 판단] {view[:200]} · 실행 {len(done)}건" + (f" · 실행 안 함 {len(skipped)}건" if skipped else ""))
        # 장부에만: 진입 종목의 시세 표 한 줄을 함께 남김 — 근거에 적힌 숫자가 실제 표와 맞는지 나중에 확인하려고(화면 기록·판단 재료에는 안 넣음)
        rows = {f"{r.split(',', 1)[0]}USDT": r for r in (snap.get("rows") or [])}
        led = [{**d, "row": rows[d["symbol"]]} if d["do"] == "open" and d["symbol"] in rows else d for d in done]
        ledger_append(f"binance_ai_{datetime.now(KST):%Y-%m}.jsonl",
                      {"v": 1, "at": a["last"]["at"], "kind": "decision", "model": AI_MODEL, "equity": snap["equity"], "available": snap["available"],
                       "view": view, "done": led, "skipped": skipped, "notes": a.get("notes", ""), "tok": dict(a.get("tok") or {})})
        save_state(st)

    def ai_tick(self):
        if not self.ai_on():
            if AI_MODE and not self.cfg.get("ANTHROPIC_API_KEY"):
                self.ai_warn("설정은 켜져 있지만 bot_config.env 에 ANTHROPIC_API_KEY 가 없어 시작하지 못함 → 기존 규칙 방식으로 계속")
            return
        a, now = self.state.setdefault("ai", {}), time.time()
        if now - a.get("lastAt", 0) < AI_EVERY_MIN * 60 or now - a.get("lastTry", 0) < AI_RETRY_SEC:
            return
        if self.state["guard"].get("paused") and not any(p.get("live") for p in self.state["positions"].values()):
            return                                               # 멈춘 상태에 실보유도 없으면 판단할 것이 없음(AI 사용료 아낌)
        a["lastTry"] = now
        snap = self.ai_snapshot()
        if not snap:
            return self.ai_warn("시세·계좌를 읽지 못해 이번 판단은 건너뜀")
        out = self.ai_call(snap)
        a["lastAt"] = now
        self.ai_apply(out, snap)

    def ai_note_close(self, sym, p, pct, usdt, reason):
        """AI가 연 거래가 끝나면(누가 닫았든) AI 기억용 기록에 남김"""
        a = self.state.setdefault("ai", {})
        h = a.setdefault("hist", [])
        h.append({"t": datetime.now(KST).strftime("%m-%d %H:%M"), "symbol": sym, "side": p["side"], "usdt": round(p.get("usdt", 0), 1),
                  "pnlPct": round(pct, 2), "pnlUsdt": round(usdt, 2), "heldHours": round((time.time() * 1000 - p["at"]) / 3600000, 1),
                  "whyIn": p.get("aiWhy", ""), "out": reason + (f": {p['aiOut']}" if p.get("aiOut") and p["aiOut"] != reason else "")})
        del h[:-40]
        s = a.setdefault("stat", {"n": 0, "wins": 0, "pnlUsdt": 0.0})
        s["n"] += 1
        s["wins"] += 1 if pct > 0 else 0
        s["pnlUsdt"] = round(s["pnlUsdt"] + usdt, 3)
        if "symRec" in a:                                        # 아직 없으면 다음 판단 때 장부에서 한꺼번에 채움(이 거래도 장부에 이미 적혀 있음)
            self.ai_sym_add(a["symRec"], sym, p["side"], pct)

    def ai_view(self):
        a = self.state.get("ai") or {}
        return {"mode": bool(AI_MODE), "on": self.ai_on(), "key": bool(self.cfg.get("ANTHROPIC_API_KEY")), "model": AI_MODEL,
                "style": AI_STYLE,
                "everyMin": AI_EVERY_MIN, "guardPct": AI_GUARD_PCT, "stopPct": AI_STOP_PCT, "lastAt": int(a.get("lastAt", 0) * 1000),
                "last": a.get("last") or {}, "drop24": a.get("drop24"), "peak24": a.get("peak24"), "guardAt": a.get("guardAt") or 0,
                "stat": a.get("stat") or {}, "tok": a.get("tok") or {}, "err": a.get("err") or {}, "notes": (a.get("notes") or "")[:2000],
                "log": (a.get("log") or [])[-16:], "acts": (a.get("acts") or [])[-20:],
                "hist": (a.get("hist") or [])[-20:]}

    def stop_risk(self, px):
        """보고용(매매엔 안 씀): 지금 실보유가 모두 보호 손절에 걸리면 얼마를 잃는지, 오늘 손실 한도 안에 드는지.
        손절가는 거래소 보호 손절(stopPx)이 있으면 그것, 없으면 봇 손절가. 수수료·밀림 가정 포함"""
        try:
            rows, all_stop, now_usdt, same = [], 0.0, 0.0, {"long": 0, "short": 0}
            for sym, p in self.state["positions"].items():
                if not p.get("live"):
                    continue
                usdt, e, sl = float(p.get("usdt") or 0), float(p["entry"]), float(p.get("stopPx") or p["sl"])
                lose = lambda x: ((x / e - 1) if p["side"] == "long" else (e / x - 1)) - 2 * FEE - SLIP
                at_stop = usdt * lose(sl)
                all_stop += at_stop
                same[p["side"]] += 1
                cur = px.get(sym)
                if cur:
                    now_usdt += usdt * lose(cur)
                rows.append({"symbol": sym, "side": p["side"], "usdt": round(usdt, 1), "atStop": round(at_stop, 2)})
            ll = self.live_day()
            left = self.daily_loss + ll["dayPnl"]
            return {"n": len(rows), "allStop": round(all_stop, 2), "nowUsdt": round(now_usdt, 2), "dayLeft": round(left, 2),
                    "fits": (left + all_stop) > 0, "long": same["long"], "short": same["short"],
                    "rows": sorted(rows, key=lambda r: r["atStop"])[:10]}
        except Exception:
            return None

    # --- 추세 묶음 모의 (관찰 전용: 주문 없음, 매매·한도·규칙 판정에 전혀 안 씀) ---
    def _trend_job(self, day):
        try:
            self._trend_sel = (day,) + trend_select()
        except Exception as e:
            self._trend_sel = None
            log(f"[안내] 추세 묶음 고르기 실패 (매매는 그대로, 30분 뒤 다시): {type(e).__name__}: {str(e)[:80]}")

    def trend_tick(self, now=None):
        if not TREND_PAPER:
            return
        st = self.state.setdefault("trend", {"tr": {}, "hist": [], "day": "", "fn": {}})
        t = now or time.time()
        if st["tr"] and t - getattr(self, "_trend_fund_at", 0) >= FUNDING_CHECK_SEC:
            self._trend_fund_at = t
            self.trend_fund()
        utc = datetime.fromtimestamp(t, timezone.utc)
        day = utc.strftime("%Y-%m-%d")
        if st.get("day") == day or utc.hour * 60 + utc.minute < 10:
            return
        sel = getattr(self, "_trend_sel", None)
        if not sel or sel[0] != day:
            th = getattr(self, "_trend_th", None)
            if (th is None or not th.is_alive()) and t - getattr(self, "_trend_try", 0) >= 1800:
                self._trend_try = t
                self._trend_th = threading.Thread(target=self._trend_job, args=(day,), daemon=True)
                self._trend_th.start()
            return
        self.trend_rotate(st, day, str(utc.weekday()), sel[1], sel[2], sel[3], t)

    def trend_rotate(self, st, day, d, longs, shorts, marks, t):
        st["day"] = day
        if len(longs) < TREND_K or len(shorts) < TREND_K:
            log(f"[추세 묶음 모의] 고를 종목이 모자라 오늘은 건너뜀 (롱 {len(longs)} · 숏 {len(shorts)})")
            return
        old = st["tr"].get(d) or {}
        if old:
            r = trend_close(old, marks)
            if r:
                r.update({"at": int(t * 1000), "d": int(d), "from": old.get("at", 0)})
                st["hist"] = (st.get("hist") or [])[-(TREND_HIST - 1):] + [r]
                log(f"[추세 묶음 모의] {'월화수목금토일'[int(d)]}요일 묶음 7일 정리: 포지션당 {r['pct']:+.2f}% "
                    f"(가격 {r['price']:+.2f} · 펀딩 {r['fund']:+.2f} · 비용 {r['cost']:+.2f}) · 끝난 묶음 {len(st['hist'])}개")
        new = {"at": int(t * 1000), "L": {}, "S": {}}
        for side, lst in (("L", longs), ("S", shorts)):
            for sym in lst:
                new[side][sym] = {"e": marks[sym], "lp": marks[sym], "f": 0.0,
                                  "c": 0.0 if sym in (old.get(side) or {}) else TREND_COST}
        st["tr"][d] = new
        log(f"[추세 묶음 모의] {'월화수목금토일'[int(d)]}요일 묶음 새로 잡음 (주문 없음): 롱 " + ", ".join(x.replace("USDT", "") for x in longs[:5])
            + " … / 숏 " + ", ".join(x.replace("USDT", "") for x in shorts[:5]) + " …")

    def trend_fund(self):
        """묶음 종목의 표시 가격·펀딩비 정산 기록 (5분마다, 공개 시세 1번)"""
        st = self.state.get("trend") or {}
        try:
            data = get("/fapi/v1/premiumIndex")
        except Exception:
            return
        now_ms = int(time.time() * 1000)
        info = {x.get("symbol"): x for x in data if isinstance(x, dict)}
        fn = st.setdefault("fn", {})
        held = {sym for tr in st.get("tr", {}).values() for side in ("L", "S") for sym in (tr.get(side) or {})}
        for sym in held:
            x = info.get(sym)
            if not x:
                continue
            try:
                mark, rate, nft = float(x["markPrice"]), float(x.get("lastFundingRate") or 0), int(x.get("nextFundingTime") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            prev = fn.get(sym)
            for tr in st["tr"].values():
                for side, sign in (("L", -1), ("S", 1)):
                    q = (tr.get(side) or {}).get(sym)
                    if not q:
                        continue
                    q["lp"] = mark
                    if prev and now_ms >= prev[0] > tr.get("at", 0):
                        q["f"] = round(q.get("f", 0.0) + sign * prev[1] * 100, 4)
            if nft:
                fn[sym] = [nft, rate]
        for sym in [k for k in fn if k not in held]:
            fn.pop(sym, None)

    def trend_view(self):
        st = self.state.get("trend") or {}
        hist = st.get("hist") or []
        opened = []
        for d, tr in sorted((st.get("tr") or {}).items()):
            r = trend_close(tr, {})
            if r:
                opened.append({"d": int(d), "at": tr.get("at", 0), "n": r["n"], "pct": r["pct"]})
        n = len(hist)
        avg = lambda k: round(sum(h[k] for h in hist) / n, 3) if n else None
        return {"on": TREND_PAPER, "N": TREND_N, "K": TREND_K, "F": TREND_F, "open": opened, "doneN": n,
                "avgPct": avg("pct"), "avgPrice": avg("price"), "avgFund": avg("fund"), "avgCost": avg("cost"),
                "sumPct": round(sum(h["pct"] for h in hist), 3) if n else None,
                "since": min([h.get("from", 0) for h in hist] + [o["at"] for o in opened]) if (hist or opened) else 0,
                "recent": hist[-14:]}

    def view(self):
        lg = self.state["ledger"]
        n = lg["trades"]
        rb = self.state["ruleBook"].values()
        try:
            px = prices(list(self.state["positions"].keys())) if self.state["positions"] else {}
        except Exception:
            px = {}
        pos = []
        for sym, p in self.state["positions"].items():
            cur = px.get(sym)
            pct = None
            if cur:
                g = (cur / p["entry"] - 1) if p["side"] == "long" else (p["entry"] / cur - 1)
                pct = round((g - 2 * FEE - SLIP) * 100, 2)
            pos.append({"symbol": sym, "side": p["side"], "live": bool(p.get("live")), "entry": p["entry"], "tp": p["tp"], "sl": p["sl"], "price": cur,
                        "pnlPct": pct, "at": p["at"], "deadline": p["deadline"] * 1000, "desc": p["desc"],
                        "stopPx": p.get("stopPx"), "p": p.get("p"), "fundPct": p.get("fundPct"),
                        "usdt": round(float(p.get("usdt") or 0), 2), "maxFav": round(p.get("maxFav", 0.0), 2),
                        "beMoved": bool(p.get("beMoved")), "ai": bool(p.get("ai")), "aiTp": p.get("aiTp"),
                        "slow": bool(p.get("slow")), "slowLv": p.get("slowLv")})
        g, evo, now = self.state["guard"], self.state["evo"], time.time()
        ll = self.live_day()
        rest = max(g.get("restUntil", 0), g.get("blockUntil", 0))
        guard = {"monthPnl": ll.get("monthPnl", 0.0), "monthLoss": self.month_loss, "dayPnl": ll["dayPnl"],
                 "dayLoss": self.daily_loss, "streak": g.get("streak", 0), "streakMax": LOSS_STREAK_MAX,
                 "restUntil": int(rest * 1000) if rest > now else 0,
                 "restWhy": (g.get("blockWhy") if g.get("blockUntil", 0) > now else f"연속 {LOSS_STREAK_MAX}번 손실") if rest > now else "",
                 "restKind": ("block" if g.get("blockUntil", 0) > now else "streak") if rest > now else "",
                 "restStart": g.get("restStart", 0),
                 "paused": bool(g.get("paused")), "pausedAt": g.get("pausedAt", 0), "pausedWhy": g.get("pausedWhy", "") if g.get("paused") else "",
                 "armed": sum(1 for q in self.state["positions"].values() if q.get("live") and q.get("stopId")),
                 "liveOpen": sum(1 for q in self.state["positions"].values() if q.get("live")),
                 "sizeRange": [round(self.order_usdt * SIZE_MIN_X * 0.5, 1), round(self.order_usdt * SIZE_MAX_X, 1)],
                 "bankX": round(min(2.0, max(0.5, 1 + ll["pnlUsdt"] / (self.order_usdt * BANK_X))), 2),
                 "stopRisk": self.stop_risk(px)}
        avg_of = lambda d: round(d["sumPct"] / d["n"], 3) if d["n"] else None
        evo_view = {"share": evo["share"], "pool": len(self.state["genePool"]), "maxGen": evo["maxGen"], "born": evo["born"],
                    "evoN": evo["evo"]["n"], "evoAvg": avg_of(evo["evo"]), "randN": evo["rand"]["n"], "randAvg": avg_of(evo["rand"]),
                    "activeEvo": sum(1 for v in self.state["strategies"].values() if v.get("origin") == "evo"),
                    "active": len(self.state["strategies"]),
                    "top": [{"symbol": x["symbol"], "side": x["side"], "fit": x["fit"], "p": x["p"], "n": x["n"], "gen": x["gen"]}
                            for x in self.state["genePool"][:5]]}
        return {
            "mode": "live" if self.live_on() else "paper", "updatedAt": int(time.time() * 1000), "tf": TF,
            "liveLedger": self.state["liveLedger"], "liveOrderUsdt": self.order_usdt, "liveDailyLoss": self.daily_loss,
            "trades": n, "wins": lg["wins"], "pnlUsdt": round(lg["pnlUsdt"], 2),
            "avgPct": round(lg["sumPct"] / n, 3) if n else None,
            "long": {"n": lg["long"]["n"], "avgPct": round(lg["long"]["sumPct"] / lg["long"]["n"], 3) if lg["long"]["n"] else None},
            "short": {"n": lg["short"]["n"], "avgPct": round(lg["short"]["sumPct"] / lg["short"]["n"], 3) if lg["short"]["n"] else None},
            "rules": {"testing": sum(1 for r in rb if r["status"] == "testing"), "proven": sum(1 for r in rb if r["status"] == "proven"),
                      "retired": sum(1 for r in rb if r["status"] == "retired")},
            "liveSkip": self.state.get("liveSkip") or {},
            "liveSlip": self.slip_view(),
            "giveback": self.giveback_view(),
            "deepCut": self.deepcut_view(),
            "sideWeak": self.side_weak_view(),
            "eventWatch": self.event_view(),
            "reentry": self.reentry_view(),
            "crowd": self.crowd_view(),
            "btcFlow": self.btcflow_view(),
            "coinRun": self.coinrun_view(),
            "slipSym": self.slipsym_view(),
            "asym": self.asym_view(),
            "skipOut": self.skip_view(),
            "pCalib": self.p_calib_view(),
            "stopGap": self.stop_gap_view(),
            "payoff": self.payoff_view(),
            "hourView": self.hour_view(),
            "symbolView": self.symbol_view(),
            "tpRun": self.tp_run_view(),
            "nearProven": sorted(({"symbol": r.get("symbol", ""), "side": r.get("side", ""), "n": r.get("n", 0),
                                   "avgPct": round(r.get("sumPct", 0) / r["n"], 3) if r.get("n") else None}
                                  for r in rb if r.get("status") == "testing"),
                                 key=lambda x: (-(x["n"] or 0), -(x["avgPct"] or -99)))[:3],
            "passAfter": [{"kind": k.split(":")[0], "status": k.split(":")[1], "n": v["n"], "wins": v["wins"],
                           "avgPct": round(v["sumPct"] / v["n"], 3)}
                          for k, v in sorted(self.state.get("passAfter", {}).items()) if v.get("n")],
            "ruleEval": RULE_EVAL, "rulePromote": RULE_PROMOTE_MIN_AVG, "liveBasis": self.live_basis, "style": STYLE,
            "guard": guard, "evo": evo_view,
            "settings": cb.settings_view(self.cfg, binance=True),
            "strategies": [{"symbol": k, "desc": v["desc"], "btEdge": v["btEdge"], "origin": v.get("origin", "rand"),
                            "gen": v.get("gen", 0)} for k, v in self.state["strategies"].items()],
            "testOrder": self.state.get("testOrder") or {},
            "regime": {"now": getattr(self, "_regime", None), "btc24h": getattr(self, "_regime_chg", None),
                       "focusOn": REGIME_FOCUS_LIVE, "focusMinN": RF_MIN_N,
                       "weakNow": [sd for sd in ("long", "short") if getattr(self, "_regime", None) and self.regime_weak(sd)],
                       "rows": [{"kind": k.split("|")[0], "regime": k.split("|")[1], "side": k.split("|")[2], "n": v["n"],
                                 "wins": v["wins"], "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None}
                                for k, v in sorted(self.state.get("regimeStats", {}).items())],
                       "flipRows": [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"],
                                     "wins": v["wins"], "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None}
                                    for k, v in sorted(self.state.get("regimeFlipStats", {}).items())],
                       "openFlip": [{"symbol": k, "side": v["side"], "live": bool(v.get("live")), "from": v.get("regime")}
                                    for k, v in self.state.get("positions", {}).items()
                                    if getattr(self, "_regime", None) and v.get("regime") and v.get("regime") != self._regime]},
            "funding": {"rows": [{"kind": k.split("|")[0], "side": k.split("|")[1], "n": v["n"], "paidN": v.get("paidN", 0),
                                  "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None,
                                  "avgFund": round(v["sumFund"] / v["n"], 4) if v["n"] else None,
                                  "avgWithFund": round((v["sumPct"] + v["sumFund"]) / v["n"], 3) if v["n"] else None}
                                 for k, v in sorted(self.state.get("fundStats", {}).items())],
                        "openFund": round(sum(q.get("fundPct", 0.0) for q in self.state["positions"].values()), 4),
                        "hotPct": FUND_HOT_PCT,
                        "hotNow": [{"symbol": k, "side": q["side"], "live": bool(q.get("live")), "worst": q.get("fundWorst")}
                                   for k, q in self.state["positions"].items() if q.get("fundHot")],
                        "hotRows": [{"kind": k.split("|")[0], "flag": k.split("|")[1], "side": k.split("|")[2], "n": v["n"],
                                     "wins": v["wins"], "avgPct": round(v["sumPct"] / v["n"], 3) if v["n"] else None,
                                     "avgWithFund": round((v["sumPct"] + v["sumFund"]) / v["n"], 3) if v["n"] else None}
                                    for k, v in sorted(self.state.get("fundHotStats", {}).items())]},
            "foreign": self.state.get("foreign") or {},
            "readLimitedUntil": self.state.get("readLimitedUntil") or 0,
            "positions": pos, "recent": self.state["tradeLog"][-15:], "activity": ACT[-30:],
            "exchange": self.exchange_view(),
            "lastSelect": self.state["lastSelect"] * 1000, "phase": getattr(self, "_phase", ""),
            "exposure": self.exposure_view(),
            "trendPaper": self.trend_view(),
            "ai": self.ai_view(),
            "slow": self.slow_view(),
            "cmd": self.state.get("cmd") or {}, "cmdLog": (self.state.get("cmdLog") or [])[-8:],
            "cmdPollSec": CMD_POLL_SEC, "cmdMaxAgeSec": CMD_MAX_AGE_SEC,
            "bridge": bool(self.bridge_on() and self.state.get("bridgeInit")),
            "aiDecisions": dict(sorted((self.state.get("aiDecisions") or {}).items(), key=lambda x: x[1].get("at", 0))[-40:]),
            "userRequests": (self.state.get("userRequests") or [])[-40:],
            "role": self.cfg.get("ROLE", "owner"),
        }

    def exposure_view(self):
        """지금 실보유가 어느 방향으로 얼마나 쏠려 있는지(진입 금액 기준 USDT) — 대시보드 표시용"""
        out = {"long": 0.0, "short": 0.0, "nLong": 0, "nShort": 0}
        for p in self.state["positions"].values():
            if not p.get("live"):
                continue
            out[p["side"]] += float(p.get("usdt") or 0)
            out["nLong" if p["side"] == "long" else "nShort"] += 1
        out["long"], out["short"] = round(out["long"], 1), round(out["short"], 1)
        out["net"] = round(out["long"] - out["short"], 1)
        return out

    def slip_view(self):
        st = self.state.get("liveSlip") or {}
        en, xn = st.get("entryN", 0), st.get("exitN", 0)
        return {"entryN": en, "entryAvg": round(st["entrySum"] / en, 3) if en else None, "entryWorse": st.get("entryWorse", 0),
                "exitN": xn, "exitAvg": round(st["exitSum"] / xn, 3) if xn else None, "exitWorse": st.get("exitWorse", 0),
                "assumed": round(SLIP * 100, 3), "recent": (st.get("recent") or [])[-5:]}

    def adopt_orphans(self):
        """거래소에 실제로 있는데 봇 장부에 없는 포지션을 넘겨받아 관리(익절·손절·보유시간·거래소 보호 손절).
        예전 버그(체결 0 → 모의 처리)로 생긴 포지션: 같은 종목·같은 방향 모의 포지션이 있으면 그 규칙의 익절·손절을 이어 씀"""
        ex = getattr(self, "_exsnap", None) or {}
        if not self.live or ex.get("err"):
            return
        for x in ex.get("positions", []):
            sym, side = x["symbol"], x["side"]
            cur = self.state["positions"].get(sym)
            if cur and cur.get("live"):
                continue
            if sym.replace("1000", "").replace("USDT", "") in cb.PROTECTED_COINS:
                continue
            long_ = side == "long"
            entry, qty = x["entry"] or x["mark"], x["amt"]
            if not entry or not qty:
                continue
            if cur and cur.get("side") == side:                  # 짝 모의 포지션 → 그 규칙 그대로 실주문으로 전환
                tp_m = cur["tp"] / cur["entry"] - 1
                sl_m = cur["sl"] / cur["entry"] - 1
                p = dict(cur, entry=entry, tp=entry * (1 + tp_m), sl=entry * (1 + sl_m), qty=qty, usdt=qty * entry,
                         live=True, adopted=True)
                how = "짝 모의 규칙 이어 씀"
            else:
                if cur:                                           # 같은 종목 반대 방향 모의 포지션은 모의로 정리
                    self.state["positions"].pop(sym, None)
                tp_m, sl_m = ADOPT_TP / 100 + 2 * FEE, ADOPT_SL / 100
                p = {"side": side, "entry": entry, "qty": qty, "usdt": qty * entry, "live": True, "adopted": True,
                     "tp": entry * (1 + tp_m) if long_ else entry * (1 - tp_m),
                     "sl": entry * (1 + sl_m) if long_ else entry * (1 - sl_m),
                     "at": int(time.time() * 1000), "deadline": int(time.time()) + ADOPT_HOURS * 3600,
                     "rid": None, "desc": f"넘겨받은 포지션 (익절 +{ADOPT_TP:g}% · 손절 {ADOPT_SL:g}% · 최대 {ADOPT_HOURS}시간)",
                     "maxFav": 0.0}
                how = "기본 익절·손절"
            self.state["positions"][sym] = p
            log(f"★[관리 넘겨받음] {sym} {'롱' if long_ else '숏'} {qty} ({qty * entry:.1f} USDT) @ {entry:.6g} · {how} · "
                f"익절 {p['tp']:.6g} · 손절 {p['sl']:.6g}")
            self.arm_stop(sym, p)
        mine = {k for k, v in self.state["positions"].items() if v.get("live")}
        self.state["foreign"] = {"at": int(time.time() * 1000),                     # 남은 관리 밖 포지션(보호 코인 등)만
                                 "list": [{"symbol": x["symbol"], "amt": x["amt"]} for x in ex.get("positions", [])
                                          if x["symbol"] not in mine]}
        save_state(self.state)

    def exchange_view(self):
        """거래소 실제 포지션 + 봇 장부 대조: 봇이 관리 중인지(managed) 표시"""
        ex = getattr(self, "_exsnap", None)
        if not self.live or not ex:
            return {}
        mine = {s for s, p in self.state["positions"].items() if p.get("live")}
        ps = [dict(x, managed=x["symbol"] in mine) for x in ex.get("positions", [])]
        out = dict(ex, positions=ps, unmanaged=sum(1 for x in ps if not x["managed"]),
                   missing=sorted(mine - {x["symbol"] for x in ps}),
                   hist=(self.state.get("balHist") or [])[-336:],
                   liveRecent=[t for t in self.state["tradeLog"] if t.get("live")][-20:],
                   curve=(self.state.get("liveCurve") or [])[-1500:])
        return out

    def push_phase(self, phase):
        self._phase = phase
        self.upload(force=True)

    def upload(self, force=False):
        if not force and time.time() - self.last_status < 60:   # 대시보드가 이 문서를 실시간으로 받음 → 60초마다(읽기 한도 절약)
            return
        self.last_status = time.time()
        if self.live:
            try:
                self._exsnap = self.live.snapshot()
                self._exsnap.pop("err", None)
                hist = self.state.setdefault("balHist", [])              # 총자산(지갑+미실현) 30분마다 기록, 7일치
                eq = round((self._exsnap.get("balance") or 0) + (self._exsnap.get("upnl") or 0), 3)
                if not hist or time.time() * 1000 - hist[-1][0] >= 30 * 60 * 1000:
                    hist.append([int(time.time() * 1000), eq])
                    del hist[:-336]
                self.adopt_orphans()
            except Exception as e:
                self._exsnap = dict(getattr(self, "_exsnap", None) or {}, err=str(e)[:120])
        data = self.view()
        try:
            h = self.cloud._auth()
            res = requests.patch(f"{cb.FS_BASE}/users/{self.cloud.uid}/status/binance",
                                 json={"fields": {k: cb.to_fs(v) for k, v in data.items()}}, headers=h, timeout=10)
            if res.status_code != 200:
                log(f"[경고] 대시보드 기록 실패 {res.status_code}")
        except Exception as e:
            log(f"[경고] 대시보드 기록 실패: {e}")
        if cb.REPORT_DIR:
            try:
                os.makedirs(cb.REPORT_DIR, exist_ok=True)
                rep = dict(data)
                rep["tradeLog"] = self.state["tradeLog"]
                rep["ruleBook"] = list(self.state["ruleBook"].values())[-80:]
                rep["savedAt"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
                rep["aiDecisions"] = self.state.get("aiDecisions") or {}        # 화면용은 최근 40건, 보고서에는 전부
                rep["score"] = self.state.get("score") or {}                    # 기록 전용: 시장 몫을 뺀 손익 누적(보고서에만)
                rep["trialBook"] = self.state.get("trialBook") or {}            # 기록 전용: 시험한 규칙 수
                rep["mkt"] = {k: v for k, v in (self.state.get("mkt") or {}).items() if k != "px"}
                tmp = os.path.join(cb.REPORT_DIR, "binance_report.json.tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(rep, f, ensure_ascii=False, indent=1)
                os.replace(tmp, os.path.join(cb.REPORT_DIR, "binance_report.json"))
                self.bridge_report()
            except Exception:
                pass

    def bridge_report(self):
        """업비트 봇이 종료돼 report.json 이 멈춰 있으면, AI 점검이 예전 위치에서도 승인·요청을 읽을 수 있게 같은 이름으로 적어 둠.
        업비트 봇이 살아서 그 파일을 쓰고 있으면(10분 안에 바뀜) 건드리지 않음. 업비트 마지막 보고서는 upbit_last_report.json 으로 보관"""
        if not (self.bridge_on() and self.state.get("bridgeInit")):
            return
        path = os.path.join(cb.REPORT_DIR, "report.json")
        mine = False
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    mine = bool(json.load(f).get("upbitRetired"))
            except Exception:
                mine = False
            if not mine:
                if time.time() - os.path.getmtime(path) < BRIDGE_STALE_SEC:
                    return                                        # 업비트 봇이 아직 쓰는 중
                keep = os.path.join(cb.REPORT_DIR, "upbit_last_report.json")
                if not os.path.exists(keep):
                    os.replace(path, keep)
        stub = {"upbitRetired": True, "botState": "retired", "upbitMode": "off",
                "message": "업비트 자동매매 종료(2026-11-23) · 승인·요청 장부는 바이낸스 엔진이 기록 (binance_report.json 에도 같은 내용)",
                "savedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"), "updatedAt": int(time.time() * 1000),
                "aiDecisions": self.state.get("aiDecisions") or {}, "userRequests": (self.state.get("userRequests") or [])[-40:],
                "proposals": [], "positions": [], "tradeLog": []}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(stub, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    def run(self):
        uid = self.cloud.connect()
        bn = {k: v for k, v in self.cfg.get("_appSettings", {}).items() if k.startswith("BINANCE_")}
        if bn:
            log("[설정] 대시보드에서 정한 값 적용: " + ", ".join(f"{k}={v}" for k, v in bn.items()))
        log(f"시작 · {'실주문 켜짐' if self.live_on() else ('모의매매 · 남은 실보유만 정리' if self.live else '모의매매 전용(실제 주문 없음)')} · "
            f"{TF}분봉 · 모의 1회 {PAPER_USDT:.0f} USDT · 계정 {uid[:6]}…")
        self.reconcile()
        last_update = time.time()
        while True:
            if time.time() - last_update > 600:
                last_update = time.time()
                if check_update():
                    log("새 버전을 받았습니다. 다시 시작합니다")
                    sys.exit(RESTART_CODE)
            try:
                if any(k.replace("1000", "").replace("USDT", "") in cb.PROTECTED_COINS for k in self.state["strategies"]):
                    self.state["lastSelect"] = 0
                if time.time() - getattr(self, "_last_settings", 0) >= cb.APP_SETTINGS_EVERY:
                    self._last_settings = time.time()
                    try:
                        changed = cb.sync_app_settings(self.cloud, self.cfg, binance=True)
                    except Exception as e:
                        changed = False
                        log(f"[경고] 대시보드 설정 확인 실패 (매매는 계속): {str(e)[:120]}")
                    if changed:
                        log("[설정] 대시보드에서 바꾼 설정을 받았습니다 → 적용하려고 다시 시작합니다")
                        save_state(self.state)
                        sys.exit(RESTART_CODE)
                if (time.time() - self.state["lastSelect"] > RESELECT_HOURS * 3600 or not self.state["strategies"]
                        or self.state.get("style", "swing") != STYLE):
                    self.reselect()
                self.manage()
                try:
                    self.tp_run_track()                  # 관찰 전용 (실패해도 매매 영향 없음)
                except Exception as e:
                    log(f"[안내] 익절 뒤 추적 건너뜀: {type(e).__name__}: {str(e)[:80]}")
                try:
                    self.funding_track()                 # 관찰 전용 (실패해도 매매 영향 없음)
                except Exception as e:
                    log(f"[안내] 펀딩비 기록 건너뜀: {type(e).__name__}: {str(e)[:80]}")
                try:
                    self.mkt_tick()                      # 기록 전용: 시장 지표·하루 장부 (실패해도 매매 영향 없음)
                except Exception as e:
                    self.note_skip("시장 지표", e)
                try:
                    self.income_tick()                   # 기록 전용: 수수료·펀딩비 실제 내역, 읽기 전용 조회 (실패해도 매매 영향 없음)
                except Exception as e:
                    self.note_skip("수수료·펀딩비 내역", e)
                try:
                    self.trend_tick()                    # 추세 묶음 모의 — 설정을 켰을 때만, 주문 없음 (실패해도 매매 영향 없음)
                except Exception as e:
                    log(f"[안내] 추세 묶음 모의 건너뜀: {type(e).__name__}: {str(e)[:80]}")
                self.check_exchange()
                self.check_commands()
                self.check_resume()
                self.check_test_order()
                try:
                    self.ai_guard()                      # AI 방식일 때만: 24시간 총자산 낙폭 차단
                except Exception as e:
                    self.ai_warn("위험 차단 확인 실패", e)
                try:
                    self.ai_tick()                       # AI 방식일 때만: 정해진 간격으로 AI 판단 → 진입·정리
                except Exception as e:
                    self.ai_warn("이번 판단 실패(보유분의 거래소 손절은 그대로)", e)
                try:
                    self.slow_tick()                     # 느린 추세 방식일 때만: 하루 한 번 단계가 바뀐 종목 정리·진입
                except Exception as e:
                    self.slow_warn("이번 점검 실패(보유분의 거래소 손절은 그대로)", e)
                self.scan()
                self.upload()
                self.bridge_poll()
            except Exception as e:
                log(f"[경고] {type(e).__name__}: {e}")
                time.sleep(20)
            for _ in range(max(1, 20 // CMD_POLL_SEC)):         # 쉬는 20초 사이에도 대응 명령은 10초마다 확인
                time.sleep(CMD_POLL_SEC)
                try:
                    self.check_commands()
                except Exception as e:
                    log(f"[경고] 대응 명령 처리 오류: {type(e).__name__}: {str(e)[:120]}")


CB_UPDATE_URL = UPDATE_URL.replace("binance_bot.py", "chamdom_bot.py")
HERE = os.path.dirname(os.path.abspath(__file__))
CB_NEEDS = ("load_config", "Cloud", "settings_view", "sync_app_settings", "disable_quick_edit", "random_spec", "CONDITION_POOL")


def standalone():
    """바이낸스 전용 폴더(업비트 봇 start_bot.bat 이 없는 폴더, 예: 지인 PC C:\\chamdom_binance)인지.
    전용 폴더에서는 아무도 chamdom_bot.py 를 실행하지 않으므로 바이낸스 엔진이 그 공용 파일도 최신(main)으로 맞춤.
    업비트 봇과 같은 폴더에서 업비트 봇이 돌고 있으면 그 봇이 직접 갱신하므로 건드리지 않음"""
    return not os.path.exists(os.path.join(HERE, "start_bot.bat"))


UPBIT_QUIET_MIN = 30
_OWNER = None


def owner_pc():
    """운영자(ROLE=owner) PC 인지 — 설정을 못 읽으면 False(= 기존 동작 그대로)"""
    global _OWNER
    if _OWNER is None:
        try:
            _OWNER = cb.load_config().get("ROLE", "owner") == "owner"
        except BaseException:
            _OWNER = False
    return _OWNER


def upbit_quiet():
    """같은 폴더의 업비트 봇이 조용한지(기록·장부 파일이 30분 넘게 그대로). 11-23 운영자 업비트 종료 뒤에는 그 봇이 꺼져 있거나
    종료 대기라 아무도 공용 파일(chamdom_bot.py)을 최신으로 맞추지 않음 → 운영자 PC에서 조용하면 바이낸스 엔진이 대신 받음.
    업비트 봇이 살아 움직이는 동안(예전 코드로 거래 중)에는 건드리지 않음 — 그 봇이 스스로 새 버전을 받아야 종료 대기로 넘어감"""
    newest = 0.0
    for name in ("bot.log", "bot_state.json"):
        try:
            newest = max(newest, os.path.getmtime(os.path.join(HERE, name)))
        except OSError:
            pass
    return time.time() - newest > UPBIT_QUIET_MIN * 60


def cb_mtime():
    try:
        return os.path.getmtime(os.path.join(HERE, "chamdom_bot.py"))
    except OSError:
        return 0.0


CB_MTIME = cb_mtime()                   # 시작할 때 읽어 들인 공용 파일 시각 — 그 뒤 파일이 바뀌면 다시 시작해서 새 내용을 씀


def _update_file(url, path, marker, name):
    try:
        r = requests.get(url, params={"t": int(time.time())}, timeout=15)
        if r.status_code != 200:
            return False
        new = r.content.decode("utf-8").replace("\r\n", "\n")
        cur = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cur = f.read().replace("\r\n", "\n")
        if new == cur or marker not in new:
            return False
        compile(new, name, "exec")
        with open(path + ".new", "w", encoding="utf-8", newline="\n") as f:
            f.write(new)
        os.replace(path + ".new", path)
        return True
    except Exception:
        return False


def check_update():
    changed = _update_file(UPDATE_URL, os.path.abspath(__file__), "바이낸스 선물 엔진", "binance_bot.py")
    if standalone() or (owner_pc() and upbit_quiet()):
        changed = _update_file(CB_UPDATE_URL, os.path.join(HERE, "chamdom_bot.py"), "def load_config", "chamdom_bot.py") or changed
    if not changed and cb_mtime() != CB_MTIME:                  # 업비트 봇 쪽에서 공용 파일을 새로 받았으면 엔진도 다시 시작해 맞춤
        changed = True
    return changed


if __name__ == "__main__":
    missing = [n for n in CB_NEEDS if not hasattr(cb, n)]
    if missing:                                         # 공용 파일(chamdom_bot.py)이 옛 버전 — 예: 지인용 업비트 봇(stable) 폴더에 넣은 경우
        if check_update():                              # 전용 폴더이거나, 운영자 PC에서 업비트 봇이 조용하면 공용 파일도 받음
            print("새 파일을 받았습니다. 다시 시작합니다.")
            sys.exit(RESTART_CODE)
        print("[설치 위치 확인 필요] 이 폴더의 chamdom_bot.py 가 옛 버전이라 바이낸스 엔진을 시작할 수 없습니다.\n"
              "  → 업비트 봇 폴더가 아니라 별도 폴더(예: C:\\chamdom_binance)에 바이낸스 설치 파일을 풀어서 실행하세요.\n"
              "  → 없는 항목: " + ", ".join(missing) + "\n10분 뒤 다시 확인합니다. (이 창은 닫아도 됩니다)", flush=True)
        time.sleep(600)
        sys.exit(RESTART_CODE)
    cb.disable_quick_edit()
    if check_update():
        sys.exit(RESTART_CODE)
    try:
        Engine().run()
    except KeyboardInterrupt:
        log("종료")

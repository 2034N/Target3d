"""
=====================================================================
Marketstructure1.py - v190 (MSTT-CLEAN + XPERP-KLINE-FIX)
OKX X-Perps tradingbot - Market Structure Target Tracker (MSTT, 5m)

v190 wijzigingen (MSTT-strategielogica ongewijzigd t.o.v. v188):
  - K-line fetch: X-Perps worden uitsluitend als instType=FUTURES met
    ruleType=xperp ontdekt; het REST-instId komt voort uit de
    instrumenten-discovery (bv. BTC-USD_UM_XPERP-310404) in plaats van
    een geraden symbol zonder numeriek contract-suffix.
  - fetch_ohlcv: volledige after/before-paginering (/market/candles en
    /market/history-candles) tot minimaal 60 candles (nodig voor de
    1H-HTF); de K-line API-retour (code/msg/data_len) wordt bewaard
    als meta.
  - fetch_mstt_htf: diagnostische logging met API-retourcode, msg en
    data_len per coin/timeframe.

Deze build is een opgeschoonde versie (v188):
  - SL: puur ATR-gebaseerd (MSTT SL ATR Multi x ATR); bij handmatige
    orders een pure ATR-SL. Geen SMC-zones, geen GF-fallback-SL.
  - TP: MSTT-ladder - TP1 = 4xATR (33%, SL naar break-even met
    kostenbuffer + min-winst), TP2 = 8xATR (33%), TP3 = 12xATR (rest,
    vast doel).
  - Verwijderd t.o.v. eerdere versies: SMC 30m zone-detectie en
    zone-SL, EMA200-30M trendfilter, Stochastic 4H trendfilter,
    ATR-filter 1H, TP-zone-cap, GF-fallback-SL, counter-signal exit,
    early-BE, time-stop ENV-variabelen en de (uitgeschakelde)
    trailing stop.
  - Behouden: BE-SL na TP1 met kostenbuffer + min-winst
    (MIN_NET_PROFIT_PCT, PROFIT_MARGIN_PCT), MACD-expansiefilter,
    OKX-executie (OCO, amend, reconcile-safety), dagstop, sizing,
    bar-close anti-repaint en het volledige dashboard.
=====================================================================
"""

import socket as _socket_mod
import os as _os_mod
import time as _time_mod
import random as _random_mod

# =====================================================================
# v176 FIX 3: DNS-RESILIENCE ("last good" resolv-cache)
#   - Elke geslaagde getaddrinfo voor een host:port wordt gecachte.
#   - Bij een DNS-hik (Errno 11001 getaddrinfo failed) wordt de laatste
#     bekende goed werkende IPv4-antworde gehergebruikt in plaats van
#     meteen te falen. TLS/SNI blijft intact (hostname wordt gewoon
#     meegestuurd, alleen het IP komt uit de cache).
#   - Zet OKX_DNS_PIN_FALLBACK=0 om dit uit te schakelen.
# =====================================================================
OKX_DNS_PIN_FALLBACK = _os_mod.getenv("OKX_DNS_PIN_FALLBACK", "1").lower() == "true"
_DNS_LAST_GOOD = {}

_orig_gai = _socket_mod.getaddrinfo
def _ipv4_only_gai(host, port, family=0, type=0, proto=0, flags=0):
    key = (host, port)
    try:
        res = _orig_gai(host, port, _socket_mod.AF_INET, type, proto, flags)
        if res:
            _DNS_LAST_GOOD[key] = res
        return res
    except Exception:
        if OKX_DNS_PIN_FALLBACK:
            cached = _DNS_LAST_GOOD.get(key)
            if cached:
                return list(cached)
        try:
            return _orig_gai(host, port, family, type, proto, flags)
        except Exception:
            if OKX_DNS_PIN_FALLBACK:
                cached = _DNS_LAST_GOOD.get(key)
                if cached:
                    return list(cached)
            raise
_socket_mod.getaddrinfo = _ipv4_only_gai

_orig_create_conn = _socket_mod.create_connection
def _ipv4_create_connection(address, *args, **kwargs):
    host, port = address[0], address[1]
    try:
        return _orig_create_conn((host, port, 0, 0), *args, **kwargs)
    except Exception:
        return _orig_create_conn(address, *args, **kwargs)
_socket_mod.create_connection = _ipv4_create_connection

import os
import sys
import io
import time
import json
import re
import hmac
import base64
import hashlib
import logging
import threading
import traceback
import warnings
import subprocess
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, asdict, field
from typing import Optional, List, Dict, Tuple, Any
from urllib.parse import urlencode

import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle, FancyArrowPatch

try:
    from zoneinfo import ZoneInfo
    AMS_TZ = ZoneInfo("Europe/Amsterdam")
except Exception:
    AMS_TZ = timezone(timedelta(hours=1))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    print("Installeer python-dotenv: pip install python-dotenv")
    sys.exit(1)

try:
    import requests
except ImportError:
    print("Installeer requests: pip install requests")
    sys.exit(1)

try:
    import websocket
    from websocket import WebSocketApp
    HAS_WEBSOCKET = True
except ImportError:
    websocket = None
    WebSocketApp = None
    HAS_WEBSOCKET = False

import dash
from dash import dcc, html, dash_table
from dash.dependencies import Input, Output, State

try:
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots
    HAS_PLOTLY = True
except Exception:
    go = None
    make_subplots = None
    HAS_PLOTLY = False

warnings.filterwarnings("ignore")

logging.getLogger("websocket").setLevel(logging.CRITICAL)
logging.getLogger("websocket-client").setLevel(logging.CRITICAL)
logging.getLogger("websockets").setLevel(logging.CRITICAL)
logging.getLogger("werkzeug").setLevel(logging.ERROR)
logging.getLogger("dash").setLevel(logging.ERROR)
logging.getLogger("urllib3").setLevel(logging.ERROR)


_MPL_LOCK = threading.RLock()


class _AMSFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=AMS_TZ)
        return dt.strftime(datefmt or "%H:%M:%S")


_handler = logging.StreamHandler()
_handler.setFormatter(_AMSFormatter(fmt="%(asctime)s | %(levelname)s | %(message)s",
                                     datefmt="%H:%M:%S"))
logging.basicConfig(level=logging.INFO, handlers=[_handler])

log = logging.getLogger("bot-v176-single-1h")
log.setLevel(logging.INFO)


def ams_now() -> datetime:
    return datetime.now(AMS_TZ)


def ams_str(fmt: str = "%H:%M:%S") -> str:
    return ams_now().strftime(fmt)


# =====================================================================
# v176 FIX 1: LOG-DEDUPLICATIE (geen 8x dezelfde fout in 1 seconde)
#   - Identieke fouten (zelfde key) worden binnen NET_LOG_DEDUP_SEC
#     slechts 1x gelogd; de rest wordt geteld en periodiek samengevat.
#   - Na herstel wordt 1x een "hersteld"-regel gelogd.
# =====================================================================
NET_LOG_DEDUP_SEC = float(_os_mod.getenv("NET_LOG_DEDUP_SEC", "300"))


class NetworkLogDedup:
    def __init__(self, window_sec: float = NET_LOG_DEDUP_SEC):
        self._window = max(30.0, float(window_sec))
        self._lock = threading.RLock()
        self._state: Dict[str, Dict[str, Any]] = {}

    def error(self, key: str, msg: str):
        now = time.time()
        with self._lock:
            st = self._state.get(key)
            if st is None or (now - st["last_log"]) >= self._window:
                suppressed = st["suppressed"] if st else 0
                first = st["first_seen"] if st else now
                if st is not None and suppressed > 0:
                    dur = now - first
                    log.error(
                        f"{msg} [dedup: {suppressed}x gelijke fouten in de afgelopen "
                        f"{dur:.0f}s, eenmalig samengevat]")
                else:
                    log.error(msg)
                self._state[key] = {"last_log": now, "first_seen": now, "suppressed": 0}
            else:
                st["suppressed"] += 1

    def recovered(self, key: str, ok_msg: str):
        now = time.time()
        with self._lock:
            st = self._state.pop(key, None)
        if st and (now - st["last_log"]) >= 5.0 and st["suppressed"] > 0:
            log.info(f"{ok_msg} [hersteld; {st['suppressed']}x fouten waren onderdrukt]")

    def summary(self) -> Dict[str, int]:
        with self._lock:
            return {k: int(v["suppressed"]) for k, v in self._state.items()
                    if v["suppressed"] > 0}


NET_DEDUP = NetworkLogDedup()


# =====================================================================
# CONFIG
# =====================================================================
def _env_clean(name: str, default: str = "") -> str:
    v = os.getenv(name, default)
    if v is None:
        return default
    return v.strip()


def _env_strip_quotes(name: str, default: str = "") -> str:
    v = _env_clean(name, default)
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        v = v[1:-1]
    return v.strip()


OKX_API_KEY        = _env_strip_quotes("OKX_API_KEY", "")
OKX_API_SECRET     = _env_strip_quotes("OKX_API_SECRET", "")
OKX_API_PASSPHRASE = _env_strip_quotes("OKX_API_PASSPHRASE", "")
OKX_REGION         = _env_clean("OKX_REGION", "EEA").upper()
OKX_SIMULATED      = _env_clean("OKX_SIMULATED", "0")

USE_WEBSOCKET = _env_clean("USE_WEBSOCKET", "True").lower() == "true"
STATE_FILE    = _env_clean("STATE_FILE", "bot_state_mstt.json")

PAPER_START_USDC = float(_env_clean("PAPER_START_USDC", "150"))

ALLOW_LIVE_SHORT   = _env_clean("ALLOW_LIVE_SHORT", "True").lower() == "true"
ALLOW_LIVE_MARGIN  = _env_clean("ALLOW_LIVE_MARGIN", "True").lower() == "true"
RISK_PER_TRADE_PCT = float(_env_clean("RISK_PER_TRADE_PCT", "0.005"))   # v46: 0,5% i.p.v. 1%
MAX_OPEN_POSITIONS = int(_env_clean("MAX_OPEN_POSITIONS", "4"))
DAILY_STOP_LOSS    = float(_env_clean("DAILY_STOP_LOSS", "0.03"))
DEFAULT_LEVERAGE   = int(_env_clean("DEFAULT_LEVERAGE", "2"))
MAX_LEVERAGE_HARD  = int(_env_clean("MAX_LEVERAGE_HARD", "10"))

PARTIAL_TP_ENABLED     = _env_clean("PARTIAL_TP_ENABLED", "True").lower() == "true"
PARTIAL_TP_FRACTION_1  = float(_env_clean("PARTIAL_TP_FRACTION_1", "0.33"))
PARTIAL_TP_FRACTION_2  = float(_env_clean("PARTIAL_TP_FRACTION_2", "0.33"))

MIN_PARTIAL_SPLIT_SIZE = max(1, int(_env_clean("MIN_PARTIAL_SPLIT_SIZE", "4")))


# v178: break-even-SL met kostenbuffer na TP1
BE_SL_AFTER_TP1_ENABLED      = _env_clean("BE_SL_AFTER_TP1_ENABLED", "True").lower() == "true"
BE_SL_EXTRA_BUFFER_PCT_ENV   = float(_env_clean("BE_SL_EXTRA_BUFFER_PCT", "0"))
BE_SL_INCLUDE_PROFIT_MARGIN  = _env_clean("BE_SL_INCLUDE_PROFIT_MARGIN", "True").lower() == "true"
BE_SL_MAX_ATTEMPTS           = int(_env_clean("BE_SL_MAX_ATTEMPTS", "5"))

# v46: bar-close gating (repaint-fix)
ENTRY_ONLY_AFTER_CLOSE       = _env_clean("ENTRY_ONLY_AFTER_CLOSE", "True").lower() == "true"
CANDLE_CLOSE_WINDOW_SEC      = int(_env_clean("CANDLE_CLOSE_WINDOW_SEC", "120"))   # v186: 240 -> 600 (meer tijd om verse analyse te verhandelen)

RESET_DAILY_STOP_ON_START = _env_clean("RESET_DAILY_STOP_ON_START", "True").lower() == "true"

COOLDOWN_SEC = int(_env_clean("COOLDOWN_SEC", "300"))   # v186: 1800 -> 900 (sneller herkansingen, dagstop blijft)
MSTT_SETUP_MAX_AGE_BARS = int(_env_clean("MSTT_SETUP_MAX_AGE_BARS", "1"))   # v186: 8 -> 12 (consistent met ruimer entry-venster)

# v175: entry EXACT op de driehoek-candle (bar 0). Geen latere bars toegestaan.
ENTRY_BAR_MIN = int(_env_clean("ENTRY_BAR_MIN", "0"))
ENTRY_BAR_MAX = int(_env_clean("ENTRY_BAR_MAX", "0"))          # v186: 3 -> 6 (driehoek blijft langer bruikbaar)
GF_TOUCH_EXIT_ONLY = _env_clean("GF_TOUCH_EXIT_ONLY", "False").lower() == "true"

CORRELATION_MAX_SAME_DIRECTION = int(_env_clean("CORRELATION_MAX_SAME_DIRECTION", "3"))
ONLY_ONE_DIRECTION_AT_A_TIME   = _env_clean("ONLY_ONE_DIRECTION_AT_A_TIME", "False").lower() == "true"

FEE_RATE_ENV = float(_env_clean("FEE_RATE", "0.0002"))
MIN_NET_PROFIT_PCT_ENV = float(_env_clean("MIN_NET_PROFIT_PCT", "0.0005"))
PSAR_FLIP_LOOKBACK_ENV = int(_env_clean("PSAR_FLIP_LOOKBACK", "20"))

RISK_REWARD_ENV = float(_env_clean("RISK_REWARD", "1.5"))

GF_LENGTH_ENV = int(_env_clean("GF_LENGTH", "25"))
GF_POLES_ENV  = int(_env_clean("GF_POLES", "5"))
GF_STD_LENGTH_ENV = int(_env_clean("GF_STD_LENGTH", "10"))
GF_STD_DEV_ENV    = float(_env_clean("GF_STD_DEV", "1.0"))
GF_KAMA_FAST_END_ENV = float(_env_clean("GF_KAMA_FAST_END", "0.666"))
GF_KAMA_SLOW_END_ENV = float(_env_clean("GF_KAMA_SLOW_END", "0.0645"))
GF_AMA_FAST_ENV = int(_env_clean("GF_AMA_FAST", "2"))
GF_AMA_SLOW_ENV = int(_env_clean("GF_AMA_SLOW", "30"))
GF_SIGNAL_LOOKBACK_ENV = int(_env_clean("GF_SIGNAL_LOOKBACK", "6"))   # v172: vast 6

# =====================================================================
# v187 (MSTT48): MARKET STRUCTURE TARGET TRACKER (MarkitTick) SETTINGS
# Vervangt de STDFN/GF-indicator volledig. Timeframe 5m, HTF = 1H.
# Inputs (indicator): Swing Length 5, Show BOS Line, Show Labels,
# Auto-Invalidate, Show Entry/SL/TP, SL ATR 2, TP1 4, TP2 8, TP3 12,
# ATR Length 14.
# =====================================================================
MSTT_SWING_LENGTH        = max(2, int(_env_clean("MSTT_SWING_LENGTH", "5")))
MSTT_ATR_LENGTH          = max(2, int(_env_clean("MSTT_ATR_LENGTH", "14")))
MSTT_SL_ATR_MULT         = float(_env_clean("MSTT_SL_ATR_MULT", "2.0"))
MSTT_TP1_ATR_MULT        = float(_env_clean("MSTT_TP1_ATR_MULT", "4.0"))
MSTT_TP2_ATR_MULT        = float(_env_clean("MSTT_TP2_ATR_MULT", "8.0"))
MSTT_TP3_ATR_MULT        = float(_env_clean("MSTT_TP3_ATR_MULT", "12.0"))
# Golden Rule: HTF en LTF zelfde richting -> EXTENDED (2/4/8/12).
# Conflict (HTF tegengesteld) -> DEFAULT-modus: reset naar default settings,
# kleine targets (uitsluitend TP1). ENV-overridable.
MSTT_DEFAULT_SL_ATR_MULT  = float(_env_clean("MSTT_DEFAULT_SL_ATR_MULT", "2.0"))
MSTT_DEFAULT_TP1_ATR_MULT = float(_env_clean("MSTT_DEFAULT_TP1_ATR_MULT", "4.0"))
# HTF (hogere timeframe) voor trend-richting en RSI
MSTT_HTF_TF              = _env_clean("MSTT_HTF_TF", "1H")
MSTT_HTF_RSI_PERIOD      = max(2, int(_env_clean("MSTT_HTF_RSI_PERIOD", "14")))
MSTT_HTF_RSI_BUY_MIN     = float(_env_clean("MSTT_HTF_RSI_BUY_MIN", "40.0"))
MSTT_HTF_RSI_SELL_MAX    = float(_env_clean("MSTT_HTF_RSI_SELL_MAX", "40.0"))
# LTF (5m) RSI-filters
MSTT_LTF_RSI_PERIOD      = max(2, int(_env_clean("MSTT_LTF_RSI_PERIOD", "14")))
MSTT_LTF_RSI_BUY_MIN     = float(_env_clean("MSTT_LTF_RSI_BUY_MIN", "60.0"))
MSTT_LTF_RSI_SELL_MAX    = float(_env_clean("MSTT_LTF_RSI_SELL_MAX", "40.0"))
# Sell-strategie: transcript noemt alleen HTF-RSI < 40. LTF-RSI-filter voor
# sell is de gespiegelde variant (eerst backtesten); ENV uitschakelbaar.
MSTT_SELL_LTF_RSI_ENABLED = _env_clean("MSTT_SELL_LTF_RSI_ENABLED", "True").lower() == "true"
# Entry alleen op de BOS-candle zelf (bar 0, na candle-close) tenzij anders
# ingesteld (leeftijd van de BOS-setup in bars).
MSTT_ENTRY_MAX_AGE_BARS  = max(0, int(_env_clean("MSTT_ENTRY_MAX_AGE_BARS", "0")))
# Auto-Invalidate: setup vervalt zodra de prijs terugsluit door het BOS-niveau
MSTT_AUTO_INVALIDATE     = _env_clean("MSTT_AUTO_INVALIDATE", "True").lower() == "true"
# Vereist bullish/bearish candle bij entry (candle sluit boven/onder de BOS-lijn)
MSTT_REQUIRE_DIR_CANDLE  = _env_clean("MSTT_REQUIRE_DIR_CANDLE", "True").lower() == "true"

MACD_HIST_EXPANDING_ENABLED = _env_clean("MACD_HIST_EXPANDING_ENABLED", "False").lower() == "true"
# v180: MACD-expansie over meerder bars meten (minder ruis dan 1-bar vergelijking)
MACD_EXPAND_LOOKBACK = int(_env_clean("MACD_EXPAND_LOOKBACK", "2"))   # v186: 3 -> 2 (expansie sneller bevestigd)
# v180: MACD-hist vlakheidstolerantie: hist moet met minimaal FLAT_TOL * ATR-frac
# groeien; hier als fractie van |hist| gemiddelde, 0.0 = strenge eis
MACD_EXPAND_MIN_DELTA = float(_env_clean("MACD_EXPAND_MIN_DELTA", "0.0"))

DYN_SLIPPAGE_ENABLED       = _env_clean("DYN_SLIPPAGE_ENABLED", "True").lower() == "true"
DYN_SLIPPAGE_BOOK_DEPTH    = int(_env_clean("DYN_SLIPPAGE_BOOK_DEPTH", "5"))
DYN_SLIPPAGE_TTL_SEC       = int(_env_clean("DYN_SLIPPAGE_TTL_SEC", "60"))
DYN_SLIPPAGE_MIN_PCT       = float(_env_clean("DYN_SLIPPAGE_MIN_PCT", "0.0001"))
DYN_SLIPPAGE_MAX_PCT       = float(_env_clean("DYN_SLIPPAGE_MAX_PCT", "0.0050"))
DYN_SLIPPAGE_SAFETY_MULT   = float(_env_clean("DYN_SLIPPAGE_SAFETY_MULT", "1.5"))

MARGIN_MODE_DEFAULT = _env_clean("MARGIN_MODE", "isolated").lower()
MARGIN_LEVERAGE_DEFAULT = DEFAULT_LEVERAGE
MARGIN_LEVERAGE_MAX = MAX_LEVERAGE_HARD

RECONCILE_ON_STARTUP = _env_clean("RECONCILE_ON_STARTUP", "True").lower() == "true"
# v189 LIVE-FIX: default UIT tot reconcile aantoonbaar schoon is.
# Zet ADOPT_ORPHANS=1 om het adopteren van onbekende OKX-posities weer aan te zetten.
ADOPT_ORPHANS = _env_clean("ADOPT_ORPHANS", "False").lower() in ("1", "true", "yes")
CLEANUP_DANGLING_ALGO = _env_clean("CLEANUP_DANGLING_ALGO", "True").lower() == "true"
# v175: aantal opeenvolgende GESLAAGDE lege posities-fetches voordat een
# lokaal-alleen positie als extern wordt gesloten (beschermt tegen timeouts)
RECONCILE_EMPTY_CONFIRM = int(_env_clean("RECONCILE_EMPTY_CONFIRM", "3"))

# v47: max aantal candles dat paginated wordt opgehaald (TradingView-
# alignering van de recursieve filters vereist lange historie)
HISTORY_BARS_MAX = int(_env_clean("HISTORY_BARS_MAX", "1500"))


class Config:
    def __init__(self):
        self.BASE_COINS = ["ETH", "AAVE", "APE", "SOL", "ADA", "AVAX", "XRP", "LINK"]
        self.QUOTE = "USD"
        self.WS_SYMBOLS = {c: f"{c}-USD_UM_XPERP" for c in self.BASE_COINS}
        self.REST_SYMBOLS = {c: [] for c in self.BASE_COINS}
        self.PRICE_DECIMALS = {
            "BTC": 2, "ETH": 2, "AAVE": 2, "APE": 3,
            "SOL": 2, "ADA": 4, "AVAX": 2, "XRP": 4, "LINK": 2,
        }

        self.AUTO_TRADE_DEFAULT = True
        # v187 (MSTT48): 1H -> 5m (Market Structure Target Tracker draait op 5m)
        self.TF = "5m"
        self.MSTT_HTF_TF = MSTT_HTF_TF   # hogere timeframe voor trend/RSI (1H)

        # ---- v187: Market Structure Target Tracker (MarkitTick) ----
        self.MSTT_SWING_LENGTH = MSTT_SWING_LENGTH            # Swing Length 5
        self.MSTT_ATR_LENGTH = MSTT_ATR_LENGTH                # ATR Length 14
        self.MSTT_SL_ATR_MULT = max(0.1, MSTT_SL_ATR_MULT)    # SL ATR Multi 2
        self.MSTT_TP1_ATR_MULT = max(0.1, MSTT_TP1_ATR_MULT)  # TP1 ATR Multi 4
        self.MSTT_TP2_ATR_MULT = max(0.1, MSTT_TP2_ATR_MULT)  # TP2 ATR Multi 8
        self.MSTT_TP3_ATR_MULT = max(0.1, MSTT_TP3_ATR_MULT)  # TP3 ATR Multi 12
        self.MSTT_DEFAULT_SL_ATR_MULT = max(0.1, MSTT_DEFAULT_SL_ATR_MULT)
        self.MSTT_DEFAULT_TP1_ATR_MULT = max(0.1, MSTT_DEFAULT_TP1_ATR_MULT)
        self.MSTT_HTF_RSI_PERIOD = MSTT_HTF_RSI_PERIOD
        self.MSTT_HTF_RSI_BUY_MIN = MSTT_HTF_RSI_BUY_MIN      # HTF RSI > 40 (buy)
        self.MSTT_HTF_RSI_SELL_MAX = MSTT_HTF_RSI_SELL_MAX    # HTF RSI < 40 (sell)
        self.MSTT_LTF_RSI_PERIOD = MSTT_LTF_RSI_PERIOD
        self.MSTT_LTF_RSI_BUY_MIN = MSTT_LTF_RSI_BUY_MIN      # LTF RSI > 60 (buy)
        self.MSTT_LTF_RSI_SELL_MAX = MSTT_LTF_RSI_SELL_MAX    # LTF RSI < 40 (sell, gespiegeld)
        self.MSTT_SELL_LTF_RSI_ENABLED = MSTT_SELL_LTF_RSI_ENABLED
        self.MSTT_ENTRY_MAX_AGE_BARS = max(0, MSTT_ENTRY_MAX_AGE_BARS)
        self.MSTT_AUTO_INVALIDATE = MSTT_AUTO_INVALIDATE
        self.MSTT_REQUIRE_DIR_CANDLE = MSTT_REQUIRE_DIR_CANDLE
        self.MSTT_SIGNAL_LOOKBACK = max(1, MSTT_ENTRY_MAX_AGE_BARS + 1)

        self.RSI_PERIOD = 30
        self.RSI_MIDDLE = 50.0
        # v46: RSI_UPPER (70) / RSI_LOWER (30) verwijderd - filterlogica uitsluitend op RSI_MIDDLE
        self.MACD_HTF_FAST = 24
        self.MACD_HTF_SLOW = 52
        self.MACD_HTF_SIG = 9
        self.PSAR_AF = 0.02
        self.PSAR_MAX = 0.2
        self.PSAR_FLIP_LOOKBACK = PSAR_FLIP_LOOKBACK_ENV

        self.GF_LENGTH = GF_LENGTH_ENV
        self.GF_POLES = GF_POLES_ENV
        self.GF_STD_LENGTH = GF_STD_LENGTH_ENV
        self.GF_STD_DEV = GF_STD_DEV_ENV
        self.GF_KAMA_FAST_END = float(np.clip(GF_KAMA_FAST_END_ENV, 0.01, 1.0))
        self.GF_KAMA_SLOW_END = float(np.clip(GF_KAMA_SLOW_END_ENV, 0.001, 1.0))
        if self.GF_KAMA_SLOW_END >= self.GF_KAMA_FAST_END:
            self.GF_KAMA_SLOW_END = min(self.GF_KAMA_SLOW_END, self.GF_KAMA_FAST_END / 2.0)
        self.GF_AMA_FAST = max(1, GF_AMA_FAST_ENV)
        self.GF_AMA_SLOW = max(self.GF_AMA_FAST, GF_AMA_SLOW_ENV)
        self.GF_SIGNAL_LOOKBACK = max(2, GF_SIGNAL_LOOKBACK_ENV)        
        self.MSTT_SETUP_MAX_AGE_BARS = max(1, MSTT_SETUP_MAX_AGE_BARS)
        self.ENTRY_BAR_MIN = max(0, ENTRY_BAR_MIN)
        self.ENTRY_BAR_MAX = max(self.ENTRY_BAR_MIN, ENTRY_BAR_MAX)
        # v172: entry-venster ENTRY_BAR_MIN..ENTRY_BAR_MAX configureerbaar

        self.GF_TOUCH_EXIT_ONLY = GF_TOUCH_EXIT_ONLY


        self.MACD_HIST_EXPANDING_ENABLED = MACD_HIST_EXPANDING_ENABLED
        # v180
        self.MACD_EXPAND_LOOKBACK = max(1, MACD_EXPAND_LOOKBACK)
        self.MACD_EXPAND_MIN_DELTA = max(0.0, MACD_EXPAND_MIN_DELTA)

        self.PARTIAL_TP_ENABLED    = PARTIAL_TP_ENABLED
        self.PARTIAL_TP_FRACTION_1 = float(np.clip(PARTIAL_TP_FRACTION_1, 0.0, 0.9))
        self.PARTIAL_TP_FRACTION_2 = float(np.clip(PARTIAL_TP_FRACTION_2, 0.0,
                                                   1.0 - self.PARTIAL_TP_FRACTION_1))

        self.RISK_PER_TRADE_PCT = RISK_PER_TRADE_PCT
        # v189: RISK-OVERRIDE per coin. AVAX=3.0% is bewust behouden maar nu
        # overschrijfbaar via env: RISK_OVERRIDE_AVAX=0.03 (fractie van equity).
        # NB: 3% per trade is hoog - verlaag (bv. 0.01) als dat niet gewenst is.
        self.RISK_PER_TRADE_PCT_PER_COIN: Dict[str, float] = {
            "AVAX": float(_env_clean("RISK_OVERRIDE_AVAX", "0.03")),
        }

        self.MAX_POSITIONS = MAX_OPEN_POSITIONS
        self.MAX_DAILY_LOSS_PCT = DAILY_STOP_LOSS
        self.MIN_EQUITY_USDC = 10.0
        self.RISK_REWARD = RISK_REWARD_ENV
        self.CORRELATION_MAX_SAME_DIRECTION = CORRELATION_MAX_SAME_DIRECTION
        self.ONLY_ONE_DIRECTION_AT_A_TIME = ONLY_ONE_DIRECTION_AT_A_TIME

        self.GF_SL_BUFFER_PCT = 0.0
        # v49: SL mag maximaal 10% van de entry afliggen - voor ALLE coins.
        # Te verre SL's worden GEKLEMD naar 10% i.p.v. geblokkeerd.
        self.SL_ABS_MAX_DISTANCE_PCT = 0.10
        self.SL_ATR_MAX_MULT = 2.0

        self.FEE_RATE = FEE_RATE_ENV
        self.MIN_NET_PROFIT_PCT = MIN_NET_PROFIT_PCT_ENV
        self.PROFIT_MARGIN_PCT  = 0.002


        # v178: break-even-SL met kostenbuffer na TP1
        self.BE_SL_AFTER_TP1_ENABLED = BE_SL_AFTER_TP1_ENABLED
        self.BE_SL_EXTRA_BUFFER_PCT = max(0.0, BE_SL_EXTRA_BUFFER_PCT_ENV)
        self.BE_SL_INCLUDE_PROFIT_MARGIN = BE_SL_INCLUDE_PROFIT_MARGIN
        self.BE_SL_MAX_ATTEMPTS = max(1, BE_SL_MAX_ATTEMPTS)

        # v182: 1H ATR-volatiliteitsfilter

        # v46: bar-close gating (repaint-fix)
        self.ENTRY_ONLY_AFTER_CLOSE = ENTRY_ONLY_AFTER_CLOSE
        self.CANDLE_CLOSE_WINDOW_SEC = max(30, CANDLE_CLOSE_WINDOW_SEC)
        # v47: 300 i.p.v. 40 - de recursieve N-Pole-GF-startup moet volledig
        # geconvergeerd zijn voordat signalen worden gegenereerd (gelijk aan
        # TradingView, die over duizenden bars rekent)
        self.GF_WARMUP_BARS = max(20, int(_env_clean("GF_WARMUP_BARS", "300")))

        # v46: risico schalen bij lage RR i.p.v. weigeren
        self.RISK_SCALE_ON_LOW_RR_ENABLED = _env_clean(
            "RISK_SCALE_ON_LOW_RR_ENABLED", "True").lower() == "true"
        self.RISK_SCALE_MIN_FACTOR = float(np.clip(
            float(_env_clean("RISK_SCALE_MIN_FACTOR", "0.35")), 0.1, 1.0))

        self._dynamic_contract_sizes: Dict[str, float] = {}
        self._tick_sizes: Dict[str, float] = {}

        self.TICK_SIZES = {
            "BTC": 0.1, "ETH": 0.01, "AAVE": 0.01, "APE": 0.001,
            "SOL": 0.01, "ADA": 0.0001, "AVAX": 0.01, "XRP": 0.0001, "LINK": 0.01,
        }

        self.SLIPPAGE_ETH = 0.0010
        self.SLIPPAGE_AAVE = 0.0025
        self.SLIPPAGE_APE = 0.0035
        self.SLIPPAGE_SOL = 0.0020
        self.SLIPPAGE_ADA = 0.0025
        self.SLIPPAGE_AVAX = 0.0020
        self.SLIPPAGE_XRP = 0.0025
        self.SLIPPAGE_LINK = 0.0020

        self.DYN_SLIPPAGE_ENABLED    = DYN_SLIPPAGE_ENABLED
        self.DYN_SLIPPAGE_BOOK_DEPTH = DYN_SLIPPAGE_BOOK_DEPTH
        self.DYN_SLIPPAGE_TTL_SEC    = DYN_SLIPPAGE_TTL_SEC
        self.DYN_SLIPPAGE_MIN_PCT    = DYN_SLIPPAGE_MIN_PCT
        self.DYN_SLIPPAGE_MAX_PCT    = DYN_SLIPPAGE_MAX_PCT
        self.DYN_SLIPPAGE_SAFETY_MULT = DYN_SLIPPAGE_SAFETY_MULT

        self.COOLDOWN_SEC = max(0, COOLDOWN_SEC)

        self.DASHBOARD_REFRESH_MS = 10000
        self.DASHBOARD_HOST = "127.0.0.1"
        self.DASHBOARD_PORT = int(_env_clean("DASHBOARD_PORT", "8071"))
        self.CHART_LOOKBACK_CANDLES = 100
        # v184 (STDFN54): chart tekent ALLE driehoeken (ook niet-geldige
        # flips, gedimd). True = oude weergave (alleen geldige driehoeken).
        self.CHART_ONLY_VALID_TRIANGLES = _env_clean(
            "CHART_ONLY_VALID_TRIANGLES", "False").lower() == "true"

        self.CHART_RENDER_TTL_SEC = 30
        self.CHART_REFRESH_SEC = 30
        self.CHART_MIN_RENDER_ROWS = 20

        self.LOOP_SLEEP = 30   # v186: 45 -> 30 (snellere loop)
        # v47: 1500 candles zodat de recursieve filters convergeren
        # naar de TradingView-waarden (paginated fetch)
        self.FETCH_LIMIT = int(_env_clean("FETCH_LIMIT", "1500"))
        self.BALANCE_REFRESH_SEC = 15

        self.OHLC_TTL = {
            "1m": 30, "5m": 60, "15m": 120, "30m": 90,
            "1H": 300, "4H": 900, "12H": 1800, "1D": 3600,
        }

        self.MARGIN_MODE = MARGIN_MODE_DEFAULT if MARGIN_MODE_DEFAULT in ("isolated", "cross") else "isolated"
        self.MARGIN_LEVERAGE_DEFAULT = max(1, min(MARGIN_LEVERAGE_MAX, MARGIN_LEVERAGE_DEFAULT))
        self.MARGIN_LEVERAGE_MAX = MARGIN_LEVERAGE_MAX
        self.ALLOW_LIVE_MARGIN = ALLOW_LIVE_MARGIN
        self.LEVERAGE_PER_COIN = {c: self.MARGIN_LEVERAGE_DEFAULT for c in self.BASE_COINS}

        if OKX_REGION == "EEA":
            self.OKX_REST = "https://my.okx.com"
            self.OKX_REST_FALLBACK = "https://eea.okx.com"
            self.WS_PUBLIC_URL = "wss://ws.okx.com:8443/ws/v5/public"
            self.WS_PUBLIC_URL_FALLBACK = "wss://ws.eea.okx.com:8443/ws/v5/public"
        elif OKX_REGION == "US":
            self.OKX_REST = "https://app.okx.com"
            self.OKX_REST_FALLBACK = "https://us.okx.com"
            self.WS_PUBLIC_URL = "wss://ws.okx.com:8443/ws/v5/public"
            self.WS_PUBLIC_URL_FALLBACK = "wss://ws.eea.okx.com:8443/ws/v5/public"
        else:
            self.OKX_REST = "https://www.okx.com"
            self.OKX_REST_FALLBACK = "https://eea.okx.com"
            self.WS_PUBLIC_URL = "wss://ws.okx.com:8443/ws/v5/public"
            self.WS_PUBLIC_URL_FALLBACK = "wss://ws.eea.okx.com:8443/ws/v5/public"

        self.WS_RECONNECT_DELAY = 8

        self.ALLOW_LIVE_SHORT = ALLOW_LIVE_SHORT
        self.PAPER_START_USDC = PAPER_START_USDC
        self.SIMULATED = OKX_SIMULATED
        self.RECONCILE_ON_STARTUP = RECONCILE_ON_STARTUP
        self.ADOPT_ORPHANS = ADOPT_ORPHANS
        self.CLEANUP_DANGLING_ALGO = CLEANUP_DANGLING_ALGO
        self.RECONCILE_EMPTY_CONFIRM = max(2, RECONCILE_EMPTY_CONFIRM)

        self.RESET_DAILY_STOP_ON_START = RESET_DAILY_STOP_ON_START

    def slippage_map(self):
        return {
            "ETH": self.SLIPPAGE_ETH, "AAVE": self.SLIPPAGE_AAVE,
            "APE": self.SLIPPAGE_APE, "SOL": self.SLIPPAGE_SOL,
            "ADA": self.SLIPPAGE_ADA, "AVAX": self.SLIPPAGE_AVAX,
            "XRP": self.SLIPPAGE_XRP, "LINK": self.SLIPPAGE_LINK,
        }

    def price_decimals(self, coin):
        return self.PRICE_DECIMALS.get(coin.upper(), 2)

    def ws_symbol(self, coin):
        return self.WS_SYMBOLS.get(coin.upper(), f"{coin.upper()}-USD_UM_XPERP")

    def rest_symbols(self, coin):
        v = self.REST_SYMBOLS.get(coin.upper())
        if isinstance(v, str):
            return [v]
        if isinstance(v, list) and v:
            return v
        return [f"{coin.upper()}-USD_UM_XPERP"]

    def rest_symbol(self, coin):
        syms = self.rest_symbols(coin)
        return syms[0] if syms else f"{coin.upper()}-USD_UM_XPERP"

    def get_leverage(self, coin):
        return int(self.LEVERAGE_PER_COIN.get(coin.upper(), self.MARGIN_LEVERAGE_DEFAULT))

    def set_leverage(self, coin, lev):
        lev = max(1, min(self.MARGIN_LEVERAGE_MAX, int(lev)))
        self.LEVERAGE_PER_COIN[coin.upper()] = lev
        return lev

    def get_risk_pct(self, coin: str) -> float:
        return float(self.RISK_PER_TRADE_PCT_PER_COIN.get(
            coin.upper(), self.RISK_PER_TRADE_PCT))


    def set_dynamic_contract_size(self, coin: str, ct_val: float):
        self._dynamic_contract_sizes[coin.upper()] = float(ct_val)

    def set_dynamic_tick_size(self, coin: str, tick: float):
        if tick and tick > 0:
            self._tick_sizes[coin.upper()] = float(tick)

    def get_contract_size(self, coin):
        c = coin.upper()
        if c in self._dynamic_contract_sizes:
            return self._dynamic_contract_sizes[c]
        fallback = {
            "ETH": 0.01, "AAVE": 0.1, "APE": 10.0, "SOL": 1.0,
            "ADA": 100.0, "AVAX": 1.0, "XRP": 100.0, "LINK": 1.0,
        }
        return fallback.get(c, 1.0)

    def get_tick_size(self, coin):
        c = coin.upper()
        if c in self._tick_sizes:
            return self._tick_sizes[c]
        return self.TICK_SIZES.get(c, 0.01)

    def partial_tp_summary(self) -> str:
        rest = max(0.0, 1.0 - self.PARTIAL_TP_FRACTION_1 - self.PARTIAL_TP_FRACTION_2)
        return (f"{self.PARTIAL_TP_FRACTION_1*100:.0f}% @ TP1 ({self.MSTT_TP1_ATR_MULT}xATR) "
                f"| {self.PARTIAL_TP_FRACTION_2*100:.0f}% @ TP2 ({self.MSTT_TP2_ATR_MULT}xATR) "
                f"| {rest*100:.0f}% @ TP3 ({self.MSTT_TP3_ATR_MULT}xATR)")


CONFIG = Config()


# =====================================================================
# v176 FIX 3b: DNS-WARMUP THREAD
#   - Houdt de DNS-cache warm door elke NET_DNS_WARMUP_SEC alle OKX
#     hosts resolving te houden buiten de handels-lus. Zo heeft de
#     last-good cache in de getaddrinfo-patch altijd verse data en
#     kan een korte resolver-hik private calls niet blokkeren.
# =====================================================================
NET_DNS_WARMUP_SEC = float(_os_mod.getenv("NET_DNS_WARMUP_SEC", "60"))


def _dns_warmup_loop():
    hosts = set()
    for cfg_attr in ("OKX_REST", "OKX_REST_FALLBACK"):
        try:
            from urllib.parse import urlparse
            h = str(urlparse(getattr(CONFIG, cfg_attr)).hostname)
            if h:
                hosts.add((h, 443))
        except Exception:
            pass
    for ws_url in {getattr(CONFIG, "WS_PUBLIC_URL", ""),
                   getattr(CONFIG, "WS_PUBLIC_URL_FALLBACK", "")}:
        try:
            from urllib.parse import urlparse
            h = str(urlparse(ws_url).hostname)
            p = urlparse(ws_url).port or 8443
            if h:
                hosts.add((h, p))
        except Exception:
            pass
    while True:
        for (h, p) in sorted(hosts):
            try:
                _socket_mod.getaddrinfo(h, p, _socket_mod.AF_INET, _socket_mod.SOCK_STREAM)
            except Exception:
                # cache + patch vangen dit op; geen logspam
                pass
        time.sleep(NET_DNS_WARMUP_SEC)


_dns_warmup_thread = threading.Thread(target=_dns_warmup_loop, daemon=True)
_dns_warmup_thread.start()


# =====================================================================
# API KEY VALIDATIE
# =====================================================================
def validate_api_keys():
    issues = []
    key_ok = bool(OKX_API_KEY) and OKX_API_KEY != "your_api_key_here"
    secret_ok = bool(OKX_API_SECRET) and OKX_API_SECRET != "your_secret_here"
    pass_ok = bool(OKX_API_PASSPHRASE) and OKX_API_PASSPHRASE != "your_passphrase_here"

    def mask(s: str) -> str:
        if not s:
            return "(leeg)"
        if len(s) <= 6:
            return "***"
        return f"{s[:4]}...{s[-4:]} (len={len(s)})"

    log.info("=" * 60)
    log.info("API-KEY VALIDATIE")
    log.info(f"  OKX_API_KEY        : {'OK' if key_ok else 'MIST'} {mask(OKX_API_KEY)}")
    log.info(f"  OKX_API_SECRET     : {'OK' if secret_ok else 'MIST'} {mask(OKX_API_SECRET)}")
    log.info(f"  OKX_API_PASSPHRASE : {'OK' if pass_ok else 'MIST'} {mask(OKX_API_PASSPHRASE)}")
    log.info(f"  OKX_REGION         : {OKX_REGION}")
    log.info(f"  OKX_SIMULATED      : {OKX_SIMULATED}")
    log.info(f"  REST primary       : {CONFIG.OKX_REST}")
    log.info(f"  REST fallback      : {CONFIG.OKX_REST_FALLBACK}")
    log.info("=" * 60)

    if not key_ok:
        issues.append("OKX_API_KEY ontbreekt of is placeholder")
    if not secret_ok:
        issues.append("OKX_API_SECRET ontbreekt of is placeholder")
    if not pass_ok:
        issues.append("OKX_API_PASSPHRASE ontbreekt of is placeholder")

    if issues:
        log.warning("API-KEY PROBLEMEN GEVONDEN:")
        for i in issues:
            log.warning(f"  - {i}")
        log.warning("LIVE mode zal niet werken tot dit opgelost is.")
    else:
        log.info("Alle API keys aanwezig - LIVE mode is beschikbaar.")

    return not issues


API_KEYS_VALID = validate_api_keys()


# =====================================================================
# HELPERS
# =====================================================================
def get_static_slippage(coin):
    return CONFIG.slippage_map().get(coin.upper(), 0.001)


def get_slippage(coin):
    return DYN_SLIPPAGE.get_slippage(coin)


def get_cost_pct(coin):
    return 2 * CONFIG.FEE_RATE + 2 * get_slippage(coin) + CONFIG.MIN_NET_PROFIT_PCT


def get_min_tp_distance_pct(coin):
    return get_cost_pct(coin) + CONFIG.PROFIT_MARGIN_PCT


def get_roundtrip_cost_pct(coin):
    return 2 * CONFIG.FEE_RATE + 2 * get_slippage(coin)


def format_price(coin, price):
    d = CONFIG.price_decimals(coin)
    return f"{price:.{d}f}"


def safe_float(x, default=0.0):
    try:
        if x is None:
            return default
        v = float(x)
        if np.isnan(v) or np.isinf(v):
            return default
        return v
    except Exception:
        return default


def compute_liq_price(entry, sl, direction, leverage):
    if leverage <= 1:
        return None
    mmr = 0.05
    if direction == "LONG":
        return entry * (1 - 1.0 / leverage + mmr)
    else:
        return entry * (1 + 1.0 / leverage - mmr)


def round_to_tick(price, tick_size):
    if tick_size <= 0:
        return price
    return round(price / tick_size) * tick_size


def quantize_price(coin, price):
    tick = CONFIG.get_tick_size(coin)
    return round_to_tick(price, tick)


# =====================================================================
# v46 REPAINT-FIX: bar-close gating
#   Een verse 1H-analyse wordt alleen gedraaid in een venster na de
#   sluiting van de 1H-candle. Buiten dat venster wordt de gecachte
#   analyse van het sluitmoment hergebruikt: het GF-signaal wordt dus
#   bevestigd op bar-close en de intrede gebeurt op de volgende
#   candle-open. Dit maakt signalen reproduceerbaar en backtestbaar.
# =====================================================================
def candle_recently_closed(tf_minutes: int = 60,
                           window_sec: int = None,
                           now_ts: float = None) -> bool:
    """True zolang we binnen CANDLE_CLOSE_WINDOW_SEC na de laatste
    candle-sluiting van het timeframe zitten."""
    if window_sec is None:
        window_sec = CONFIG.CANDLE_CLOSE_WINDOW_SEC
    if now_ts is None:
        now_ts = time.time()
    try:
        tf_min = max(1, int(tf_minutes))
        bar_sec = tf_min * 60.0
        open_ts = (now_ts // bar_sec) * bar_sec      # open-tijd huidige (lopende) bar
        secs_since_close = now_ts - open_ts          # sluiting vorige bar = open huidige bar
        return 0.0 <= secs_since_close < max(30, int(window_sec))
    except Exception:
        return True   # bij twijfel gewoon analyseren (fail-open)


def should_run_fresh_analysis() -> bool:
    """v46: alleen een verse analyse rond de candle-sluiting."""
    if not CONFIG.ENTRY_ONLY_AFTER_CLOSE:
        return True
    # v187 (MSTT48): 5m-timeframe -> sluitingsvenster op 5-minutenbars
    return candle_recently_closed(tf_minutes=5,
                                  window_sec=CONFIG.CANDLE_CLOSE_WINDOW_SEC)


# =====================================================================
# v178.1: RECONCILE-HULPEN (instId-normalisatie + OKX-positie-telling)
# =====================================================================
def normalize_inst_id(inst: str) -> str:
    """'ETH-USD_UM_XPERP-310404' -> 'ETH-USD_UM_XPERP'."""
    return re.sub(r"-\d+$", "", (inst or "").strip())


def coin_from_inst_id(inst: str) -> Optional[str]:
    """Map een OKX instId terug naar de base-coin (ETH, SOL, ...)."""
    norm = normalize_inst_id(inst)
    for c in CONFIG.BASE_COINS:
        if normalize_inst_id(CONFIG.rest_symbol(c)) == norm:
            return c
    # fallback: prefix voor de eerste '-'
    head = norm.split("-")[0].upper()
    return head if head in CONFIG.BASE_COINS else None


# =====================================================================
# v178: BREAK-EVEN-SL MET KOSTENBUFFER NA TP1
# =====================================================================
def compute_breakeven_sl(entry, old_sl, direction, coin):
    """Berekent de break-even-SL die de volledige round-trip kosten dekt
    EN per coin gegarandeerd minimale nettowinst oplevert bij een hit.

    v180: MIN_NET_PROFIT_PCT + PROFIT_MARGIN_PCT zijn VOETEN ingebakken
    (niet meer optioneel), zodat elke coin bij een Break-even-hit altijd
    minimaal die winstmarge overhoudt:

    LONG : new_sl = max(oude_sl, entry * (1 + roundtrip_pct + minwinst))
    SHORT: new_sl = min(oude_sl, entry * (1 - roundtrip_pct - minwinst))

    De max/min-garantie maakt de SL nooit slechter dan de oude SL.
    Retourneert (new_sl_gequantiseerd, verbeterd_bool).
    """
    if entry is None or entry <= 0:
        return old_sl, False

    rt = get_roundtrip_cost_pct(coin)
    # v180: gegarandeerde minimale nettowinst bij break-even-hit
    rt += CONFIG.MIN_NET_PROFIT_PCT + CONFIG.PROFIT_MARGIN_PCT
    # optionele EXTRA minimale winstmarge (double-count met opzet)
    if CONFIG.BE_SL_INCLUDE_PROFIT_MARGIN:
        rt += CONFIG.MIN_NET_PROFIT_PCT
    rt += CONFIG.BE_SL_EXTRA_BUFFER_PCT

    tick = CONFIG.get_tick_size(coin)
    # v180: sentinel-waarden (0.0 / inf) en NaN netjes afvangen
    old_sl_valid = (old_sl is not None and np.isfinite(old_sl) and old_sl > 0)
    old_q = quantize_price(coin, old_sl) if old_sl_valid else old_sl
    if direction == "LONG":
        # rond naar BOVEN: kostenbuffer mag nooit door afronding wegvallen
        be = (tick * np.ceil((entry * (1.0 + rt)) / tick)) if tick > 0 else (entry * (1.0 + rt))
        new_sl = max(old_q, be) if old_sl_valid else be
        improved = (not old_sl_valid) or new_sl > old_sl
    else:
        # rond naar BENEDEN
        be = (tick * np.floor((entry * (1.0 - rt)) / tick)) if tick > 0 else (entry * (1.0 - rt))
        new_sl = min(old_q, be) if old_sl_valid else be
        improved = (not old_sl_valid) or new_sl < old_sl

    new_sl = quantize_price(coin, new_sl)
    return new_sl, improved


# =====================================================================
# =====================================================================
# DYNAMISCHE SLIPPAGE
# =====================================================================
class DynamicSlippage:
    def __init__(self):
        self._cache: Dict[str, Tuple[float, float]] = {}
        self._lock = threading.RLock()
        self._session = requests.Session()
        self._session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self._reference_notional = {
            "ETH": 200.0, "AAVE": 100.0, "APE": 100.0,
            "SOL": 100.0, "ADA": 100.0, "AVAX": 100.0, "XRP": 100.0, "LINK": 100.0,
        }

    def get_slippage(self, coin: str) -> float:
        coin = coin.upper()
        if not CONFIG.DYN_SLIPPAGE_ENABLED:
            return get_static_slippage(coin)

        now = time.time()
        with self._lock:
            hit = self._cache.get(coin)
            if hit and (now - hit[0]) < CONFIG.DYN_SLIPPAGE_TTL_SEC:
                return hit[1]

        try:
            slip = self._fetch_dynamic(coin)
        except Exception as e:
            log.debug(f"[dynslip] {coin}: fetch fout: {e}")
            slip = None

        if slip is None or slip <= 0:
            slip = get_static_slippage(coin)

        with self._lock:
            self._cache[coin] = (now, slip)
        return slip

    def _fetch_dynamic(self, coin: str) -> Optional[float]:
        inst = CONFIG.rest_symbol(coin)
        depth = max(1, min(int(CONFIG.DYN_SLIPPAGE_BOOK_DEPTH), 20))
        url = f"{CONFIG.OKX_REST}/api/v5/market/books"
        params = {"instId": inst, "sz": str(depth)}
        r = self._session.get(url, params=params, timeout=8)
        if r.status_code != 200:
            return None
        j = r.json()
        if not isinstance(j, dict) or j.get("code") != "0":
            return None
        rows = j.get("data", []) or []
        if not rows:
            return None
        book = rows[0]
        bids = book.get("bids", []) or []
        asks = book.get("asks", []) or []
        if not bids or not asks:
            return None

        try:
            best_bid = float(bids[0][0])
            best_ask = float(asks[0][0])
        except Exception:
            return None
        if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
            return None

        mid = (best_bid + best_ask) / 2.0
        spread_pct = (best_ask - best_bid) / mid if mid > 0 else 0.0

        ref_notional = self._reference_notional.get(coin, 100.0)
        depth_slip_buy = self._walk_book(asks, ref_notional, mid, side="buy")
        depth_slip_sell = self._walk_book(bids, ref_notional, mid, side="sell")
        depth_slip = (depth_slip_buy + depth_slip_sell) / 2.0

        raw = max(spread_pct / 2.0, depth_slip)
        eff = raw * CONFIG.DYN_SLIPPAGE_SAFETY_MULT
        eff = max(CONFIG.DYN_SLIPPAGE_MIN_PCT, min(CONFIG.DYN_SLIPPAGE_MAX_PCT, eff))
        return eff

    def _walk_book(self, levels, target_notional, mid, side):
        if not levels or target_notional <= 0 or mid <= 0:
            return 0.0
        filled_notional = 0.0
        filled_size = 0.0
        for lvl in levels:
            try:
                px = float(lvl[0])
                sz = float(lvl[1])
            except Exception:
                continue
            lvl_notional = px * sz
            take_notional = min(lvl_notional, target_notional - filled_notional)
            if take_notional <= 0:
                break
            take_size = take_notional / px if px > 0 else 0.0
            filled_notional += take_notional
            filled_size += take_size
            if filled_notional >= target_notional:
                break
        if filled_size <= 0:
            return 0.0
        avg_px = filled_notional / filled_size
        if side == "buy":
            slip = (avg_px - mid) / mid
        else:
            slip = (mid - avg_px) / mid
        return max(0.0, slip)

    def snapshot(self) -> Dict[str, float]:
        out = {}
        for c in CONFIG.BASE_COINS:
            out[c] = self.get_slippage(c)
        return out


DYN_SLIPPAGE = DynamicSlippage()


# =====================================================================
# FEE-INCLUSIEVE RISK-BASED SIZING
# =====================================================================
def compute_size_for_risk(equity, entry, sl, risk_pct, leverage, coin):
    if equity <= 0 or entry <= 0 or sl <= 0 or risk_pct <= 0:
        return None, 0.0, 0.0, 0.0, 0.0, 0.0

    risk_per_unit = abs(entry - sl)
    if risk_per_unit <= 0:
        return None, 0.0, 0.0, 0.0, 0.0, 0.0

    roundtrip_pct = get_roundtrip_cost_pct(coin)
    risk_usdc = equity * risk_pct
    fees_usdc = equity * roundtrip_pct
    risk_after_fees = risk_usdc - fees_usdc

    if risk_after_fees <= 0:
        return None, 0.0, 0.0, risk_usdc, 0.0, roundtrip_pct

    contract_size = CONFIG.get_contract_size(coin)
    size_raw = risk_after_fees / (risk_per_unit * contract_size)
    size = max(1, int(size_raw))

    min_split = max(1, MIN_PARTIAL_SPLIT_SIZE)
    if size < min_split:
        bumped_notional = min_split * contract_size * entry
        bumped_margin = bumped_notional / max(leverage, 1)
        if bumped_margin > equity * 0.98:
            return None, 0.0, 0.0, risk_usdc, 0.0, roundtrip_pct
        size = min_split
        risk_after_fees = max(0.0, risk_per_unit * size * contract_size
                              - bumped_notional * roundtrip_pct)

    notional = size * contract_size * entry
    margin = notional / max(leverage, 1)
    return float(size), notional, margin, risk_usdc, risk_after_fees, roundtrip_pct


def compute_gross_pnl(coin, side, entry, price, size):
    contract_size = CONFIG.get_contract_size(coin)
    if side == "LONG":
        return (price - entry) * size * contract_size
    else:
        return (entry - price) * size * contract_size


def estimate_close_costs(coin, price, size):
    contract_size = CONFIG.get_contract_size(coin)
    notional_exit = price * size * contract_size
    slip = get_slippage(coin)
    return notional_exit * (CONFIG.FEE_RATE + slip)


def estimate_net_unrealized_pnl(coin, side, entry, price, size):
    gross = compute_gross_pnl(coin, side, entry, price, size)
    exit_costs = estimate_close_costs(coin, price, size)
    return gross - exit_costs


def fee_only_net_pnl(coin, side, entry, price, size):
    cs = CONFIG.get_contract_size(coin)
    if side == "LONG":
        gross = (price - entry) * size * cs
    else:
        gross = (entry - price) * size * cs
    fees = (entry * size * cs + price * size * cs) * CONFIG.FEE_RATE
    return gross - fees


# =====================================================================
# OHLC CACHE
# =====================================================================
class OHLCache:
    def __init__(self):
        self._store = {}
        self._lock = threading.RLock()
        self._inflight = {}

    def get(self, symbol_rest, tf, fetch_fn):
        key = (symbol_rest, tf)
        ttl = CONFIG.OHLC_TTL.get(str(tf), 60)
        now = time.time()
        with self._lock:
            hit = self._store.get(key)
            if hit and (now - hit[0]) < ttl:
                return hit[1]
            inflight = self._inflight.get(key)
            if inflight is None:
                inflight = threading.Lock()
                self._inflight[key] = inflight
        with inflight:
            with self._lock:
                hit = self._store.get(key)
                if hit and (time.time() - hit[0]) < ttl:
                    return hit[1]
            df = fetch_fn()
            if df is not None and len(df) > 0:
                with self._lock:
                    self._store[key] = (time.time(), df)
                return df
            with self._lock:
                hit = self._store.get(key)
                return hit[1] if hit else None


OHLC_CACHE = OHLCache()


# =====================================================================
# INDICATORS
# =====================================================================
def rsi(close, period=30):
    """v51: Wilder's RMA-smoothing (identiek aan TradingView ta.rsi).

    Oud (SMA via rolling().mean()) gaf structureel andere waarden dan
    TradingView. Nieuw: ewm(alpha=1/period, adjust=False) = Wilder's
    RMA, exact wat Pine Script ta.rma gebruikt.
    """
    d = close.diff()
    gain = d.where(d > 0, 0.0)
    loss = -d.where(d < 0, 0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def macd(close, fast=12, slow=26, sig=9):
    ef = close.ewm(span=fast, adjust=False).mean()
    es = close.ewm(span=slow, adjust=False).mean()
    line = ef - es
    signal = line.ewm(span=sig, adjust=False).mean()
    return line, signal, line - signal


def ema(close, period):
    return close.ewm(span=period, adjust=False).mean()


def atr_wilder(high, low, close, period=14):
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs()
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()



# =====================================================================
# v185: ATR-RATIO-SERIE (atr_series / atr_avg) voor het chart-subplot
#   Geeft per bar ATR(14) gedeeld door het rolling-gemiddelde van die
#   ATR over 50 bars. Waar het gemiddelde nog niet beschikbaar is
#   (warmup) staat NaN. Alleen voor chart-weergave (geen entry-filter).
# =====================================================================
def atr_ratio_series(df) -> Optional[pd.Series]:
    try:
        if df is None or len(df) < 16:
            return None
        atr_s = atr_wilder(df["high"], df["low"], df["close"], 14)
        atr_avg = atr_s.rolling(50).mean()
        ratio = atr_s / atr_avg
        ratio = ratio.replace([np.inf, -np.inf], np.nan)
        return ratio
    except Exception:
        return None


# =====================================================================
# v183 (OPTIE A): CHART-FILTER - alleen "geldige" driehoeken tonen
#   Per-bar entry-conjunctie (zelfde voorwaarden als de entry-validatie
#   in analyse_entry_1h() op de driehoek-candle), als weergave-filter
#   voor de chart. De signaalgeneratie zelf blijft ongewijzigd: de bot
#   ziet en logt intern alle flips (skip-redenen blijven in de analyse).
# =====================================================================
# =====================================================================
# v187 MARKET STRUCTURE TARGET TRACKER (MarkitTick) - MSTT-INDICATOR
# =====================================================================
# Implementatie van de MSTT-indicator (Settings: Swing Length 5, Show BOS
# Line, Show Labels, Auto-Invalidate, Show Entry/SL/TP, SL ATR Multi 2,
# TP1 ATR Multi 4, TP2 ATR Multi 8, TP3 ATR Multi 12, ATR Length 14).
#
# - Swing-structure via bevestigde pivots (Pine ta.pivothigh/low-stijl:
#   een pivot is pas bevestigd na Swing Length bars erna -> GEEN repaint).
# - BOS/CHoCH: candle-CLOSE door het laatste swing high/low niveau.
#   "Show BOS Line": het gebroken niveau blijft als BOS-lijn staan.
# - Auto-Invalidate: een BOS-setup vervalt zodra de prijs terugsluit
#   door het BOS-niveau.
# - Entry/SL/TP (Show Entry/SL/TP): SL = entry -/+ SL_ATR x ATR,
#   TP1/TP2/TP3 = entry +/- 4/8/12 x ATR (ATR Length 14).
# =====================================================================
def mstt_pivots(df, length):
    """Bevestigde pivot highs/lows (Swing Length links én rechts bevestigd)."""
    highs = df["high"].values.astype(float)
    lows = df["low"].values.astype(float)
    n = len(df)
    ph = [None] * n
    pl = [None] * n
    length = max(1, int(length))
    for i in range(length, n - length):
        seg_h = highs[i - length:i + length + 1]
        if highs[i] >= seg_h.max() and int(seg_h.argmax()) == length:
            ph[i] = float(highs[i])
        seg_l = lows[i - length:i + length + 1]
        if lows[i] <= seg_l.min() and int(seg_l.argmin()) == length:
            pl[i] = float(lows[i])
    return ph, pl


def compute_mstt(df, cfg=None):
    """Market Structure Target Tracker: trend, BOS/CHoCH-events en lijnen.

    Retourneert een dict met per-bar pandas-Series (alle repaint-vrij:
    uitsluitend gesloten candles en bevestigde pivots):
      trend_series      : +1 bullish / -1 bearish / 0 initieel
      trend_up_series   : bool (bullish) - gebruikt voor de structuurkleur
      bos_long_series   : bool - bullish BOS/CHoCH op die bar (close-doorbreak)
      bos_short_series  : bool - bearish BOS/CHoCH op die bar
      bos_line_series   : BOS-lijn (laatste gebroken swing-niveau, doorlopend)
      struct_line_series: lijn van het swing-niveau dat als eerst gebroken
                          kan worden (Show BOS Line-weergave)
      bos_kind_long/short : "BOS" of "CHoCH" per event-bar
      events            : lijst (bar_idx, richting, niveau, soort)
    """
    cfg = cfg or CONFIG
    length = max(1, int(cfg.MSTT_SWING_LENGTH))
    n = len(df)
    ph, pl = mstt_pivots(df, length)

    trend = 0
    last_sh = None
    last_sl = None
    trend_arr = np.zeros(n, dtype=int)
    trend_up = np.zeros(n, dtype=bool)
    bos_long = np.zeros(n, dtype=bool)
    bos_short = np.zeros(n, dtype=bool)
    bos_line = np.full(n, np.nan)
    struct_line = np.full(n, np.nan)
    kind_long = [None] * n
    kind_short = [None] * n
    events = []

    closes = df["close"].values.astype(float)

    for i in range(n):
        if ph[i] is not None:
            last_sh = float(ph[i])
        if pl[i] is not None:
            last_sl = float(pl[i])

        c = closes[i]
        # BOS-up: candle sluit boven het laatste swing high
        if last_sh is not None and c > last_sh:
            bos_long[i] = True
            kind_long[i] = "CHoCH" if trend <= 0 else "BOS"
            trend = 1
            events.append((i, 1, last_sh, kind_long[i]))
            last_sh = None   # niveau verbruikt; volgende pivot maakt nieuwe lijn
        # BOS-down: candle sluit onder het laatste swing low
        elif last_sl is not None and c < last_sl:
            bos_short[i] = True
            kind_short[i] = "CHoCH" if trend >= 0 else "BOS"
            trend = -1
            events.append((i, -1, last_sl, kind_short[i]))
            last_sl = None

        trend_arr[i] = trend
        trend_up[i] = (trend >= 0)
        if bos_long[i] or bos_short[i]:
            bos_line[i] = events[-1][2]
        elif events:
            bos_line[i] = events[-1][2]
        # Show BOS Line: het swing-niveau dat als eerst gebroken kan worden
        if trend <= 0:
            struct_line[i] = last_sh if last_sh is not None else last_sl \
                if last_sl is not None else np.nan
        else:
            struct_line[i] = last_sl if last_sl is not None else last_sh \
                if last_sh is not None else np.nan

    idx = df.index
    return {
        "trend_series": pd.Series(trend_arr, index=idx),
        "trend_up_series": pd.Series(trend_up, index=idx),
        "bos_long_series": pd.Series(bos_long, index=idx),
        "bos_short_series": pd.Series(bos_short, index=idx),
        "bos_line_series": pd.Series(bos_line, index=idx).ffill(),
        "struct_line_series": pd.Series(struct_line, index=idx).ffill(),
        "bos_kind_long": kind_long,
        "bos_kind_short": kind_short,
        "events": events,
    }


def mstt_bos_age(series, direction, lookback=30):
    """Leeftijd (in bars) van het meest recente BOS-event, of None."""
    lookback = max(1, min(lookback, len(series)))
    for i in range(1, lookback + 1):
        if len(series) < i + 1:
            break
        if bool(series.iloc[-i]):
            return i - 1
    return None


def mstt_invalidated(df, bos_bar_idx, direction, level):
    """Auto-Invalidate: True zodra een candle na het BOS event terugsluit
    door het BOS-niveau (LONG: close < niveau; SHORT: close > niveau)."""
    if not CONFIG.MSTT_AUTO_INVALIDATE or bos_bar_idx is None or level <= 0:
        return False
    closes = df["close"].values.astype(float)
    for i in range(bos_bar_idx + 1, len(df)):
        if direction == 1 and closes[i] < level:
            return True
        if direction == -1 and closes[i] > level:
            return True
    return False


def fetch_mstt_htf(ex, coin):
    """HTF-data voor de Golden Rule: trend-richting (MSTT op HTF) en HTF-RSI.

    Retourneert dict: {valid, dir (+1 bull / -1 bear / 0 onbekend), rsi,
    timeframe}. valid=False blokkeert EXTENDED-entries (geen gokken op HTF).
    """
    out = {"valid": False, "dir": 0, "rsi": 0.0, "timeframe": CONFIG.MSTT_HTF_TF,
           "trend_bull": False, "trend_bear": False}
    try:
        # v190: instId komt uitsluitend uit de X-Perp discovery
        # (instType=FUTURES, ruleType=xperp). Een zelf-geconstrueerd
        # symbol mist het numerieke contract-suffix en is ongeldig als
        # REST-instId; zonder discovery is de HTF-filter inactief.
        inst_id = ex.get_xperp_instid(coin)
        if not inst_id:
            log.warning(f"[mstt-htf] {coin}: geen X-Perp instId "
                        f"(instType=FUTURES, ruleType=xperp) gevonden - "
                        f"HTF-filter inactief")
            return out
        df_htf = _fetch_df_one_symbol(ex, inst_id, CONFIG.MSTT_HTF_TF, 300)
        meta = ex.last_kline_meta if hasattr(ex, "last_kline_meta") else {}
        log.info(f"[mstt-htf] {coin} instId={inst_id} "
                 f"tf={CONFIG.MSTT_HTF_TF}: code={meta.get('code', '?')} "
                 f"msg={meta.get('msg', '')!r} "
                 f"data_len={meta.get('data_len', 0)} "
                 f"bars={0 if df_htf is None else len(df_htf)}")
        if df_htf is None or len(df_htf) < 60:
            log.warning(f"[mstt-htf] {coin}: onvoldoende HTF-candles "
                        f"({0 if df_htf is None else len(df_htf)} < 60) - "
                        f"HTF-filter inactief")
            return out
        df_htf = df_htf.iloc[:-1]   # alleen gesloten HTF-candles (geen repaint)
        if len(df_htf) < 60:
            log.warning(f"[mstt-htf] {coin}: na closed-candle filter nog "
                        f"{len(df_htf)} candles (< 60) - HTF-filter inactief")
            return out
        m = compute_mstt(df_htf, CONFIG)
        t = int(m["trend_series"].iloc[-1])
        r = safe_float(rsi(df_htf["close"], CONFIG.MSTT_HTF_RSI_PERIOD).iloc[-1])
        out.update({
            "valid": True,
            "dir": t,
            "rsi": r,
            "trend_bull": t > 0,
            "trend_bear": t < 0,
        })
        return out
    except Exception as e:
        log.warning(f"[mstt-htf] {coin}: fout bij HTF-fetch: {e}")
        return out


def parabolic_sar(high, low, af_step=0.02, af_max=0.2):
    n = len(high)
    psar = np.full(n, np.nan)
    trend = np.zeros(n)
    ep = np.full(n, np.nan)
    af = np.full(n, np.nan)
    if n < 3:
        return pd.Series(psar, index=high.index), pd.Series(trend, index=high.index)

    trend[1] = 1 if high.iloc[1] > high.iloc[0] else -1
    psar[1] = low.iloc[0] if trend[1] > 0 else high.iloc[0]
    ep[1] = high.iloc[1] if trend[1] > 0 else low.iloc[1]
    af[1] = af_step

    for i in range(2, n):
        t = psar[i - 1] + af[i - 1] * (ep[i - 1] - psar[i - 1])
        if trend[i - 1] > 0:
            t = min(t, low.iloc[i - 1], low.iloc[i - 2])
            if low.iloc[i] < t:
                trend[i] = -1
                psar[i] = ep[i - 1]
                ep[i] = low.iloc[i]
                af[i] = af_step
            else:
                trend[i] = 1
                psar[i] = t
                if high.iloc[i] > ep[i - 1]:
                    ep[i] = high.iloc[i]
                    af[i] = min(af[i - 1] + af_step, af_max)
                else:
                    ep[i] = ep[i - 1]
                    af[i] = af[i - 1]
        else:
            t = max(t, high.iloc[i - 1], high.iloc[i - 2])
            if high.iloc[i] > t:
                trend[i] = 1
                psar[i] = ep[i - 1]
                ep[i] = high.iloc[i]
                af[i] = af_step
            else:
                trend[i] = -1
                psar[i] = t
                if low.iloc[i] < ep[i - 1]:
                    ep[i] = low.iloc[i]
                    af[i] = min(af[i - 1] + af_step, af_max)
                else:
                    ep[i] = ep[i - 1]
                    af[i] = af[i - 1]
    return pd.Series(psar, index=high.index), pd.Series(trend, index=high.index)




def detect_psar_flip(trend, lookback, direction):
    if trend is None or len(trend) < 2:
        return False
    t_now = int(trend.iloc[-1]) if not np.isnan(trend.iloc[-1]) else 0
    if direction == "LONG" and t_now != 1:
        return False
    if direction == "SHORT" and t_now != -1:
        return False
    for k in range(1, lookback + 1):
        if len(trend) < k + 1:
            break
        t_now_k = int(trend.iloc[-k]) if not np.isnan(trend.iloc[-k]) else 0
        t_prev_k = int(trend.iloc[-k - 1]) if not np.isnan(trend.iloc[-k - 1]) else 0
        if direction == "LONG":
            if t_prev_k == -1 and t_now_k == 1:
                return True
        else:
            if t_prev_k == 1 and t_now_k == -1:
                return True
    return False


def find_psar_flip_start(trend, direction, lookback):
    if trend is None or len(trend) < 2:
        return None
    t_now = int(trend.iloc[-1]) if not np.isnan(trend.iloc[-1]) else 0
    if direction == "LONG" and t_now != 1:
        return None
    if direction == "SHORT" and t_now != -1:
        return None
    for k in range(1, lookback + 1):
        if len(trend) < k + 1:
            break
        t_now_k = int(trend.iloc[-k]) if not np.isnan(trend.iloc[-k]) else 0
        t_prev_k = int(trend.iloc[-k - 1]) if not np.isnan(trend.iloc[-k - 1]) else 0
        if direction == "LONG":
            if t_prev_k == -1 and t_now_k == 1:
                return len(trend) - k
        else:
            if t_prev_k == 1 and t_now_k == -1:
                return len(trend) - k
    return None


def psar_flip_start_level(df, trend, direction, lookback):
    idx = find_psar_flip_start(trend, direction, lookback)
    if idx is None:
        return None, None
    try:
        if direction == "LONG":
            level = float(df["low"].iloc[idx])
        else:
            level = float(df["high"].iloc[idx])
    except Exception:
        return None, None
    if level <= 0:
        return None, None
    return level, idx


# =====================================================================
# ANALYSE ENTRY (1H) — v188 (driehoek + MACD-hist + RSI + MSTT-richting + filters)
# =====================================================================
# =====================================================================
# v187: analyse_entry_mstt - VERVANGT analyse_entry_1h (STDFN/GF).
# Market Structure Target Tracker op de 5m-chart (LTF) met HTF-filter:
#
# BUY  (na candle-close):
#   1. LTF-trend (MSTT structuur op 5m) is bullish
#   2. HTF-trend (MSTT structuur op 1H) is bullish (HTF Dir bullish)
#   3. HTF-RSI > 40
#   4. LTF-RSI > 60
#   5. Bevestigde bullish BOS/CHoCH: candle sluit door de BOS-lijn
#   6. Entry-candle is bullish
#   -> EXTENDED targets: SL = 2 ATR, TP1 = 4 ATR, TP2 = 8 ATR, TP3 = 12 ATR
#
# SELL (na candle-close, gespiegeld):
#   HTF-trend bearish, HTF-RSI < 40, bevestigde bearish BOS/CHoCH,
#   bearish entry-candle; LTF-RSI < 40 (gespiegeld filter, uit-schakelbaar
#   via MSTT_SELL_LTF_RSI_ENABLED; eerst backtesten).
#   -> EXTENDED targets.
#
# GOLDEN RULE (conflict): HTF-trend en LTF-trend tegengesteld
#   (bv. HTF bearish + LTF bullish) -> DEFAULT-modus: settings reset naar
#   default, kleine targets: SL = default SL ATR, alleen TP1 = default
#   TP1 ATR (geen TP2/TP3). De grote targets worden NIET gebruikt.
#
# Trade management (in _manage_position):
#   TP1 geraakt -> sluit 33%, SL naar entry (break-even)
#   TP2 geraakt -> sluit nog 33%, SL blijft op entry
#   TP3 geraakt -> sluit restant
#   SL wordt slechts EENMAAL verplaatst (na TP1); daarna niet verder getraild.
# =====================================================================
def analyse_entry_mstt(df, htf=None, coin=None):
    if df is None or len(df) < 60:
        return {"ok": False}

    coin = (coin or "ETH").upper()

    # =================================================================
    # REPAINT-FIX: werk uitsluitend met de laatste GESLOTEN candle.
    # =================================================================
    df_closed = df.iloc[:-1]
    if len(df_closed) < 60:
        return {"ok": False}
    df = df_closed

    try:
        price = float(df["close"].iloc[-1])

        mstt = compute_mstt(df, CONFIG)
        trend_series = mstt["trend_series"]
        trend_up_series = mstt["trend_up_series"]
        bos_long_series = mstt["bos_long_series"]
        bos_short_series = mstt["bos_short_series"]

        ltf_trend = int(trend_series.iloc[-1])
        ltf_bull = ltf_trend > 0
        ltf_bear = ltf_trend < 0

        atr_s = atr_wilder(df["high"], df["low"], df["close"],
                           CONFIG.MSTT_ATR_LENGTH)
        atr_now = safe_float(atr_s.iloc[-1])

        rsi_series = rsi(df["close"], CONFIG.MSTT_LTF_RSI_PERIOD)
        rsi_ltf_now = safe_float(rsi_series.iloc[-1])

        if htf is None or not isinstance(htf, dict):
            htf = {"valid": False, "dir": 0, "rsi": 0.0,
                   "timeframe": CONFIG.MSTT_HTF_TF}
        htf_valid = bool(htf.get("valid"))
        htf_dir = int(htf.get("dir") or 0)
        htf_rsi = safe_float(htf.get("rsi"))
        htf_bull = htf_valid and htf_dir > 0
        htf_bear = htf_valid and htf_dir < 0

        # Golden Rule: HTF en LTF zelfde richting -> EXTENDED (2/4/8/12),
        # conflict -> DEFAULT (reset, kleine targets, alleen TP1).
        golden_long = htf_bull and ltf_bull
        golden_short = htf_bear and ltf_bear

        def _levels(direction_mode, direction):
            """SL/TP1/TP2/TP3 volgens EXTENDED- of DEFAULT-settings."""
            if direction_mode == "EXTENDED":
                sl_m = CONFIG.MSTT_SL_ATR_MULT
                tp1_m = CONFIG.MSTT_TP1_ATR_MULT
                tp2_m = CONFIG.MSTT_TP2_ATR_MULT
                tp3_m = CONFIG.MSTT_TP3_ATR_MULT
            else:
                sl_m = CONFIG.MSTT_DEFAULT_SL_ATR_MULT
                tp1_m = CONFIG.MSTT_DEFAULT_TP1_ATR_MULT
                tp2_m = CONFIG.MSTT_DEFAULT_TP1_ATR_MULT
                tp3_m = CONFIG.MSTT_DEFAULT_TP1_ATR_MULT
            if direction == 1:
                sl = price - sl_m * atr_now
                tp1 = price + tp1_m * atr_now
                tp2 = price + tp2_m * atr_now
                tp3 = price + tp3_m * atr_now
            else:
                sl = price + sl_m * atr_now
                tp1 = price - tp1_m * atr_now
                tp2 = price - tp2_m * atr_now
                tp3 = price - tp3_m * atr_now
            return sl, tp1, tp2, tp3

        # ---------- BOS-events ----------
        max_age = CONFIG.MSTT_SIGNAL_LOOKBACK
        bos_age_long = mstt_bos_age(bos_long_series, 1, max_age + 5)
        bos_age_short = mstt_bos_age(bos_short_series, -1, max_age + 5)

        def _event_index(age):
            return (len(df) - 1 - age) if age is not None else None

        long_on_time = (bos_age_long is not None
                        and bos_age_long <= CONFIG.MSTT_ENTRY_MAX_AGE_BARS)
        short_on_time = (bos_age_short is not None
                         and bos_age_short <= CONFIG.MSTT_ENTRY_MAX_AGE_BARS)

        # ---------- LONG ----------
        long_cond_ok = False
        long_sl_ref = long_tp1_ref = long_tp2_ref = long_tp3_ref = None
        long_mode = ""
        long_invalidated = False
        long_candle_ok = False
        long_rsi_ok = False
        long_bos_level = None
        if long_on_time and bos_age_long is not None and atr_now > 0:
            e_idx = _event_index(bos_age_long)
            long_bos_level = safe_float(mstt["bos_line_series"].iloc[e_idx])
            o_bar = safe_float(df["open"].iloc[-1])
            c_bar = safe_float(df["close"].iloc[-1])
            long_candle_ok = (c_bar > o_bar) if CONFIG.MSTT_REQUIRE_DIR_CANDLE else True
            long_rsi_ok = rsi_ltf_now > CONFIG.MSTT_LTF_RSI_BUY_MIN
            long_invalidated = mstt_invalidated(df, e_idx, 1, long_bos_level)
            if ltf_bull and not long_invalidated and long_candle_ok and long_rsi_ok:
                if golden_long:
                    long_mode = "EXTENDED"
                    long_cond_ok = (htf_valid and htf_bull
                                    and htf_rsi > CONFIG.MSTT_HTF_RSI_BUY_MIN)
                elif htf_bear:
                    # Golden Rule conflict: reset naar default, kleine targets
                    long_mode = "DEFAULT"
                    long_cond_ok = True
                # HTF onbekend of gelijkgemd zonder RSI-bevestiging: geen entry

        # ---------- SHORT ----------
        short_cond_ok = False
        short_sl_ref = short_tp1_ref = short_tp2_ref = short_tp3_ref = None
        short_mode = ""
        short_invalidated = False
        short_candle_ok = False
        short_rsi_ok = False
        short_bos_level = None
        if short_on_time and bos_age_short is not None and atr_now > 0:
            e_idx = _event_index(bos_age_short)
            short_bos_level = safe_float(mstt["bos_line_series"].iloc[e_idx])
            o_bar = safe_float(df["open"].iloc[-1])
            c_bar = safe_float(df["close"].iloc[-1])
            short_candle_ok = (c_bar < o_bar) if CONFIG.MSTT_REQUIRE_DIR_CANDLE else True
            short_rsi_ok = (rsi_ltf_now < CONFIG.MSTT_LTF_RSI_SELL_MAX
                            if CONFIG.MSTT_SELL_LTF_RSI_ENABLED else True)
            short_invalidated = mstt_invalidated(df, e_idx, -1, short_bos_level)
            if ltf_bear and not short_invalidated and short_candle_ok and short_rsi_ok:
                if golden_short:
                    short_mode = "EXTENDED"
                    short_cond_ok = (htf_valid and htf_bear
                                     and htf_rsi < CONFIG.MSTT_HTF_RSI_SELL_MAX)
                elif htf_bull:
                    # Golden Rule conflict: reset naar default, kleine targets
                    short_mode = "DEFAULT"
                    short_cond_ok = True

        # ---------- SL/TP-referenties ----------
        if long_cond_ok:
            (long_sl_ref, long_tp1_ref,
             long_tp2_ref, long_tp3_ref) = _levels(long_mode, 1)
        if short_cond_ok:
            (short_sl_ref, short_tp1_ref,
             short_tp2_ref, short_tp3_ref) = _levels(short_mode, -1)

        long_entry = bool(long_cond_ok)
        short_entry = bool(short_cond_ok)

        # ---------- Chart-validiteit per bar (BOS-labels) ----------
        # Geldige labels: BOS-event in de juiste richting + juiste candle +
        # LTF-RSI-filter (HTF is per analyse constant en telt op de live-bar).
        def _valid_series(bos_series, direction):
            s = np.zeros(len(df), dtype=bool)
            opens = df["open"].values.astype(float)
            closes = df["close"].values.astype(float)
            rs = rsi_series.values.astype(float)
            tr = trend_series.values.astype(int)
            for i in range(len(df)):
                if not bool(bos_series.iloc[i]):
                    continue
                candle_ok = ((closes[i] > opens[i]) if direction == 1
                             else (closes[i] < opens[i]))
                if not candle_ok:
                    continue
                if direction == 1:
                    if tr[i] <= 0 or rs[i] <= CONFIG.MSTT_LTF_RSI_BUY_MIN:
                        continue
                else:
                    if tr[i] >= 0:
                        continue
                    if (CONFIG.MSTT_SELL_LTF_RSI_ENABLED
                            and rs[i] >= CONFIG.MSTT_LTF_RSI_SELL_MAX):
                        continue
                s[i] = True
            return pd.Series(s, index=df.index)

        chart_long_valid = _valid_series(bos_long_series, 1)
        chart_short_valid = _valid_series(bos_short_series, -1)

        psar, psar_trend_s = parabolic_sar(df["high"], df["low"],
                                           CONFIG.PSAR_AF, CONFIG.PSAR_MAX)
        psar_trend = int(psar_trend_s.iloc[-1]) if not np.isnan(psar_trend_s.iloc[-1]) else 0
        psar_now = safe_float(psar.iloc[-1])

        long_tp_dist_pct = ((long_tp3_ref - price) / price * 100.0
                            if long_tp3_ref else None)
        short_tp_dist_pct = ((price - short_tp3_ref) / price * 100.0
                             if short_tp3_ref else None)

        return {
            "ok": True,
            "coin": coin,
            "price": price,
            "indicator": "MSTT (Market Structure Target Tracker)",
            # --- compat-keys voor chart/dashboard (MSTT-geladen) ---
            "gf_line": safe_float(mstt["bos_line_series"].iloc[-1]),
            "gf_series": mstt["bos_line_series"],
            "gf_up_series": trend_up_series,
            "go_long_series": bos_long_series,
            "go_short_series": bos_short_series,
            "mstt_trend_series": trend_series,
            "mstt_struct_line_series": mstt["struct_line_series"],
            "entry_valid_long_series": chart_long_valid,
            "entry_valid_short_series": chart_short_valid,
            "gf_is_up": ltf_bull,
            "long_triangle": long_on_time and ltf_bull,
            "short_triangle": short_on_time and ltf_bear,
            "long_on_time": long_on_time,
            "short_on_time": short_on_time,
            "triangle_bar_long": (bos_age_long + 1) if bos_age_long is not None else None,
            "triangle_bar_short": (bos_age_short + 1) if bos_age_short is not None else None,
            "triangle_age_long": bos_age_long,
            "triangle_age_short": bos_age_short,
            # --- MSTT-specifiek ---
            "ltf_trend": ltf_trend,
            "ltf_bull": ltf_bull,
            "ltf_bear": ltf_bear,
            "htf_valid": htf_valid,
            "htf_dir": htf_dir,
            "htf_bull": htf_bull,
            "htf_bear": htf_bear,
            "htf_rsi": htf_rsi,
            "htf_timeframe": htf.get("timeframe", CONFIG.MSTT_HTF_TF),
            "golden_long": golden_long,
            "golden_short": golden_short,
            "long_mode": long_mode,
            "short_mode": short_mode,
            "long_bos_level": long_bos_level,
            "short_bos_level": short_bos_level,
            "bos_kind_long": (mstt["bos_kind_long"][_event_index(bos_age_long)]
                              if bos_age_long is not None else None),
            "bos_kind_short": (mstt["bos_kind_short"][_event_index(bos_age_short)]
                               if bos_age_short is not None else None),
            "long_invalidated": long_invalidated,
            "short_invalidated": short_invalidated,
            "long_candle_ok": long_candle_ok,
            "short_candle_ok": short_candle_ok,
            "long_rsi_ok": long_rsi_ok,
            "short_rsi_ok": short_rsi_ok,
            # --- SL/TP (Show Entry/SL/TP) ---
            "long_sl_ref": long_sl_ref,
            "long_tp1_ref": long_tp1_ref,
            "long_tp2_ref": long_tp2_ref,
            "long_tp3_ref": long_tp3_ref,
            "short_sl_ref": short_sl_ref,
            "short_tp1_ref": short_tp1_ref,
            "short_tp2_ref": short_tp2_ref,
            "short_tp3_ref": short_tp3_ref,
            "long_tp_ref": long_tp3_ref,       # vaste TP = TP3 (final)
            "short_tp_ref": short_tp3_ref,
            "long_fictive_sl_ref": long_sl_ref,
            "short_fictive_sl_ref": short_sl_ref,
            "long_entry_ref": price if long_entry else None,
            "short_entry_ref": price if short_entry else None,
            "long_setup_consumed": False,
            "short_setup_consumed": False,
            "long_tp_reached": False,
            "short_tp_reached": False,
            "long_tp_dist_pct": long_tp_dist_pct,
            "short_tp_dist_pct": short_tp_dist_pct,
            # --- RSI/MACD-compat ---
            "rsi": rsi_ltf_now,
            "rsi_series": rsi_series,
            "rsi_middle": CONFIG.MSTT_LTF_RSI_BUY_MIN,
            "macd_hist": 0.0,
            "macd_hist_prev": None,
            "macd_hist_expanding_up": False,
            "macd_hist_expanding_down": False,
            "macd_hist_series": None,
            "long_macd_rsi_ok": long_cond_ok,
            "short_macd_rsi_ok": short_cond_ok,
            "long_cond_ok": long_cond_ok,
            "short_cond_ok": short_cond_ok,
            "long_entry": long_entry,
            "short_entry": short_entry,
            # --- zones/PSAR (niet dwingend in MSTT-modus) ---
            "entry_long_zone": None,
            "entry_short_zone": None,
            "opposite_supply": None,
            "opposite_demand": None,
            "zones_count": 0,
            "zones_all": [],
            "psar": psar_now,
            "psar_trend": psar_trend,
            "psar_series": psar,
            "trend_series": psar_trend_s,
            "psar_flip_age_long": None,
            "psar_flip_age_short": None,
            "flip_start_long": None,
            "flip_start_short": None,
            "atr": atr_now,
            "atr_filter_enabled": False,
            "atr_filter_ok": True,
            "atr_filter_reason": "MSTT: geen ATR-filter",
            "atr_ratio": 1.0,
            "atr_ratio_series": atr_ratio_series(df),
            "high_series": df["high"],
            "low_series": df["low"],
        }
    except Exception as e:
        log.error(f"analyse_entry_mstt fout: {e}")
        return {"ok": False}


def compute_tp_rr(entry, sl, direction, rr=1.5):
    if entry <= 0 or sl is None or sl <= 0:
        return None, None, "INVALID_INPUT"

    risk = abs(entry - sl)
    if risk <= 0:
        return None, None, "INVALID_RISK"

    if direction == "LONG":
        tp = entry + rr * risk
        if tp <= entry:
            return None, None, "TP_BELOW_ENTRY"
    else:
        tp = entry - rr * risk
        if tp >= entry:
            return None, None, "TP_ABOVE_ENTRY"

    return tp, rr, "RR_FIXED_FICTIVE"


# PERSISTENTIE
# =====================================================================
def serialize_position(p):
    d = asdict(p)
    d["entry_time"] = p.entry_time.isoformat() if p.entry_time else None
    return d


def serialize_trade(t):
    d = asdict(t)
    d["entry_time"] = t.entry_time.isoformat() if t.entry_time else None
    d["exit_time"] = t.exit_time.isoformat() if t.exit_time else None
    return d


def save_state(bot):
    try:
        with bot.lock:
            state = {
                "saved_at": ams_now().isoformat(),
                "version": "v180-minprofit-trail",
                "paper_balance": bot.paper_balance,
                "live_balance": bot.live_balance,
                "mode": bot.mode,
                "auto_trade": bot.auto_trade,
                "day_start_equity": bot.day_start_equity,
                "day_start_date": bot.day_start_date.isoformat() if bot.day_start_date else None,
                "realized_today": bot.realized_today,
                "halted_for_day": bot.halted_for_day,
                "leverage_per_coin": dict(CONFIG.LEVERAGE_PER_COIN),
                "positions": [serialize_position(p) for p in bot.positions],
                "closed_trades": [serialize_trade(t) for t in bot.closed_trades],
                "last_close_ts": {k: float(v) for k, v in bot._last_close_ts.items()},
            }
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log.error(f"save_state fout: {e}")


def load_state():
    try:
        if not os.path.exists(STATE_FILE):
            return None
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return None


# =====================================================================
# STATE
# =====================================================================
@dataclass
class Position:
    coin: str
    symbol: str
    side: str
    entry_price: float
    size: float
    sl_price: float
    tp_price: float
    sl_source: str
    rr: float
    entry_time: datetime
    entry_zone_kind: str = ""
    entry_zone_top: float = 0.0
    entry_zone_bottom: float = 0.0
    current_price: float = 0.0
    unrealized_pnl: float = 0.0
    tp_source: str = ""
    flip_start_level: float = 0.0
    reserved_usdc: float = 0.0
    leverage: int = 1
    margin_mode: str = "isolated"
    liq_price: float = 0.0
    margin_used_usdc: float = 0.0
    okx_order_id: str = ""
    okx_clord_id: str = ""
    okx_algo_id: str = ""
    okx_algo_clord_id: str = ""
    okx_last_fill_px: float = 0.0
    risk_usdc_at_entry: float = 0.0
    risk_pct_at_entry: float = 0.0
    sl_distance_pct_at_entry: float = 0.0
    slippage_assumption_pct: float = 0.0
    roundtrip_cost_pct: float = 0.0
    risk_usdc_after_fees: float = 0.0
    entry_reason: str = ""
    adopted_from_okx: bool = False
    flip_age_at_entry: int = -1
    net_unrealized_pnl: float = 0.0
    reduce_only: bool = False
    gf_line_at_entry: float = 0.0
    fictive_sl_at_entry: float = 0.0
    entry_ref_at_setup: float = 0.0
    triangle_bar_offset: int = 0
    tp_dist_pct_at_entry: float = 0.0
    initial_size: float = 0.0
    tp1_done: bool = False
    tp2_done: bool = False
    tp3_done: bool = False
    partial_pnl_usdc: float = 0.0
    partial_count: int = 0
    be_sl_applied: bool = False             # v178: break-even-SL na TP1 actief
    be_sl_price: float = 0.0                # v178: break-even-SL-niveau
    be_sl_attempts: int = 0                 # v178: amend-pogingen (LIVE)
    be_sl_pending: bool = False             # v178: wacht op OKX-amend
    be_sl_waiting: bool = False             # v180: wacht tot prijs voorbij vloer zit
    be_sl_wait_reason: str = ""             # v180: reden waarom de BE-SL wacht
    tp1_price: float = 0.0                  # v187: MSTT TP1 (33% partial)
    tp2_price: float = 0.0                  # v187: MSTT TP2 (33% partial)
    mstt_mode: str = ""                     # v187: EXTENDED of DEFAULT (Golden Rule)

    def update_pnl(self, price):
        self.current_price = price
        contract_size = CONFIG.get_contract_size(self.coin)
        if self.side == "LONG":
            self.unrealized_pnl = (price - self.entry_price) * self.size * contract_size
        else:
            self.unrealized_pnl = (self.entry_price - price) * self.size * contract_size
        try:
            exit_costs = estimate_close_costs(self.coin, price, self.size)
            self.net_unrealized_pnl = self.unrealized_pnl - exit_costs
        except Exception:
            self.net_unrealized_pnl = self.unrealized_pnl


@dataclass
class ClosedTrade:
    coin: str
    side: str
    entry_price: float
    exit_price: float
    size: float
    entry_time: datetime
    exit_time: datetime
    realized_pnl: float
    fees: float
    exit_reason: str
    sl_source: str
    rr: float
    leverage: int = 1
    margin_mode: str = "isolated"
    risk_usdc_at_entry: float = 0.0
    risk_pct_at_entry: float = 0.0
    sl_distance_pct_at_entry: float = 0.0
    slippage_assumption_pct: float = 0.0
    entry_slippage_actual_pct: float = 0.0
    exit_slippage_actual_pct: float = 0.0
    total_slippage_actual_pct: float = 0.0
    slippage_ratio: float = 0.0
    fees_estimated_usdc: float = 0.0
    entry_reason: str = ""
    flip_age_at_entry: int = -1
    net_unrealized_at_exit: float = 0.0
    reduce_only_close: bool = False
    partial_take: bool = False
    fictive_sl_at_entry: float = 0.0
    entry_ref_at_setup: float = 0.0
    triangle_bar_offset: int = 0
    tp_capped: bool = False                 # v174


# =====================================================================
# OKX TICKER
# =====================================================================
class OKXTicker:
    def __init__(self, symbols):
        self.symbols = symbols
        self.prices = {}
        self.lock = threading.RLock()
        self._ws = None
        self._thread = None
        self._stop = False
        self._last_error = ""
        self._connected = False
        self._last_msg_time = 0.0
        self._url_in_use = ""
        self._url_idx = 0

    def start(self):
        if not HAS_WEBSOCKET:
            log.warning("websocket-client niet geinstalleerd - fallback naar REST prijzen")
            return
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass

    def get_price(self, symbol):
        with self.lock:
            return self.prices.get(symbol)

    def is_connected(self) -> bool:
        return self._connected

    def get_ws_info(self) -> Dict[str, Any]:
        return {
            "connected": self._connected,
            "url": self._url_in_use,
            "last_error": self._last_error,
            "last_msg_age_sec": (time.time() - self._last_msg_time)
                                 if self._last_msg_time > 0 else -1,
            "symbols_seen": len(self.prices),
        }

    def _current_url(self) -> str:
        if self._url_idx == 0:
            return CONFIG.WS_PUBLIC_URL
        return CONFIG.WS_PUBLIC_URL_FALLBACK

    def _run(self):
        while not self._stop:
            url = self._current_url()
            self._url_in_use = url
            try:
                self._ws = WebSocketApp(
                    url,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_error=self._on_error,
                    on_close=self._on_close,
                )
                self._ws.run_forever(
                    ping_interval=20,
                    ping_timeout=10,
                    skip_utf8_validation=True,
                )
            except Exception as e:
                self._last_error = f"{type(e).__name__}: {e}"
            finally:
                self._connected = False
                try:
                    if self._ws:
                        self._ws.close()
                except Exception:
                    pass

            if self._stop:
                break

            # v176: exponentiele backoff met jitter ipv vaste delay
            self._ws_fail_run = getattr(self, "_ws_fail_run", 0) + 1
            delay = min(300.0, float(CONFIG.WS_RECONNECT_DELAY)
                        * (2.0 ** min(self._ws_fail_run - 1, 6)))
            delay *= (1.0 + _random_mod.random() * 0.25)
            log.info(f"WS herverbind probeer {self._ws_fail_run} over {delay:.0f}s "
                     f"(vorige fout: {self._last_error or 'verbinding gesloten'})")
            time.sleep(delay)

    def _on_open(self, ws):
        self._ws_fail_run = 0
        self._connected = True
        self._last_error = ""
        self._last_msg_time = time.time()
        args = [{"channel": "tickers", "instId": s} for s in self.symbols]
        sub = {"op": "subscribe", "args": args}
        try:
            ws.send(json.dumps(sub))
            log.info(f"WS verbonden ({self._url_in_use}) - "
                     f"{len(self.symbols)} X-Perps tickers: {self.symbols}")
        except Exception as e:
            self._last_error = f"subscribe fail: {e}"

    def _on_message(self, ws, message):
        try:
            self._last_msg_time = time.time()
            data = json.loads(message)
            evt = data.get("event")
            if evt == "error":
                self._last_error = f"WS event=error: {data.get('msg', '')}"
                return
            if evt == "subscribe":
                return
            arg = data.get("arg", {}) or {}
            if arg.get("channel") != "tickers":
                return
            for item in data.get("data", []) or []:
                inst = item.get("instId")
                price = item.get("last")
                if inst and price is not None:
                    try:
                        with self.lock:
                            self.prices[inst] = float(price)
                    except Exception:
                        pass
        except Exception:
            pass

    def _on_error(self, ws, error):
        try:
            self._last_error = f"{type(error).__name__}: {error}"
        except Exception:
            self._last_error = str(error)

    def _on_close(self, ws, *args):
        self._connected = False


# =====================================================================
# OKX EXCHANGE (REST v5)  — identiek aan v173
# =====================================================================
# =====================================================================
# v176 FIX 2: CIRCUIT BREAKER + EXPONENTIELE BACKOFF
#   - Na een totale REST-fout (alle bases) stopt de client tijdelijk
#     met spam-callen: NET_BACKOFF_BASE * 2^streak (max NET_BACKOFF_MAX)
#     plus 0..25% jitter. Gedurende de backoff faalt _private direct
#     (fast-fail) zonder de exchange te raken en zonder logspam.
# =====================================================================
NET_BACKOFF_BASE_SEC = float(_os_mod.getenv("NET_BACKOFF_BASE_SEC", "2.0"))
NET_BACKOFF_MAX_SEC = float(_os_mod.getenv("NET_BACKOFF_MAX_SEC", "300.0"))


class OKXExchange:
    def __init__(self, api_key, api_secret, passphrase):
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.base = CONFIG.OKX_REST
        self.base_fallback = CONFIG.OKX_REST_FALLBACK
        self._session = requests.Session()
        self._session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self._lock = threading.RLock()
        self._last_balance_error = ""
        self._last_order_error = ""
        self._xperp_instruments: Dict[str, str] = {}
        # v190: meta van de laatste K-line API-respons (code/msg/data_len)
        self._last_kline_meta: Dict[str, Any] = {}
        self._last_http_status: Optional[int] = None
        self._active_base = self.base
        self._base_lock = threading.RLock()
        self._contract_sizes: Dict[str, float] = {}
        # v176: circuit breaker / backoff state
        self._cb_lock = threading.RLock()
        self._cb_until = 0.0
        self._fail_streak = 0
        self._net_dedup = NetworkLogDedup()
        # v182: server-time offset tegen OKX 50102 "Timestamp request expired"
        self._ts_offset_ms = 0          # servertijd - lokale tijd (ms)
        self._ts_offset_lock = threading.RLock()

    @property
    def apiKey(self):
        return self.api_key

    def _get_base(self) -> str:
        with self._base_lock:
            return self._active_base

    def _set_active_base(self, base: str):
        with self._base_lock:
            if self._active_base != base:
                log.info(f"OKX REST base gewisseld: {self._active_base} -> {base}")
            self._active_base = base

    @property
    def last_kline_meta(self) -> Dict[str, Any]:
        return dict(self._last_kline_meta or {})

    def _public_get(self, path, params=None):
        try:
            r = self._session.get(self._get_base() + path, params=params or {}, timeout=15)
            try:
                self._last_http_status = int(r.status_code)
            except Exception:
                self._last_http_status = None
            if r.status_code != 200:
                return None
            return r.json()
        except Exception:
            self._last_http_status = None
            return None

    def sync_server_time(self) -> bool:
        """v182: haal de OKX-servertijd op en bewaar het verschil met de lokale klok."""
        local_before = time.time() * 1000.0
        j = self._public_get("/api/v5/public/time")
        local_after = time.time() * 1000.0
        if not isinstance(j, dict) or j.get("code") not in (None, "0"):
            log.warning("[timesync] /public/time mislukt - offset blijft ongewijzigd")
            return False
        rows = j.get("data") or []
        if not rows:
            return False
        try:
            server_ms = float(rows[0].get("ts", 0))
        except (TypeError, ValueError):
            return False
        # rtti-middeling: server-tijd viel tussen local_before en local_after
        local_mid = (local_before + local_after) / 2.0
        with self._ts_offset_lock:
            self._ts_offset_ms = server_ms - local_mid
        drift = self._ts_offset_ms / 1000.0
        if abs(drift) > 1.0:
            log.warning(
                f"[timesync] PC-klok wijkt {drift:+.1f}s af van OKX-server - "
                f"offset wordt toegepast (overweeg Windows-tijdsynchronisatie aan te zetten)")
        else:
            log.info(f"[timesync] OKX-servertijd gesynchroniseerd (drift {drift:+.2f}s)")
        return True

    def _tf_okx(self, interval):
        m = {
            "1": "1m", "5": "5m", "15": "15m", "30": "30m",
            "60": "1H", "240": "4H", "720": "12H", "1440": "1D",
            "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
            "1H": "1H", "4H": "4H", "12H": "12H", "1D": "1D",
        }
        return m.get(str(interval), "1H")

    def _kline_meta(self, path, resp, rows):
        """v190: bewaar retourcode, msg en data_len van de laatste
        K-line call voor diagnostiek in fetch_mstt_htf()."""
        if isinstance(resp, dict):
            code = str(resp.get("code", ""))
            msg = str(resp.get("msg", ""))
        else:
            code = f"HTTP {self._last_http_status}" if self._last_http_status else "no-response"
            msg = ""
        self._last_kline_meta = {
            "path": path,
            "instId": self._last_kline_meta.get("instId", ""),
            "code": code,
            "msg": msg,
            "data_len": len(rows or []),
        }

    def fetch_ohlcv(self, instId, interval, limit=300):
        """v190: paginated fetch - haalt tot HISTORY_BARS_MAX candles op
        (recent via /market/candles, oudere via /market/history-candles
        met after/before-cursors), zodat de recursieve filters
        (N-Pole GF, STD, KAMA, MACD, EMA) identiek aan TradingView
        kunnen convergeren. Paginering loopt door tot de limit (of het
        einde van de beschikbare historie) bereikt is; voor de 1H-HTF
        betekent dat minimaal 60 candles. De laatste API-retour
        (code/msg/data_len) wordt bewaard in _last_kline_meta."""
        bar = self._tf_okx(interval)
        limit = int(max(1, min(int(limit), HISTORY_BARS_MAX)))
        min_bars = min(60, limit)
        all_rows: Dict[int, list] = {}
        self._last_kline_meta = {"instId": instId, "bar": bar,
                                 "path": "candles", "code": "",
                                 "msg": "", "data_len": 0}

        def _parse(rows):
            out = []
            for row in rows or []:
                if len(row) < 6:
                    continue
                try:
                    out.append([
                        int(row[0]),
                        float(row[1]), float(row[2]), float(row[3]),
                        float(row[4]), float(row[5]),
                    ])
                except Exception:
                    continue
            return out

        # Pagina 1: meest recente candles (max 300 per call). 'after'/
        # 'before' zijn hier cursors: after=ts geeft candles ouder dan
        # ts, before=ts geeft candles nieuwer dan ts.
        data = self._public_get("/api/v5/market/candles",
                                {"instId": instId, "bar": bar,
                                 "limit": str(min(limit, 300))})
        rows1 = (data.get("data") or []) if isinstance(data, dict) else []
        self._kline_meta("candles", data, rows1)
        if not data or data.get("code") != "0":
            return []
        for r in _parse(rows1):
            all_rows[r[0]] = r

        # Oudere pagina's: 'after' = ouder dan de oudste bekende ts.
        # /market/candles heeft beperkte diepte; verder terug via
        # history-candles (max 100 per call, zelfde after/before-semantiek).
        while len(all_rows) < limit:
            oldest = min(all_rows.keys()) if all_rows else None
            if oldest is None:
                break
            hist = self._public_get("/api/v5/market/history-candles",
                                    {"instId": instId, "bar": bar,
                                     "after": str(oldest), "limit": "100"})
            hist_rows = (hist.get("data") or []) if isinstance(hist, dict) else []
            if hist is not None and hist.get("code") == "0":
                self._kline_meta("history-candles", hist, hist_rows)
            if not hist or hist.get("code") != "0":
                break
            new_added = 0
            for r in _parse(hist_rows):
                if r[0] not in all_rows:
                    all_rows[r[0]] = r
                    new_added += 1
            if new_added == 0:
                break  # einde van de beschikbare historie

        out = [all_rows[k] for k in sorted(all_rows.keys())]
        if len(out) < min_bars:
            meta = self._last_kline_meta
            log.warning(f"[klines] {instId} {bar}: {len(out)} candles "
                        f"(< {min_bars}) - code={meta.get('code', '?')} "
                        f"msg={meta.get('msg', '')!r} path={meta.get('path', '?')}")
        return out[-limit:]

    def fetch_ticker_price(self, instId):
        data = self._public_get("/api/v5/market/ticker", {"instId": instId})
        if not data or data.get("code") != "0":
            return None
        rows = data.get("data", []) or []
        if not rows:
            return None
        try:
            return float(rows[0].get("last"))
        except Exception:
            return None

    def discover_xperp_instruments(self) -> Dict[str, str]:
        # v190: X-Perps leven onder instType=FUTURES met ruleType=xperp;
        # het volledige instId (incl. numeriek contract-suffix, bv.
        # BTC-USD_UM_XPERP-310404) komt uit deze discovery.
        data = self._public_get("/api/v5/public/instruments",
                                {"instType": "FUTURES"})
        if not data or data.get("code") != "0":
            code = str(data.get("code", "")) if isinstance(data, dict) else (
                f"HTTP {self._last_http_status}" if self._last_http_status else "no-response")
            msg = str(data.get("msg", "")) if isinstance(data, dict) else ""
            log.error(f"Kon X-Perps instrumenten niet ophalen "
                      f"(instType=FUTURES): code={code} msg={msg!r}")
            return {}

        result = {}
        rows = data.get("data", []) or []
        n_xperp = 0
        for inst in rows:
            rule_type = str(inst.get("ruleType", "")).lower()
            if rule_type != "xperp":
                continue
            n_xperp += 1
            state = str(inst.get("state", "")).lower()
            if state and state != "live":
                continue

            inst_id = inst.get("instId", "")
            parts = inst_id.split("-")
            if len(parts) >= 1:
                coin = parts[0].upper()
                if coin in CONFIG.BASE_COINS:
                    ct_val = inst.get("ctVal")
                    if ct_val:
                        try:
                            self._contract_sizes[coin] = float(ct_val)
                            CONFIG.set_dynamic_contract_size(coin, float(ct_val))
                            log.info(f"Contract size {coin}: {ct_val}")
                        except Exception:
                            pass

                    tick_sz = inst.get("tickSz")
                    if tick_sz:
                        try:
                            CONFIG.set_dynamic_tick_size(coin, float(tick_sz))
                            log.info(f"Tick size {coin}: {tick_sz}")
                        except Exception:
                            pass

                    if coin not in result:
                        result[coin] = inst_id
                    else:
                        existing = result[coin]
                        if len(inst_id) > len(existing):
                            result[coin] = inst_id

        self._xperp_instruments = result
        log.info(f"X-Perps instrumenten (instType=FUTURES, ruleType=xperp): "
                 f"{n_xperp} gevonden, {len(result)} in gebruik: {result}")
        return result

    def get_xperp_instid(self, coin: str) -> Optional[str]:
        if not self._xperp_instruments:
            self.discover_xperp_instruments()
        return self._xperp_instruments.get(coin.upper())

    def _sign_headers(self, method, request_path, body_str):
        # v182: gebruik lokale tijd + server-offset (tegen OKX 50102)
        now_utc = datetime.now(timezone.utc) + timedelta(milliseconds=self._ts_offset_ms)
        ts = now_utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now_utc.microsecond // 1000:03d}Z"
        msg = ts + method.upper() + request_path + body_str
        sig = base64.b64encode(
            hmac.new(
                self.api_secret.encode("utf-8"),
                msg.encode("utf-8"),
                hashlib.sha256,
            ).digest()
        ).decode("ascii")
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": sig,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }
        if CONFIG.SIMULATED == "1":
            headers["x-simulated-trading"] = "1"
        return headers

    def _private(self, method, path, params=None, body=None, tag="generic"):
        if not self.api_key or not self.api_secret or not self.passphrase:
            msg = "geen API keys"
            self._last_balance_error = msg
            self._last_order_error = msg
            return None

        body_str = ""
        if body is not None:
            body_str = json.dumps(body, separators=(",", ":"))

        request_path = path
        if method == "GET" and params:
            qs = urlencode(params)
            request_path = f"{path}?{qs}"

        # v176: fast-fail tijdens backoff-venster (geen call, geen logspam)
        now = time.time()
        with self._cb_lock:
            if now < self._cb_until:
                return None

        bases_to_try = [self._get_base()]
        alt = self.base_fallback if self._get_base() == self.base else self.base
        if alt and alt not in bases_to_try:
            bases_to_try.append(alt)

        last_detail = ""
        for base in bases_to_try:
            # v182: max 1 extra poging na automatische servertijd-sync bij 50102
            retried_ts = False
            attempt = 0
            while attempt < 2:
                attempt += 1
                try:
                    headers = self._sign_headers(method, request_path, body_str)
                    url = base + request_path
                    with self._lock:
                        if method == "GET":
                            r = self._session.get(url, headers=headers, timeout=15)
                        else:
                            r = self._session.post(url, headers=headers,
                                                   data=body_str, timeout=15)
                    text = r.text or ""
                    if r.status_code != 200:
                        detail = f"HTTP {r.status_code} @ {base} - {text[:400]}"
                        last_detail = detail
                        # v182: timestamp verlopen -> servertijd syncen en 1x opnieuw
                        if not retried_ts and "50102" in text:
                            retried_ts = True
                            log.warning(f"[private:{tag}] 50102 Timestamp request expired "
                                        f"@ {base} -> servertijd opnieuw syncen en retry")
                            self.sync_server_time()
                            continue
                        break
                    try:
                        j = r.json()
                    except Exception:
                        last_detail = f"geen JSON @ {base} - {text[:400]}"
                        break
                    if isinstance(j, dict) and j.get("code") not in (None, "0"):
                        detail = f"code={j.get('code')} msg={j.get('msg')} data={j.get('data')}"
                        if tag == "balance":
                            self._last_balance_error = detail
                        else:
                            self._last_order_error = detail
                        log.error(f"[private:{tag}] {path} -> {detail}")
                        # v182: 50102 ook in JSON-body -> timesync + 1x retry
                        if j.get("code") == "50102" and not retried_ts:
                            retried_ts = True
                            log.warning(f"[private:{tag}] 50102 -> servertijd opnieuw syncen en retry")
                            self.sync_server_time()
                            continue
                        if j.get("code") in ("50109", "50110", "50111", "50112"):
                            last_detail = detail
                            break
                        return j
                    else:
                        if tag == "balance":
                            self._last_balance_error = ""
                        else:
                            self._last_order_error = ""
                        self._set_active_base(base)
                        # v176: herstel -> circuit breaker reset + recovery-log
                        with self._cb_lock:
                            had_outage = self._fail_streak > 0
                            self._fail_streak = 0
                            self._cb_until = 0.0
                        if had_outage:
                            self._net_dedup.recovered(
                                f"private:{path}",
                                f"[private:{tag}] {path} -> connectiviteit hersteld @ {base}")
                        return j
                except Exception as e:
                    self._net_dedup.error(
                        f"private:{path}:{type(e).__name__}",
                        f"[private:{tag}] {path} -> netwerkfout: {type(e).__name__} @ {base}")
                    last_detail = f"{type(e).__name__} @ {base}: {e}"
                    break

        self._last_balance_error = last_detail or "onbekende fout"
        self._last_order_error = last_detail or "onbekende fout"

        # v176: exponentiele backoff met jitter in plaats van direct-opnieuw spam
        with self._cb_lock:
            self._fail_streak += 1
            streak = self._fail_streak
            delay = min(NET_BACKOFF_MAX_SEC,
                        NET_BACKOFF_BASE_SEC * (2.0 ** min(streak - 1, 8)))
            delay *= (1.0 + _random_mod.random() * 0.25)
            self._cb_until = time.time() + delay

        self._net_dedup.error(
            f"private:{path}:total",
            f"[private:{tag}] {path} -> ALLE BASES MISLUKT: {last_detail} "
            f"(backoff {delay:.0f}s, streak {streak})")
        return None

    def fetch_balance(self):
        data = self._private("GET", "/api/v5/account/balance", tag="balance")
        result = {}
        if not data or data.get("code") != "0":
            return result
        rows = data.get("data", []) or []
        if not rows:
            return result
        details = rows[0].get("details", []) or []
        for item in details:
            sym = item.get("ccy")
            try:
                eq = float(item.get("eq", 0) or 0)
            except Exception:
                eq = 0.0
            try:
                avail = float(item.get("availBal", 0) or 0)
            except Exception:
                avail = 0.0
            try:
                frozen = float(item.get("frozenBal", 0) or 0)
            except Exception:
                frozen = 0.0
            if sym:
                result[sym] = {"total": eq, "avail": avail, "frozen": frozen}
        return result

    def fetch_usd_balance_details(self) -> Dict[str, float]:
        bal = self.fetch_balance()
        if not isinstance(bal, dict):
            return {"total": 0.0, "avail": 0.0, "frozen": 0.0}
        for ccy in ("USDC", "USDT", "USD"):
            if ccy in bal:
                return {
                    "total": float(bal[ccy].get("total", 0.0)),
                    "avail": float(bal[ccy].get("avail", 0.0)),
                    "frozen": float(bal[ccy].get("frozen", 0.0)),
                    "ccy": ccy,
                }
        return {"total": 0.0, "avail": 0.0, "frozen": 0.0}

    def fetch_positions(self, instType="FUTURES") -> Optional[List[Dict]]:
        """v175: geeft None terug bij FALENDE call (timeout/netwerk),
        zodat een mislukte fetch NOOIT gelijk staat aan 'geen posities'."""
        data = self._private("GET", "/api/v5/account/positions",
                              params={"instType": instType}, tag="positions")
        if not isinstance(data, dict):
            return None
        if data.get("code") != "0":
            return None
        return data.get("data", []) or []

    def close_position_market(self, instId, posSide="net", mgnMode="isolated"):
        body = {
            "instId": instId,
            "mgnMode": mgnMode,
            "posSide": posSide,
            "autoCxl": True,
        }
        resp = self._private("POST", "/api/v5/trade/close-position", body=body, tag="close")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response"}
        if resp.get("code") != "0":
            return {"ok": False, "error": resp}
        return {"ok": True, "result": resp}

    def set_leverage(self, instId, lever, mgnMode="isolated", posSide="net"):
        body = {
            "instId": instId,
            "lever": str(int(lever)),
            "mgnMode": mgnMode,
            "posSide": posSide,
        }
        resp = self._private("POST", "/api/v5/account/set-leverage", body=body, tag="leverage")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response"}
        if resp.get("code") != "0":
            return {"ok": False, "error": resp}
        return {"ok": True, "result": resp}

    def create_market_order(self, instId, side, size, tdMode="isolated",
                             posSide=None, lever=None, clOrdId=None,
                             reduce_only=False):
        body = {
            "instId": instId,
            "tdMode": tdMode,
            "side": side,
            "ordType": "market",
            "sz": str(int(size)),
        }
        if lever is not None:
            body["lever"] = str(int(lever))
        if posSide is not None:
            body["posSide"] = posSide
        if clOrdId:
            body["clOrdId"] = clOrdId
        if reduce_only:
            body["reduceOnly"] = "true"

        resp = self._private("POST", "/api/v5/trade/order", body=body, tag="order")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response"}
        if resp.get("code") != "0":
            return {"ok": False, "error": resp}
        return {"ok": True, "result": resp}

    def fetch_order(self, instId, ordId=None, clOrdId=None) -> Optional[Dict]:
        params = {"instId": instId}
        if ordId:
            params["ordId"] = ordId
        elif clOrdId:
            params["clOrdId"] = clOrdId
        else:
            return None
        data = self._private("GET", "/api/v5/trade/order", params=params, tag="order_info")
        if not data or data.get("code") != "0":
            return None
        rows = data.get("data", []) or []
        return rows[0] if rows else None

    def _oco_ref_price(self, instId, fill_price=None):
        if fill_price is not None and fill_price > 0:
            return float(fill_price)
        return self.fetch_ticker_price(instId)

    def clamp_oco_prices(self, coin, close_side, tp, sl, ref_price,
                         min_gap_pct=0.0015):
        tp = quantize_price(coin, float(tp))
        sl = quantize_price(coin, float(sl))
        gap = max(min_gap_pct, 0.0)
        if ref_price is None or ref_price <= 0:
            return tp, sl, ref_price
        ref = float(ref_price)

        if close_side == "sell":
            tp_min = quantize_price(coin, ref * (1.0 + gap))
            sl_max = quantize_price(coin, ref * (1.0 - gap))
            if tp <= ref:
                tp = tp_min
            if sl >= ref:
                sl = sl_max
        else:
            tp_max = quantize_price(coin, ref * (1.0 - gap))
            sl_min = quantize_price(coin, ref * (1.0 + gap))
            if tp >= ref:
                tp = tp_max
            if sl <= ref:
                sl = sl_min
        return tp, sl, ref

    def _oco_side_ok(self, close_side, last, tp, sl):
        if last is None or last <= 0:
            return True
        if close_side == "sell":
            return sl < last < tp
        return tp < last < sl

    def place_algo_oco(self, instId, side, size, tp_trigger_px, sl_trigger_px,
                       tdMode="isolated", posSide="net", clOrdId=None,
                       fill_price=None):
        coin = str(instId).split("-")[0].upper()
        size_f = float(size)
        if size_f < 1:
            return {"ok": False, "error": "size < 1 contract"}

        ref = self._oco_ref_price(instId, fill_price)
        tp, sl, ref = self.clamp_oco_prices(coin, side, tp_trigger_px,
                                            sl_trigger_px, ref)
        if ref and not self._oco_side_ok(side, ref, tp, sl):
            return {"ok": False,
                    "error": f"OCO-prijzen ongeldig t.o.v. last {ref}: "
                             f"TP={tp} SL={sl} side={side}",
                    "tp_used": tp, "sl_used": sl, "last": ref}

        def _fmt(x):
            return f"{x:.10f}".rstrip("0").rstrip(".")

        body = {
            "instId": instId,
            "tdMode": tdMode,
            "side": side,
            "posSide": posSide,
            "ordType": "oco",
            "sz": f"{size_f:.10g}",
            "tpTriggerPx": _fmt(tp),
            "tpOrdPx": "-1",
            "slTriggerPx": _fmt(sl),
            "slOrdPx": "-1",
        }
        if clOrdId:
            body["algoClOrdId"] = clOrdId

        resp = self._private("POST", "/api/v5/trade/order-algo", body=body, tag="algo")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response",
                    "tp_used": tp, "sl_used": sl, "last": ref}
        if resp.get("code") != "0":
            fresh = self.fetch_ticker_price(instId)
            if fresh and fresh != ref:
                tp2, sl2, _ = self.clamp_oco_prices(coin, side, tp, sl, fresh)
                if (tp2, sl2) != (tp, sl) and self._oco_side_ok(side, fresh, tp2, sl2):
                    body["tpTriggerPx"] = _fmt(tp2)
                    body["slTriggerPx"] = _fmt(sl2)
                    resp = self._private("POST", "/api/v5/trade/order-algo",
                                         body=body, tag="algo")
                    if resp and resp.get("code") == "0":
                        return {"ok": True, "result": resp,
                                "tp_used": tp2, "sl_used": sl2, "last": fresh}
            err = resp.get("data") or resp
            return {"ok": False, "error": err, "resp": resp,
                    "tp_used": tp, "sl_used": sl, "last": ref}
        return {"ok": True, "result": resp, "tp_used": tp, "sl_used": sl, "last": ref}

    def place_sl_only_algo(self, instId, side, size, sl_trigger_px,
                           tdMode="isolated", posSide="net", clOrdId=None):
        coin = str(instId).split("-")[0].upper()
        sl = quantize_price(coin, float(sl_trigger_px))
        body = {
            "instId": instId,
            "tdMode": tdMode,
            "side": side,
            "posSide": posSide,
            "ordType": "conditional",
            "sz": f"{float(size):.10g}",
            "reduceOnly": "true",
            "slTriggerPx": f"{sl:.10f}".rstrip("0").rstrip("."),
            "slOrdPx": "-1",
        }
        if clOrdId:
            body["algoClOrdId"] = clOrdId
        resp = self._private("POST", "/api/v5/trade/order-algo", body=body, tag="algo")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response"}
        if resp.get("code") != "0":
            return {"ok": False, "error": resp.get("data") or resp}
        return {"ok": True, "result": resp}

    def place_oco_protected(self, instId, side, size, tp_trigger_px, sl_trigger_px,
                            tdMode="isolated", posSide="net", clOrdId=None,
                            fill_price=None):
        res = self.place_algo_oco(instId, side, size, tp_trigger_px, sl_trigger_px,
                                  tdMode=tdMode, posSide=posSide,
                                  clOrdId=clOrdId, fill_price=fill_price)
        if res.get("ok"):
            res["mode"] = "oco"
            return res

        sl_used = res.get("sl_used") or sl_trigger_px
        log.warning(f"[oco-protected] OCO geweigerd voor {instId}: "
                    f"{res.get('error')} -> SL-only fallback")
        fb = self.place_sl_only_algo(instId, side, size, sl_used,
                                     tdMode=tdMode, posSide=posSide,
                                     clOrdId=(clOrdId + "s") if clOrdId else None)
        if fb.get("ok"):
            fb["mode"] = "sl_only"
            fb["tp_used"] = res.get("tp_used", tp_trigger_px)
            fb["sl_used"] = sl_used
            fb["oco_error"] = res.get("error")
            return fb
        fb["mode"] = "failed"
        fb["oco_error"] = res.get("error")
        return fb

    def cancel_algo(self, instId, algoId=None, algoClOrdId=None):
        body = {"instId": instId}
        if algoId:
            body["algoId"] = algoId
        elif algoClOrdId:
            body["algoClOrdId"] = algoClOrdId
        else:
            return {"ok": False, "error": "no_algo_id"}
        resp = self._private("POST", "/api/v5/trade/cancel-algos",
                              body=[body], tag="cancel_algo")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response"}
        if resp.get("code") != "0":
            return {"ok": False, "error": resp}
        return {"ok": True, "result": resp}

    def amend_algo(self, instId, algoId, new_tp=None, new_sl=None, close_side=None):
        if new_tp is None and new_sl is None:
            return {"ok": False, "error": "nothing_to_amend"}

        coin = str(instId).split("-")[0].upper()
        if new_tp:
            new_tp = quantize_price(coin, float(new_tp))
        if new_sl:
            new_sl = quantize_price(coin, float(new_sl))

        if close_side:
            last = self.fetch_ticker_price(instId)
            if last and last > 0:
                if close_side == "sell":
                    if new_sl is not None and new_sl >= last:
                        self._last_order_error = ""
                        log.warning(f"[amend-algo] {instId}: nieuwe SL {new_sl} >= "
                                    f"last {last} -> amend SL overgeslagen")
                        new_sl = None
                    if new_tp is not None and new_tp <= last:
                        log.warning(f"[amend-algo] {instId}: nieuwe TP {new_tp} <= "
                                    f"last {last} -> amend TP overgeslagen")
                        new_tp = None
                else:
                    if new_sl is not None and new_sl <= last:
                        log.warning(f"[amend-algo] {instId}: nieuwe SL {new_sl} <= "
                                    f"last {last} -> amend SL overgeslagen")
                        new_sl = None
                    if new_tp is not None and new_tp >= last:
                        log.warning(f"[amend-algo] {instId}: nieuwe TP {new_tp} >= "
                                    f"last {last} -> amend TP overgeslagen")
                        new_tp = None
                if new_tp is None and new_sl is None:
                    return {"ok": False, "error": "amend_skipped_wrong_side",
                            "last": last}

        body = {
            "instId": instId,
            "algoId": algoId,
            "newTpTriggerPx": f"{new_tp:.10f}".rstrip("0").rstrip(".") if new_tp else "",
            "newSlTriggerPx": f"{new_sl:.10f}".rstrip("0").rstrip(".") if new_sl else "",
        }
        resp = self._private("POST", "/api/v5/trade/amend-algos", body=body, tag="amend_algo")
        if resp is None:
            return {"ok": False, "error": self._last_order_error or "no_response"}
        if resp.get("code") != "0":
            return {"ok": False, "error": resp}
        return {"ok": True, "result": resp}

    def fetch_algo_orders_pending(self, instId=None) -> List[Dict]:
        out: List[Dict] = []
        for _ord_type in ("oco", "conditional"):
            params = {"ordType": _ord_type}
            if instId:
                params["instId"] = instId
            data = self._private("GET", "/api/v5/trade/orders-algo-pending",
                                  params=params, tag="algo_list")
            if not data or data.get("code") != "0":
                continue
            out.extend(data.get("data", []) or [])
        return out

    def find_algo_for_inst(self, instId) -> Optional[Dict]:
        orders = self.fetch_algo_orders_pending(instId=instId)
        for o in orders:
            if str(o.get("instId", "")) == str(instId):
                return o
        return None

    def fetch_order_history_recent(self, instId=None, limit=100) -> List[Dict]:
        params = {"instType": "FUTURES", "limit": str(min(limit, 100))}
        if instId:
            params["instId"] = instId
        data = self._private("GET", "/api/v5/trade/orders-history",
                              params=params, tag="order_history")
        if not data or data.get("code") != "0":
            return []
        return data.get("data", []) or []

    def get_position_row(self, instId) -> Optional[Dict]:
        """v174-fix: check of er op OKX nog een open positie is voor instId.
        v175-fix: bij een FALENDE fetch wordt nu een RuntimeError gegooid
        i.p.v. None, zodat een timeout nooit als 'positie is dicht' wordt
        geinterpreteerd (de aanroepende code behandelt exceptie als
        twijfelgeval en sluit dichterbij)."""
        try:
            rows = self.fetch_positions(instType="FUTURES")
        except Exception as e:
            log.error(f"get_position_row {instId}: fetch_positions fout: {e}")
            raise
        if rows is None:
            raise RuntimeError("fetch_positions faalde (timeout/netwerk)")
        for r in rows:
            if str(r.get("instId", "")) != str(instId):
                continue
            try:
                if abs(float(r.get("pos", 0) or 0)) > 1e-9:
                    return r
            except Exception:
                continue
        return None

    def find_recent_fill(self, instId, side=None, max_age_sec=None) -> Optional[Dict]:
        """v174-fix: optioneel leeftijdsfilter zodat oude fills (bv. de oude
        entry-fill) niet meer als exit-prijs worden hergebruikt."""
        cutoff_ms = (int(time.time() * 1000) - int(max_age_sec * 1000)) \
            if max_age_sec else 0
        orders = self.fetch_order_history_recent(instId=instId, limit=50)
        for o in orders:
            if str(o.get("instId", "")) != str(instId):
                continue
            state = str(o.get("state", ""))
            if state != "filled":
                continue
            if side and str(o.get("side", "")).lower() != side.lower():
                continue
            try:
                fill_px = float(o.get("avgPx") or o.get("fillPx") or 0)
            except Exception:
                continue
            if cutoff_ms > 0:
                try:
                    u_time = int(o.get("uTime") or 0)
                    if u_time > 0 and u_time < cutoff_ms:
                        continue  # te oude fill overslaan
                except Exception:
                    pass
            if fill_px > 0:
                return {
                    "fill_px": fill_px,
                    "side": o.get("side"),
                    "ordId": o.get("ordId"),
                    "fillSz": o.get("accFillSz") or o.get("fillSz"),
                    "uTime": o.get("uTime") or o.get("cTime"),
                }
        return None


def make_exchange():
    ex = OKXExchange(OKX_API_KEY, OKX_API_SECRET, OKX_API_PASSPHRASE)
    try:
        ex.sync_server_time()
    except Exception as e:
        log.warning(f"[timesync] initiele sync faalde: {e}")
    return ex


def _fetch_df_one_symbol(ex, instId, tf, limit=300):
    try:
        o = ex.fetch_ohlcv(instId, tf, limit=limit)
        if not o:
            return None
        df = pd.DataFrame(o, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_convert(AMS_TZ)
        df.set_index("ts", inplace=True)
        if len(df) == 0:
            return None
        return df
    except Exception:
        return None


def fetch_df_cached_multi(ex, coin, tf, limit=300):
    inst_id = ex.get_xperp_instid(coin)
    if not inst_id:
        return None, None
    def _fetch():
        return _fetch_df_one_symbol(ex, inst_id, tf, limit)
    df = OHLC_CACHE.get(inst_id, tf, _fetch)
    if df is not None and len(df) > 0:
        return df, inst_id
    return None, None
class ChartRenderer:
    def __init__(self):
        self._cache: Dict[str, Tuple[float, str]] = {}
        self._last_good: Dict[str, str] = {}
        self._locks: Dict[str, threading.RLock] = {}
        self._meta_lock = threading.RLock()

    def _get_lock(self, coin: str) -> threading.RLock:
        with self._meta_lock:
            lk = self._locks.get(coin)
            if lk is None:
                lk = threading.RLock()
                self._locks[coin] = lk
            return lk

    def invalidate(self, coin):
        with self._meta_lock:
            self._cache.pop(coin, None)

    def get_last_good(self, coin) -> Optional[str]:
        with self._meta_lock:
            return self._last_good.get(coin)

    def get_png_base64(self, coin, df_1h, analysis, position=None,
                       status_reason: str = "") -> str:
        lock = self._get_lock(coin)
        with lock:
            now = time.time()
            with self._meta_lock:
                hit = self._cache.get(coin)
                if hit and (now - hit[0]) < CONFIG.CHART_RENDER_TTL_SEC:
                    return hit[1]

            b64: Optional[str] = None
            try:
                if df_1h is not None and len(df_1h) >= CONFIG.CHART_MIN_RENDER_ROWS:
                    b64 = self._render(coin, df_1h, analysis or {}, position)
            except Exception as e:
                log.error(f"[chart] {coin}: render fout: {type(e).__name__}: {e}")
                b64 = None

            if not b64:
                try:
                    b64 = self._render_placeholder(coin, df_1h, analysis, position,
                                                   status_reason or "geen live render")
                except Exception as e:
                    log.error(f"[chart] {coin}: placeholder fout: {type(e).__name__}: {e}")
                    b64 = None

            with self._meta_lock:
                if b64:
                    self._cache[coin] = (now, b64)
                    self._last_good[coin] = b64
                    return b64
                if coin in self._last_good:
                    return self._last_good[coin]
            try:
                return self._render_minimal(coin)
            except Exception:
                return "data:image/png;base64,"

    def _render_minimal(self, coin: str) -> str:
        with _MPL_LOCK:
            fig, ax = plt.subplots(figsize=(8, 3.2), dpi=80)
            try:
                fig.patch.set_facecolor("#0a0a1a")
                ax.set_facecolor("#0a0a1a")
                ax.text(0.5, 0.55, f"{coin}", color="#00ff88",
                        fontsize=26, ha="center", va="center", fontweight="bold")
                ax.text(0.5, 0.28, "chart initialiseren...", color="#88ddff",
                        fontsize=12, ha="center", va="center")
                ax.set_xticks([]); ax.set_yticks([])
                for s in ax.spines.values():
                    s.set_color("#333")
                fig.tight_layout()
                buf = io.BytesIO()
                fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
                return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            finally:
                plt.close(fig)

    def _render_placeholder(self, coin, df, analysis, position, reason):
        with _MPL_LOCK:
            fig, ax = plt.subplots(figsize=(13, 6.2), dpi=100)
            try:
                fig.patch.set_facecolor("#0a0a1a")
                ax.set_facecolor("#0a0a1a")

                rows = 0
                if df is not None and len(df) > 0:
                    df_plot = df.tail(CONFIG.CHART_LOOKBACK_CANDLES).copy()
                    rows = len(df_plot)
                    x = np.arange(rows)
                    for i in x:
                        o = float(df_plot["open"].iloc[i])
                        c = float(df_plot["close"].iloc[i])
                        h = float(df_plot["high"].iloc[i])
                        l = float(df_plot["low"].iloc[i])
                        col = "#2ecc71" if c >= o else "#e74c3c"
                        ax.plot([i, i], [l, h], color=col, linewidth=0.9, alpha=0.85)
                        ax.add_patch(Rectangle((i - 0.32, min(o, c)), 0.64,
                                                max(abs(c - o), 1e-9),
                                                facecolor=col, edgecolor=col, alpha=0.9))
                    if rows > 1:
                        pad = (df_plot["high"].max() - df_plot["low"].min()) * 0.08
                        if pad <= 0:
                            pad = df_plot["close"].iloc[-1] * 0.01
                        ax.set_xlim(-2, rows + 2)
                        ax.set_ylim(df_plot["low"].min() - pad, df_plot["high"].max() + pad)
                    ax.tick_params(colors="#aaa", labelsize=8)
                    for s in ax.spines.values():
                        s.set_color("#444")
                    ax.grid(True, alpha=0.10, color="#666", linestyle="-", linewidth=0.5)
                else:
                    ax.text(0.5, 0.6, f"{coin}", color="#00ff88",
                            fontsize=26, ha="center", va="center", fontweight="bold")
                    ax.text(0.5, 0.35, "geen marktdata beschikbaar", color="#ffaa44",
                            fontsize=12, ha="center", va="center")
                    ax.set_xticks([]); ax.set_yticks([])
                    for s in ax.spines.values():
                        s.set_color("#333")

                sub = f"placeholder - {reason}"
                if rows:
                    sub += f" | candles: {rows}"
                ax.set_title(f"{coin}-USD X-Perps - 5m  |  {sub}  |  {ams_str('%d-%m %H:%M')} AMS",
                             color="#ffaa44", fontsize=12, fontweight="bold", pad=10)

                fig.tight_layout()
                buf = io.BytesIO()
                fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
                return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            finally:
                plt.close(fig)

    def _render(self, coin, df, analysis, position):
        # v173 renderer — ongewijzigd
        with _MPL_LOCK:
            n = CONFIG.CHART_LOOKBACK_CANDLES
            df_plot = df.tail(n).copy()
            rows = len(df_plot)
            dec = CONFIG.price_decimals(coin)

            gf_series = analysis.get("gf_series")
            gf_up_series = analysis.get("gf_up_series")
            go_long_series = analysis.get("go_long_series")
            go_short_series = analysis.get("go_short_series")
            macd_hist_series = analysis.get("macd_hist_series")
            rsi_series = analysis.get("rsi_series")

            gf_plot = gf_series.tail(rows).values if gf_series is not None else None
            gf_up_plot = gf_up_series.tail(rows).values if (gf_up_series is not None and gf_series is not None) else None
            go_long_plot = go_long_series.tail(rows).values if (go_long_series is not None and gf_series is not None) else None
            go_short_plot = go_short_series.tail(rows).values if (go_short_series is not None and gf_series is not None) else None
            hist_plot = macd_hist_series.tail(rows).values if macd_hist_series is not None else None
            rsi_plot = rsi_series.tail(rows).values if rsi_series is not None else None

            # v184: entry-validiteit per bar ALTIJD ophalen om geldige en
            # niet-geldige driehoeken te kunnen onderscheiden. Bij
            # CHART_ONLY_VALID_TRIANGLES=True worden niet-geldige verborgen
            # (oude v183-weergave); default wordt alles getekend.
            ev_long_plot = ev_short_plot = None
            _evl = analysis.get("entry_valid_long_series")
            _evs = analysis.get("entry_valid_short_series")
            ev_long_plot = _evl.tail(rows).values if _evl is not None else None
            ev_short_plot = _evs.tail(rows).values if _evs is not None else None

            direction = None
            if position is not None:
                direction = position.side
            elif analysis.get("ok"):
                if analysis.get("long_entry"):
                    direction = "LONG"
                elif analysis.get("short_entry"):
                    direction = "SHORT"
                elif analysis.get("gf_is_up"):
                    direction = "LONG"
                else:
                    direction = "SHORT"

            zones_all = analysis.get("zones_all", []) if analysis.get("ok") else []
            zones_vis = []
            offset = len(df) - rows
            for z in zones_all:
                zi = z.created_idx - offset
                if -20 <= zi <= rows:
                    zones_vis.append((z, max(0, zi)))

            entry_zone = None
            opposite_zone = None
            if analysis.get("ok") and direction:
                if direction == "LONG":
                    entry_zone = analysis.get("entry_long_zone")
                    opposite_zone = analysis.get("opposite_supply")
                else:
                    entry_zone = analysis.get("entry_short_zone")
                    opposite_zone = analysis.get("opposite_demand")

            sl = tp = None
            sl_src = tp_src = ""
            if position is not None:
                sl = position.sl_price
                tp = position.tp_price
                sl_src = position.sl_source
                tp_src = position.tp_source
                entry = position.entry_price
            else:
                entry = float(df_plot["close"].iloc[-1])

            fig = plt.figure(figsize=(14, 12), dpi=90)
            try:
                fig.patch.set_facecolor("#0a0a1a")
                # v185: 4e subplot voor de ATR-ratio (atr_series / atr_avg)
                gs = fig.add_gridspec(4, 1, height_ratios=[3, 1, 1, 1], hspace=0.08)
                ax = fig.add_subplot(gs[0])
                ax_macd = fig.add_subplot(gs[1], sharex=ax)
                ax_rsi = fig.add_subplot(gs[2], sharex=ax)
                ax_atr = fig.add_subplot(gs[3], sharex=ax)
                for a in (ax, ax_macd, ax_rsi, ax_atr):
                    a.set_facecolor("#0a0a1a")
                    a.tick_params(colors="#aaa", labelsize=8)
                    for s in a.spines.values():
                        s.set_color("#444")
                    a.grid(True, alpha=0.10, color="#666", linestyle="-", linewidth=0.5)

                x = np.arange(rows)

                for i in x:
                    o = float(df_plot["open"].iloc[i])
                    c = float(df_plot["close"].iloc[i])
                    h = float(df_plot["high"].iloc[i])
                    l = float(df_plot["low"].iloc[i])
                    color = "#2ecc71" if c >= o else "#e74c3c"
                    ax.plot([i, i], [l, h], color=color, linewidth=0.9, alpha=0.8)
                    ax.add_patch(Rectangle((i - 0.32, min(o, c)), 0.64,
                                            max(abs(c - o), 1e-9),
                                            facecolor=color, edgecolor=color, alpha=0.9))

                for z, zx in zones_vis:
                    if z.kind == "SUPPLY":
                        fill, edge, label, tcolor = "#e74c3c", "#ff2222", "SUPPLY", "#ff8888"
                    else:
                        fill, edge, label, tcolor = "#2ecc71", "#22ff66", "DEMAND", "#88ff88"

                    x1 = rows - 1
                    if x1 > zx:
                        ax.add_patch(Rectangle(
                            (zx, z.bottom), x1 - zx, z.top - z.bottom,
                            facecolor=fill, edgecolor=edge, linewidth=1.6,
                            alpha=0.22, zorder=2, linestyle="-"
                        ))
                        ax.text((zx + x1) / 2, (z.top + z.bottom) / 2, label,
                                color=edge, fontsize=8, fontweight="bold",
                                ha="center", va="center",
                                bbox=dict(boxstyle="round,pad=0.2",
                                          facecolor="#000", edgecolor=edge, alpha=0.75),
                                zorder=3)

                if entry_zone is not None:
                    edge = "#22ff66" if entry_zone.kind == "DEMAND" else "#ff2222"
                    ax.add_patch(Rectangle(
                        (0, entry_zone.bottom), rows - 1,
                        entry_zone.top - entry_zone.bottom,
                        facecolor=edge, edgecolor=edge, linewidth=2.4,
                        alpha=0.16, zorder=3, linestyle="--",
                    ))
                    ax.text(rows * 0.02, entry_zone.top,
                            f"> {entry_zone.kind} ZONE (REAL SL dwingend)",
                            color=edge, fontsize=9, fontweight="bold",
                            va="bottom", ha="left",
                            bbox=dict(boxstyle="round,pad=0.25",
                                      facecolor="#000", edgecolor=edge, alpha=0.85),
                            zorder=5)

                if opposite_zone is not None:
                    edge = "#ff2222" if opposite_zone.kind == "SUPPLY" else "#22ff66"
                    ax.add_patch(Rectangle(
                        (0, opposite_zone.bottom), rows - 1,
                        opposite_zone.top - opposite_zone.bottom,
                        facecolor=edge, edgecolor=edge, linewidth=2.4,
                        alpha=0.16, zorder=3, linestyle="--",
                    ))

                if gf_plot is not None and gf_up_plot is not None and not np.all(np.isnan(gf_plot)):
                    seg_start = 0
                    for i in range(1, len(gf_up_plot) + 1):
                        if i == len(gf_up_plot) or bool(gf_up_plot[i]) != bool(gf_up_plot[seg_start]):
                            seg = slice(seg_start, i)
                            col = "#00ff88" if bool(gf_up_plot[seg_start]) else "#ff3333"
                            ax.plot(x[seg], gf_plot[seg], color=col, linewidth=2.0,
                                    alpha=0.9, zorder=6,
                                    label="MSTT BOS-lijn" if seg_start == 0 else None)
                            seg_start = i

                    y_range_lo = float(df_plot["low"].min())
                    y_range_hi = float(df_plot["high"].max())
                    tri_off = (y_range_hi - y_range_lo) * 0.02
                    if tri_off <= 0:
                        tri_off = max(y_range_hi, 1.0) * 0.004
                    for i in range(0, rows):
                        is_go_long = bool(go_long_plot[i]) if go_long_plot is not None else (
                            i > 0 and bool(gf_up_plot[i]) and not bool(gf_up_plot[i - 1]))
                        is_go_short = bool(go_short_plot[i]) if go_short_plot is not None else (
                            i > 0 and (not bool(gf_up_plot[i])) and bool(gf_up_plot[i - 1]))
                        # v184: alle flips tekenen. Geldige driehoeken helder
                        # met label; niet-geldige klein + hol (gedimd).
                        ev_long_ok = bool(ev_long_plot[i]) if ev_long_plot is not None else True
                        ev_short_ok = bool(ev_short_plot[i]) if ev_short_plot is not None else True
                        if is_go_long and ev_long_ok:
                            y = float(df_plot["low"].iloc[i]) - tri_off
                            ax.scatter([i], [y], color="#ffd700", s=190,
                                       marker="^", zorder=12, edgecolor="black",
                                       linewidth=1.2)
                            ax.text(i, y - tri_off * 1.6, "L", ha="center", va="top",
                                    color="#ffd700", fontsize=9, fontweight="bold", zorder=12)
                        elif is_go_long:
                            y = float(df_plot["low"].iloc[i]) - tri_off
                            ax.scatter([i], [y], color="none", s=70,
                                       marker="^", zorder=11, edgecolor="#ffd700",
                                       linewidth=1.0, alpha=0.55)
                        if is_go_short and ev_short_ok:
                            y = float(df_plot["high"].iloc[i]) + tri_off
                            ax.scatter([i], [y], color="#ff00ff", s=190,
                                       marker="v", zorder=12, edgecolor="black",
                                       linewidth=1.2)
                            ax.text(i, y + tri_off * 1.6, "S", ha="center", va="bottom",
                                    color="#ff00ff", fontsize=9, fontweight="bold", zorder=12)
                        elif is_go_short:
                            y = float(df_plot["high"].iloc[i]) + tri_off
                            ax.scatter([i], [y], color="none", s=70,
                                       marker="v", zorder=11, edgecolor="#ff00ff",
                                       linewidth=1.0, alpha=0.55)

                x1 = rows - 1
                xlabel = x1 + 1.5

                if entry is not None:
                    ax.axhline(entry, color="white", lw=2.4, ls="--", alpha=1.0, zorder=10)
                    ax.text(xlabel, entry, f"ENTRY\n{entry:,.{dec}f}",
                            color="white", fontsize=10, fontweight="bold",
                            va="center", ha="left",
                            bbox=dict(boxstyle="round,pad=0.4",
                                      facecolor="#000", edgecolor="white", lw=2.0),
                            zorder=11)

                if sl is not None:
                    ax.axhline(sl, color="#ff2222", lw=2.6, alpha=1.0, zorder=10)
                    ax.text(xlabel, sl, f"SL\n{sl:,.{dec}f}",
                            color="#ff8888", fontsize=10, fontweight="bold",
                            va="center", ha="left",
                            bbox=dict(boxstyle="round,pad=0.4",
                                      facecolor="#2a0000", edgecolor="#ff2222", lw=2.0),
                            zorder=11)

                if tp is not None:
                    ax.axhline(tp, color="#22cc66", lw=2.6, alpha=1.0, zorder=10)
                    ax.text(xlabel, tp, f"TP (vast)\n{tp:,.{dec}f}",
                            color="#88ff88", fontsize=10, fontweight="bold",
                            va="center", ha="left",
                            bbox=dict(boxstyle="round,pad=0.4",
                                      facecolor="#002a00", edgecolor="#22cc66", lw=2.0),
                            zorder=11)

                title = f"{coin}-USD X-Perps - 5m  |  MSTT BOS-lijn + labels + RSI(14) + ATR-ratio  |  {ams_str('%d-%m %H:%M')} AMS"
                if direction:
                    title += f"  |  {direction}"
                if position is not None:
                    title += f"  |  uPnL ${position.unrealized_pnl:.2f}"
                    net_pnl = getattr(position, "net_unrealized_pnl", 0.0)
                    title += f"  |  net ${net_pnl:.2f}"
                    if position.leverage > 1:
                        title += f"  |  {position.leverage}x"
                    if getattr(position, "adopted_from_okx", False):
                        title += "  |  ADOPTED"
                    if getattr(position, "reduce_only", False):
                        title += "  |  REDUCE-ONLY-CLOSE"
                    ptags = []
                    if getattr(position, "tp1_done", False):
                        ptags.append("TP1-OK")
                    if getattr(position, "tp2_done", False):
                        ptags.append("TP2-OK")
                    if getattr(position, "tp3_done", False):
                        ptags.append("TP3-OK")
                    if getattr(position, "be_sl_applied", False):
                        ptags.append("BE-SL")
                    if getattr(position, "be_sl_waiting", False):
                        ptags.append("BE-WACHT")
                    if ptags:
                        title += f"  |  {' '.join(ptags)}"
                ax.set_title(title, color="#00ff88", fontsize=10, fontweight="bold", pad=10)

                ax.set_xlim(-2, rows + 14)
                price_candidates = [float(df_plot["high"].max()),
                                    float(df_plot["low"].min())]
                for v in (entry, sl, tp):
                    if v is not None and v > 0:
                        price_candidates.append(float(v))
                if entry_zone is not None:
                    price_candidates += [float(entry_zone.top), float(entry_zone.bottom)]
                if opposite_zone is not None:
                    price_candidates += [float(opposite_zone.top), float(opposite_zone.bottom)]
                if gf_plot is not None:
                    valid_gf = gf_plot[~np.isnan(gf_plot)]
                    if len(valid_gf) > 0:
                        price_candidates.append(float(valid_gf[-1]))

                pmin = min(price_candidates)
                pmax = max(price_candidates)
                pad = max((pmax - pmin) * 0.06, pmax * 0.002)
                ax.set_ylim(pmin - pad, pmax + pad)

                # v184: legenda voor geldige vs niet-geldige driehoeken
                if not CONFIG.CHART_ONLY_VALID_TRIANGLES:
                    ax.scatter([], [], color="#ffd700", s=90, marker="^",
                               edgecolor="black", linewidth=1.0,
                               label="BOS-up geldig (L)")
                    ax.scatter([], [], facecolor="none", s=40, marker="^",
                               edgecolor="#ffd700", linewidth=1.0, alpha=0.7,
                               label="BOS-up NIET geldig")
                    ax.scatter([], [], color="#ff00ff", s=90, marker="v",
                               edgecolor="black", linewidth=1.0,
                               label="BOS-down geldig (S)")
                    ax.scatter([], [], facecolor="none", s=40, marker="v",
                               edgecolor="#ff00ff", linewidth=1.0, alpha=0.7,
                               label="BOS-down NIET geldig")
                h, l = ax.get_legend_handles_labels()
                if h:
                    leg = ax.legend(h, l, loc="upper left", fontsize=7,
                                    facecolor="#111", edgecolor="#333",
                                    labelcolor="white", framealpha=0.9)
                    leg.get_frame().set_alpha(0.9)

                if hist_plot is not None and not np.all(np.isnan(hist_plot)):
                    colors = ["#2ecc71" if (v is not None and not np.isnan(v) and v >= 0) else "#e74c3c"
                               for v in hist_plot]
                    ax_macd.bar(x, hist_plot, color=colors, width=0.7, alpha=0.85)
                    ax_macd.axhline(0, color="#888", linewidth=1.0, linestyle="-")
                    ax_macd.set_ylabel("MSTT signaalpaneel", color="#aaa", fontsize=8)
                    ax_macd.set_title(f"MSTT BOS-signaalpaneel", color="#88ddff", fontsize=9, pad=2)
                else:
                    ax_macd.text(0.5, 0.5, "MSTT: geen histogram (BOS-labels staan op de prijschart)", color="#888",
                                 ha="center", va="center", transform=ax_macd.transAxes, fontsize=10)

                if rsi_plot is not None and not np.all(np.isnan(rsi_plot)):
                    ax_rsi.plot(x, rsi_plot, color="#ff66ff", linewidth=1.8, alpha=0.9, label="RSI(14)")
                    # v46: RSI_UPPER/RSI_LOWER (70/30) verwijderd; alleen de
                    # middle-line (50) blijft over als referentie.
                    ax_rsi.axhline(CONFIG.RSI_MIDDLE, color="#ffffff", linestyle="-", linewidth=0.8, alpha=0.5)
                    ax_rsi.set_ylim(0, 100)
                    ax_rsi.set_ylabel("RSI(14)", color="#aaa", fontsize=8)
                    ax_rsi.set_title(f"RSI (30) - middle {CONFIG.RSI_MIDDLE:.0f}",
                                     color="#ff66ff", fontsize=9, pad=2)
                    ax_rsi.legend(loc="upper left", fontsize=7,
                                  facecolor="#111", edgecolor="#333",
                                  labelcolor="white", framealpha=0.9)
                else:
                    ax_rsi.text(0.5, 0.5, "RSI data niet beschikbaar", color="#888",
                                ha="center", va="center", transform=ax_rsi.transAxes, fontsize=10)

                # v185: ATR-ratio subplot (atr_series / atr_avg, hulplijn op 1,0)
                atr_ratio_plot = None
                _ars = analysis.get("atr_ratio_series")
                if _ars is None:
                    _ars = atr_ratio_series(df)
                if _ars is not None:
                    atr_ratio_plot = _ars.tail(rows).values
                if atr_ratio_plot is not None and len(atr_ratio_plot) == rows \
                        and not np.all(np.isnan(atr_ratio_plot)):
                    ax_atr.plot(x, atr_ratio_plot, color="#00ccff", linewidth=1.6,
                                alpha=0.9, label="ATR ratio (ATR/avg)")
                    ax_atr.axhline(1.0, color="#ffffff", linestyle="--",
                                   linewidth=1.0, alpha=0.7, label="1.0 (expansie)")
                    valid_ar = atr_ratio_plot[~np.isnan(atr_ratio_plot)]
                    if len(valid_ar) > 0:
                        lo = float(min(0.5, np.nanmin(valid_ar) * 0.9))
                        hi = float(max(1.5, np.nanmax(valid_ar) * 1.1))
                        ax_atr.set_ylim(lo, hi)
                    ax_atr.set_ylabel("ATR ratio", color="#aaa", fontsize=8)
                    ax_atr.set_title("ATR ratio (atr_series / atr_avg) - hulplijn 1.0 = expansie",
                                     color="#00ccff", fontsize=9, pad=2)
                    ax_atr.legend(loc="upper left", fontsize=7,
                                  facecolor="#111", edgecolor="#333",
                                  labelcolor="white", framealpha=0.9)
                else:
                    ax_atr.text(0.5, 0.5, "ATR-ratio data niet beschikbaar", color="#888",
                                ha="center", va="center", transform=ax_atr.transAxes, fontsize=10)

                ax.tick_params(labelbottom=False)
                ax_macd.tick_params(labelbottom=False)
                ax_rsi.tick_params(labelbottom=False)

                fig.tight_layout()
                buf = io.BytesIO()
                fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
                return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            finally:
                plt.close(fig)


CHART_RENDERER = ChartRenderer()


# =====================================================================
# INTERACTIEVE PLOTLY-CHART
# =====================================================================
def build_interactive_figure(coin, df, analysis, position=None, view=None):
    if not HAS_PLOTLY:
        return None

    n = CONFIG.CHART_LOOKBACK_CANDLES
    df_plot = df.tail(n).copy()
    rows = len(df_plot)
    if rows < 2:
        return go.Figure()

    dec = CONFIG.price_decimals(coin)
    analysis = analysis or {}

    gf_series = analysis.get("gf_series")
    gf_up_series = analysis.get("gf_up_series")
    go_long_series = analysis.get("go_long_series")
    go_short_series = analysis.get("go_short_series")
    macd_hist_series = analysis.get("macd_hist_series")
    rsi_series = analysis.get("rsi_series")

    gf_plot = gf_series.tail(rows) if gf_series is not None else None
    gf_up_plot = gf_up_series.tail(rows) if (gf_up_series is not None and gf_series is not None) else None
    go_long_plot = go_long_series.tail(rows) if (go_long_series is not None and gf_series is not None) else None
    go_short_plot = go_short_series.tail(rows) if (go_short_series is not None and gf_series is not None) else None
    hist_plot = macd_hist_series.tail(rows) if macd_hist_series is not None else None
    rsi_plot = rsi_series.tail(rows) if rsi_series is not None else None

    # v184: entry-validiteit ALTIJD ophalen - geldige en niet-geldige
    # driehoeken worden apart getekend (niet-geldig = klein + open).
    ev_long_plot = ev_short_plot = None
    _evl = analysis.get("entry_valid_long_series")
    _evs = analysis.get("entry_valid_short_series")
    ev_long_plot = _evl.tail(rows).values if _evl is not None else None
    ev_short_plot = _evs.tail(rows).values if _evs is not None else None

    # v185: ATR-ratio-serie (atr_series / atr_avg) voor het extra subplot
    atr_ratio_plot = None
    _ars = analysis.get("atr_ratio_series")
    if _ars is None:
        _ars = atr_ratio_series(df)
    if _ars is not None:
        atr_ratio_plot = _ars.tail(rows)

    direction = None
    if position is not None:
        direction = position.side
    elif analysis.get("ok"):
        if analysis.get("long_entry"):
            direction = "LONG"
        elif analysis.get("short_entry"):
            direction = "SHORT"
        elif analysis.get("gf_is_up"):
            direction = "LONG"
        else:
            direction = "SHORT"

    zones_all = analysis.get("zones_all", []) if analysis.get("ok") else []
    zones_vis = []
    offset = len(df) - rows
    for z in zones_all:
        zi = z.created_idx - offset
        if -20 <= zi <= rows:
            zones_vis.append((z, max(0, zi)))

    entry_zone = None
    opposite_zone = None
    if analysis.get("ok") and direction:
        if direction == "LONG":
            entry_zone = analysis.get("entry_long_zone")
            opposite_zone = analysis.get("opposite_supply")
        else:
            entry_zone = analysis.get("entry_short_zone")
            opposite_zone = analysis.get("opposite_demand")

    sl = tp = None
    if position is not None:
        sl = position.sl_price
        tp = position.tp_price
        entry = position.entry_price
    else:
        entry = float(df_plot["close"].iloc[-1])

    x = list(df_plot.index)

    # v185: 4 rijen - extra subplot voor de ATR-ratio (atr_series / atr_avg)
    fig = make_subplots(rows=4, cols=1, shared_xaxes=True,
                        row_heights=[0.52, 0.16, 0.16, 0.16],
                        vertical_spacing=0.03,
                        subplot_titles=(f"{coin}-USD X-Perps - 5m", "MSTT BOS-labels",
                                        "RSI (14)", "ATR ratio (ATR/avg)"))

    fig.add_trace(go.Candlestick(
        x=x, open=df_plot["open"], high=df_plot["high"],
        low=df_plot["low"], close=df_plot["close"],
        name="OHLC",
        increasing=dict(line=dict(color="#2ecc71", width=1.2)),
        decreasing=dict(line=dict(color="#e74c3c", width=1.2)),
    ), row=1, col=1)

    if gf_plot is not None and gf_up_plot is not None and not np.all(np.isnan(gf_plot.values)):
        xg = list(gf_plot.index)
        vseg_up, vseg_dn = [], []
        seg_start = 0
        gu = list(gf_up_plot.values)

        def _flush(s, e, arr):
            for k in range(s, e):
                arr.append((xg[k], float(gf_plot.iloc[k])))
            arr.append((None, None))

        for i in range(1, len(gu) + 1):
            if i == len(gu) or bool(gu[i]) != bool(gu[seg_start]):
                arr = vseg_up if bool(gu[seg_start]) else vseg_dn
                _flush(seg_start, i, arr)
                seg_start = i
        if vseg_up:
            fig.add_trace(go.Scatter(
                x=[p[0] for p in vseg_up], y=[p[1] for p in vseg_up],
                mode="lines", line=dict(color="#00ff88", width=2),
                name="MSTT BOS-lijn (bullish)", hoverinfo="skip"), row=1, col=1)
        if vseg_dn:
            fig.add_trace(go.Scatter(
                x=[p[0] for p in vseg_dn], y=[p[1] for p in vseg_dn],
                mode="lines", line=dict(color="#ff3333", width=2),
                name="MSTT BOS-lijn (bearish)", hoverinfo="skip"), row=1, col=1)

        y_lo = float(df_plot["low"].min())
        y_hi = float(df_plot["high"].max())
        tri_off = (y_hi - y_lo) * 0.02
        if tri_off <= 0:
            tri_off = max(y_hi, 1.0) * 0.004
        gl_vals = list(go_long_plot.values) if go_long_plot is not None else None
        gs_vals = list(go_short_plot.values) if go_short_plot is not None else None
        up_flips = list(gf_up_plot.values)
        tri_long_x, tri_long_y, tri_short_x, tri_short_y = [], [], [], []
        tri_long_invalid_x, tri_long_invalid_y = [], []
        tri_short_invalid_x, tri_short_invalid_y = [], []
        for i in range(rows):
            is_go_long = bool(gl_vals[i]) if gl_vals is not None else (
                i > 0 and bool(up_flips[i]) and not bool(up_flips[i - 1]))
            is_go_short = bool(gs_vals[i]) if gs_vals is not None else (
                i > 0 and (not bool(up_flips[i])) and bool(up_flips[i - 1]))
            # v184: alle flips tonen; geldig = groot + gevuld,
            # niet-geldig = klein + open (gedimd)
            ev_long_ok = bool(ev_long_plot[i]) if ev_long_plot is not None else True
            ev_short_ok = bool(ev_short_plot[i]) if ev_short_plot is not None else True
            if is_go_long:
                _ly = float(df_plot["low"].iloc[i]) - tri_off
                if ev_long_ok:
                    tri_long_x.append(x[i]); tri_long_y.append(_ly)
                else:
                    tri_long_invalid_x.append(x[i]); tri_long_invalid_y.append(_ly)
            if is_go_short:
                _sy = float(df_plot["high"].iloc[i]) + tri_off
                if ev_short_ok:
                    tri_short_x.append(x[i]); tri_short_y.append(_sy)
                else:
                    tri_short_invalid_x.append(x[i]); tri_short_invalid_y.append(_sy)
        if tri_long_x:
            fig.add_trace(go.Scatter(
                x=tri_long_x, y=tri_long_y, mode="markers+text",
                marker=dict(symbol="triangle-up", size=13, color="#ffd700",
                            line=dict(color="black", width=1)),
                text=["L"] * len(tri_long_x), textposition="bottom center",
                textfont=dict(color="#ffd700", size=10),
                name="BOS-up geldig (L)", hovertemplate="goLONG (geldig) %{x}<extra></extra>"), row=1, col=1)
        if tri_long_invalid_x:
            fig.add_trace(go.Scatter(
                x=tri_long_invalid_x, y=tri_long_invalid_y, mode="markers",
                marker=dict(symbol="triangle-up-open", size=8, color="#ffd700",
                            opacity=0.55, line=dict(width=1)),
                name="BOS-up NIET geldig", hovertemplate="goLONG (niet geldig) %{x}<extra></extra>"), row=1, col=1)
        if tri_short_x:
            fig.add_trace(go.Scatter(
                x=tri_short_x, y=tri_short_y, mode="markers+text",
                marker=dict(symbol="triangle-down", size=13, color="#ff00ff",
                            line=dict(color="black", width=1)),
                text=["S"] * len(tri_short_x), textposition="top center",
                textfont=dict(color="#ff00ff", size=10),
                name="BOS-down geldig (S)", hovertemplate="goSHORT (geldig) %{x}<extra></extra>"), row=1, col=1)
        if tri_short_invalid_x:
            fig.add_trace(go.Scatter(
                x=tri_short_invalid_x, y=tri_short_invalid_y, mode="markers",
                marker=dict(symbol="triangle-down-open", size=8, color="#ff00ff",
                            opacity=0.55, line=dict(width=1)),
                name="BOS-down NIET geldig", hovertemplate="goSHORT (niet geldig) %{x}<extra></extra>"), row=1, col=1)

    def _zone_shape(x0, x1, bottom, top, color, dash=None):
        return dict(type="rect", xref="x", yref="y",
                    x0=x0, x1=x1, y0=bottom, y1=top,
                    fillcolor=color, line=dict(color=color, width=1.5, dash=dash or "solid"),
                    opacity=0.18, layer="below")

    for z, zi in zones_vis:
        color = "#e74c3c" if z.kind == "SUPPLY" else "#2ecc71"
        if rows - 1 > zi:
            fig.add_shape(_zone_shape(x[max(0, zi)], x[rows - 1],
                                      z.bottom, z.top, color))
            fig.add_annotation(xref="x", yref="y",
                               x=x[max(0, (zi + rows - 1) // 2)] if rows > 1 else x[0],
                               y=(z.top + z.bottom) / 2,
                               text=z.kind, showarrow=False,
                               font=dict(color=color, size=9),
                               bgcolor="rgba(0,0,0,0.75)")
    if entry_zone is not None:
        color = "#22ff66" if entry_zone.kind == "DEMAND" else "#ff2222"
        fig.add_shape(_zone_shape(x[0], x[-1], entry_zone.bottom, entry_zone.top,
                                 color, dash="dash"))
        fig.add_annotation(xref="x", yref="y", x=x[0], y=entry_zone.top,
                           text=f"> {entry_zone.kind} ZONE (REAL SL dwingend)",
                           showarrow=False, xanchor="left", yanchor="bottom",
                           font=dict(color=color, size=9),
                           bgcolor="rgba(0,0,0,0.8)")
    if opposite_zone is not None:
        color = "#ff2222" if opposite_zone.kind == "SUPPLY" else "#22ff66"
        fig.add_shape(_zone_shape(x[0], x[-1], opposite_zone.bottom, opposite_zone.top,
                                 color, dash="dash"))

    if entry is not None and entry > 0:
        fig.add_hline(y=entry, line=dict(color="white", width=2, dash="dash"), row=1, col=1)
        fig.add_annotation(xref="paper", yref="y", x=1.0, y=entry,
                           text=f"ENTRY {entry:,.{dec}f}", showarrow=False,
                           xanchor="left", font=dict(color="white", size=10))
    if sl is not None and sl > 0:
        fig.add_hline(y=sl, line=dict(color="#ff2222", width=2), row=1, col=1)
        fig.add_annotation(xref="paper", yref="y", x=1.0, y=sl,
                           text=f"SL {sl:,.{dec}f}", showarrow=False,
                           xanchor="left", font=dict(color="#ff8888", size=10))
    if tp is not None and tp > 0:
        fig.add_hline(y=tp, line=dict(color="#22cc66", width=2), row=1, col=1)
        fig.add_annotation(xref="paper", yref="y", x=1.0, y=tp,
                           text=f"TP (vast) {tp:,.{dec}f}", showarrow=False,
                           xanchor="left", font=dict(color="#88ff88", size=10))

    if hist_plot is not None and not np.all(np.isnan(hist_plot.values)):
        colors = ["#2ecc71" if (not np.isnan(v)) and v >= 0 else "#e74c3c"
                  for v in hist_plot.values]
        fig.add_trace(go.Bar(x=list(hist_plot.index), y=hist_plot.values,
                             marker_color=colors, name="MACD hist",
                             showlegend=False), row=2, col=1)
        fig.add_hline(y=0, line=dict(color="#888", width=1), row=2, col=1)

    if rsi_plot is not None and not np.all(np.isnan(rsi_plot.values)):
        fig.add_trace(go.Scatter(x=list(rsi_plot.index), y=rsi_plot.values,
                                 mode="lines", line=dict(color="#ff66ff", width=1.6),
                                 name="RSI(14)", showlegend=False), row=3, col=1)
        # v46: alleen de middle-line (50); 70/30-bands verwijderd
        fig.add_hline(y=CONFIG.RSI_MIDDLE, line=dict(color="#ffffff", width=1,
                                                     dash="solid"),
                      row=3, col=1)

    # v185: ATR-ratio subplot (atr_series / atr_avg, hulplijn op 1,0)
    if atr_ratio_plot is not None and not np.all(np.isnan(atr_ratio_plot.values)):
        fig.add_trace(go.Scatter(x=list(atr_ratio_plot.index),
                                 y=atr_ratio_plot.values,
                                 mode="lines", line=dict(color="#00ccff", width=1.6),
                                 name="ATR ratio (ATR/avg)", showlegend=False),
                      row=4, col=1)
        # hulplijn op 1,0 (expansieniveau)
        fig.add_hline(y=1.0, line=dict(color="#ffffff", width=1, dash="dash"),
                      row=4, col=1)

    title = f"{coin}-USD X-Perps - 5m  |  MSTT BOS-lijn + labels + RSI(14) + ATR-ratio  |  {ams_str('%d-%m %H:%M')} AMS"
    if direction:
        title += f"  |  {direction}"
    if position is not None:
        title += f"  |  uPnL ${position.unrealized_pnl:.2f}"
        net_pnl = getattr(position, "net_unrealized_pnl", 0.0)
        title += f"  |  net ${net_pnl:.2f}"
        if position.leverage > 1:
            title += f"  |  {position.leverage}x"
        if getattr(position, "adopted_from_okx", False):
            title += "  |  ADOPTED"
        if getattr(position, "reduce_only", False):
            title += "  |  REDUCE-ONLY-CLOSE"
        ptags = []
        if getattr(position, "tp1_done", False):
            ptags.append("TP1-OK")
        if getattr(position, "tp2_done", False):
            ptags.append("TP2-OK")
        if getattr(position, "tp3_done", False):
            ptags.append("TP3-OK")
        if getattr(position, "be_sl_applied", False):
            ptags.append("BE-SL")
        if getattr(position, "be_sl_waiting", False):
            ptags.append("BE-WACHT")
        if ptags:
            title += f"  |  {' '.join(ptags)}"
    if CONFIG.GF_TOUCH_EXIT_ONLY:
        title += "  |  EXIT=GF-TOUCH"

    fig.update_layout(
        title=dict(text=title, font=dict(color="#00ff88", size=13)),
        template="plotly_dark",
        paper_bgcolor="#0a0a1a",
        plot_bgcolor="#0a0a1a",
        height=800,
        margin=dict(l=40, r=110, t=60, b=30),
        legend=dict(orientation="h", bgcolor="rgba(17,17,17,0.9)",
                    bordercolor="#333", borderwidth=1,
                    font=dict(size=9)),
        xaxis=dict(rangeslider=dict(visible=False),
                   showgrid=True, gridcolor="#222",
                   showspikes=True, spikemode="across", spikethickness=1,
                   spikedash="dot", spikecolor="#555"),
        xaxis2=dict(showgrid=True, gridcolor="#222"),
        xaxis3=dict(showgrid=True, gridcolor="#222"),
        xaxis4=dict(showgrid=True, gridcolor="#222"),
        yaxis=dict(showgrid=True, gridcolor="#222"),
        yaxis2=dict(showgrid=True, gridcolor="#222"),
        yaxis3=dict(range=[0, 100], showgrid=True, gridcolor="#222"),
        yaxis4=dict(showgrid=True, gridcolor="#222"),
        hovermode="x unified",
    )

    if view:
        try:
            if view.get("x"):
                fig.layout.xaxis.range = list(view["x"])
                fig.layout.xaxis.autorange = False
            if view.get("y"):
                fig.layout.yaxis.range = list(view["y"])
                fig.layout.yaxis.autorange = False
            if view.get("y2"):
                fig.layout.yaxis2.range = list(view["y2"])
                fig.layout.yaxis2.autorange = False
            if view.get("y3"):
                fig.layout.yaxis3.range = list(view["y3"])
                fig.layout.yaxis3.autorange = False
            if view.get("y4"):
                fig.layout.yaxis4.range = list(view["y4"])
                fig.layout.yaxis4.autorange = False
        except Exception:
            pass

    return fig


def extract_relayout_ranges(relayout):
    if not isinstance(relayout, dict):
        return None
    view = {}

    def _rng(prefix):
        lo = relayout.get(f"{prefix}.range[0]")
        hi = relayout.get(f"{prefix}.range[1]")
        if lo is None or hi is None:
            r = relayout.get(f"{prefix}.range")
            if isinstance(r, (list, tuple)) and len(r) == 2:
                lo, hi = r[0], r[1]
        if lo is None or hi is None:
            return None
        return [lo, hi]

    for prefix, key in (("xaxis", "x"), ("yaxis", "y"),
                       ("yaxis2", "y2"), ("yaxis3", "y3"), ("yaxis4", "y4")):
        r = _rng(prefix)
        if r is not None:
            view[key] = r
    return view if view else None


# =====================================================================
# BOT (v172-pure entry rewrite)
# =====================================================================
class TradingBot:
    def __init__(self, config):
        self.cfg = config
        self.ex = make_exchange()
        self.running = False
        self.mode = "PAPER"
        self.auto_trade = config.AUTO_TRADE_DEFAULT

        self.lock = threading.RLock()
        self.positions: List[Position] = []
        self.closed_trades: List[ClosedTrade] = []

        self.thread: Optional[threading.Thread] = None

        self.last_tick_status: Dict[str, Dict] = {}
        self.log_lines: List[str] = []
        self.last_order_error: str = ""
        self.reconcile_report: Dict[str, Any] = {}

        # v178.1: reconcile/MAX_POSITIONS state
        self._last_reconcile_ts = 0.0
        self._last_timesync_ts = 0.0   # v189: periodieke server-tijd-check
        self.RECONCILE_INTERVAL_SEC = 60
        self._okx_pos_cache: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self.OKX_POS_CACHE_TTL = 15.0

        self._last_close_ts: Dict[str, float] = {}
        self._leverage_synced: Dict[str, int] = {}
        # v45a: throttle voor herhalende skip-logs (bv. AVAX sizing)
        self._last_sizing_skip_log: Dict[str, float] = {}

        self.paper_balance = float(config.PAPER_START_USDC)
        self.live_balance = 0.0
        self.live_balance_details: Dict[str, float] = {
            "total": 0.0, "avail": 0.0, "frozen": 0.0
        }
        self.live_balance_last_error: str = ""
        self._balance_last_refresh = 0.0
        self._balance_logged = False

        self.day_start_equity = self.paper_balance
        self.day_start_date = ams_now().date()
        self.realized_today = 0.0
        self.halted_for_day = False

        self.skip_counters: Dict[str, Dict[str, int]] = {}

        self._df_cache: Dict[str, pd.DataFrame] = {}
        self._df_symbol_used: Dict[str, str] = {}
        self._df_cache_lock = threading.RLock()
        self._analysis_cache: Dict[str, Dict] = {}

        self.ex.discover_xperp_instruments()

        ws_symbols = []
        for c in config.BASE_COINS:
            inst_id = self.ex.get_xperp_instid(c)
            if inst_id:
                ws_symbols.append(inst_id)
            else:
                ws_symbols.append(config.ws_symbol(c))

        self._ws_symbols = ws_symbols
        self.ticker = OKXTicker(ws_symbols)
        if USE_WEBSOCKET:
            self.ticker.start()

        self._load_state_file()
        self._refresh_balance(force=True)

        if self.cfg.RECONCILE_ON_STARTUP and API_KEYS_VALID:
            # v178.1: debug dump vóór de echte reconcile
            try:
                self._debug_okx_positions()
            except Exception as e:
                log.error(f"[reconcile-debug] fout: {e}")
            try:
                self._reconcile_with_okx()
            except Exception as e:
                log.error(f"Reconciliation fout: {e}")
                self.reconcile_report = {"error": str(e)}

        self._reset_daily_stop()

        per_coin_risk_txt = ", ".join(
            f"{c}={p*100:.2f}%" for c, p in self.cfg.RISK_PER_TRADE_PCT_PER_COIN.items()
        ) or "geen"

        self.log(f"Bot gestart (v189-liveready) - OKX X-PERPS - TF 5m + HTF 1H - mode={self.mode} - "
                 f"paper=${self.paper_balance:.2f} - live=${self.live_balance:.2f} - "
                 f"fee={config.FEE_RATE*100:.2f}% - "
                 f"PARTIAL-TP={'AAN' if config.PARTIAL_TP_ENABLED else 'UIT'} "
                 f"({config.partial_tp_summary()}) - "
                 f"BE-SL={'AAN' if config.BE_SL_AFTER_TP1_ENABLED else 'UIT'} "
                 f"(minwinst={(config.MIN_NET_PROFIT_PCT + config.PROFIT_MARGIN_PCT)*100:.2f}% ingebakken) - "
                 f"RISK={config.RISK_PER_TRADE_PCT*100:.2f}%/trade - "
                 f"RISK-OVERRIDE=[{per_coin_risk_txt}] - "
                 f"MIN_NET={config.MIN_NET_PROFIT_PCT*100:.2f}% - "
                 f"DAGSTOP=GERESET - "
                 f"COOLDOWN={config.COOLDOWN_SEC}s - SETUP_MAX_AGE={config.MSTT_SETUP_MAX_AGE_BARS}b - "
                 f"ENTRY-BAR={config.ENTRY_BAR_MIN}..{config.ENTRY_BAR_MAX} (0=driehoek-candle zelf) - "
                 f"EXIT={'GF-TOUCH' if config.GF_TOUCH_EXIT_ONLY else 'TP/SL'} - "
                 f"CHARTS={'plotly interactief' if HAS_PLOTLY else 'matplotlib PNG'} - "
                 f"CHART-VALID={'ALLEEN GELDIGE DRIEHOEKEN' if config.CHART_ONLY_VALID_TRIANGLES else 'ALLE FLIPS'} - "
                 f"MAX_POS={config.MAX_POSITIONS} - "
                 f"COINS={config.BASE_COINS}")

        threading.Thread(target=self._warmup, daemon=True).start()
        if not HAS_PLOTLY:
            threading.Thread(target=self._chart_refresh_loop, daemon=True).start()

    def _reset_daily_stop(self):
        if not self.cfg.RESET_DAILY_STOP_ON_START:
            self.log("DAGSTOP RESET: UITGESCHAKELD via RESET_DAILY_STOP_ON_START=False")
            return

        with self.lock:
            old_realized = self.realized_today
            old_halted = self.halted_for_day
            old_day_eq = self.day_start_equity

            self.day_start_date = ams_now().date()
            if self.mode == "PAPER":
                self.day_start_equity = self.paper_balance
            else:
                if self.live_balance > 0:
                    self.day_start_equity = self.live_balance
                else:
                    self.day_start_equity = self.paper_balance

            self.realized_today = 0.0
            self.halted_for_day = False

            new_day_eq = self.day_start_equity

        self.log(f"DAGSTOP GERESET: "
                 f"realized ${old_realized:.4f} -> $0.00 | "
                 f"halted {old_halted} -> nee | "
                 f"dagstart equity ${old_day_eq:.2f} -> ${new_day_eq:.2f} | "
                 f"dagstart_datum {self.day_start_date.isoformat()}")

        save_state(self)

    def _reconcile_with_okx(self, quiet: bool = False):
        # v47: quiet=True voor de periodieke reconcile in de hoofdloop -
        # geen banner en alleen loggen als er echt iets veranderde.
        # Alleen de startup-reconcile (quiet=False) logt het volledige
        # banner; daarmee verdwijnt het "herstart"-patroon elke ~90s.
        if not quiet:
            log.info("=" * 60)
            log.info("STARTUP RECONCILIATION met OKX (crash-proof)")
            log.info("=" * 60)

        # v175-fix: een FALENDE fetch is NOOIT gelijk aan 'geen posities'.
        # Bij een timeout/netwerkfout wordt de hele reconcile-cyclus overgeslagen:
        # geen closes, geen adopties, geen algo-annuleringen.
        try:
            okx_positions = self.ex.fetch_positions(instType="FUTURES")
        except Exception as e:
            log.error(f"  RECONCILE OVERGESLAGEN: fetch_positions exceptie: {e}")
            self._reconcile_skipped_count = getattr(self, "_reconcile_skipped_count", 0) + 1
            return
        if okx_positions is None:
            log.error("  RECONCILE OVERGESLAGEN: OKX positions-fetch faalde "
                      "(timeout/netwerk) - geen closes of annuleringen deze cyclus")
            self._reconcile_skipped_count = getattr(self, "_reconcile_skipped_count", 0) + 1
            return
        self._reconcile_skipped_count = 0
        okx_by_coin: Dict[str, Dict] = {}
        for p in okx_positions:
            inst = p.get("instId", "")
            if not inst:
                continue
            coin = inst.split("-")[0].upper()
            if coin not in CONFIG.BASE_COINS:
                continue
            try:
                pos_sz = float(p.get("pos", 0) or 0)
            except Exception:
                pos_sz = 0.0
            if abs(pos_sz) < 1e-9:
                continue
            okx_by_coin[coin] = p

        local_coins = {p.coin for p in self.positions}
        okx_coins = set(okx_by_coin.keys())

        log.info(f"  Lokale posities : {sorted(local_coins) if local_coins else 'geen'}")
        log.info(f"  OKX posities    : {sorted(okx_coins) if okx_coins else 'geen'}")

        adopted: List[str] = []
        synced: List[str] = []
        closed_external: List[str] = []
        orphans_closed: List[str] = []
        dangling_algo_cancelled: List[str] = []

        for p in list(self.positions):
            if p.coin not in okx_coins:
                # v175-fix: dubbele bevestiging vereist. Pas na MEERDERE
                # opeenvolgende GESLAAGDE fetches zonder deze coin wordt de
                # positie als extern gesloten. Eén lege fetch is niet genoeg.
                self._okx_empty_streak = getattr(self, "_okx_empty_streak", {})
                streak = int(self._okx_empty_streak.get(p.coin, 0)) + 1
                self._okx_empty_streak[p.coin] = streak
                if streak < CONFIG.RECONCILE_EMPTY_CONFIRM:
                    log.warning(f"  {p.coin}: lokaal aanwezig maar NIET op OKX "
                                f"(bevestiging {streak}/{CONFIG.RECONCILE_EMPTY_CONFIRM}) - nog geen actie")
                    continue
                log.warning(f"  {p.coin}: lokaal aanwezig maar NIET op OKX "
                            f"({streak}x bevestigd) - markeer als RECONCILE_EXTERNAL")
                self._okx_empty_streak.pop(p.coin, None)
                exit_px = None
                try:
                    inst = self.ex.get_xperp_instid(p.coin)
                    if inst:
                        close_side = "sell" if p.side == "LONG" else "buy"
                        # v175-fix: alleen Verse fills (max 10 min) als
                        # exit-prijs - de oude entry-fill mag niet hergebruikt
                        # worden (vandaar de foute $0.068/PnL in het log).
                        fill = self.ex.find_recent_fill(inst, side=close_side,
                                                        max_age_sec=600)
                        if fill:
                            exit_px = fill.get("fill_px")
                            p.okx_last_fill_px = exit_px
                            log.info(f"  {p.coin}: fill-prijs uit OKX history: {exit_px}")
                        if not exit_px:
                            exit_px = self.ex.fetch_ticker_price(inst)
                except Exception as e:
                    log.error(f"  {p.coin}: fill-prijs ophalen fout: {e}")
                if not exit_px or exit_px <= 0:
                    exit_px = p.current_price or p.entry_price
                self._close_position_locked(p, exit_px, "RECONCILE_EXTERNAL")
                closed_external.append(p.coin)

        for coin in okx_coins:
            if coin not in local_coins:
                okx_p = okx_by_coin[coin]
                inst_id = self.ex.get_xperp_instid(coin)

                # v189 LIVE-FIX: valideer de OKX-positedata vóór adopt/sluit.
                # Een lege of onzinnige payload (pos=0, avgPx=0, NaN) mag nooit
                # leiden tot een adoptie of een market-close op OKX.
                try:
                    _okx_sz_v = abs(float(okx_p.get("pos", 0) or 0))
                    _okx_avg_v = float(okx_p.get("avgPx", 0) or 0)
                except (TypeError, ValueError):
                    _okx_sz_v, _okx_avg_v = 0.0, 0.0
                if _okx_sz_v <= 0 or _okx_avg_v <= 0:
                    log.warning(
                        f"  {coin}: OKX-orphan-skip - positedata ongeldig "
                        f"(size={_okx_sz_v}, avgPx={_okx_avg_v}) - geen actie")
                    continue

                if self.cfg.ADOPT_ORPHANS:
                    # v174-fix vangnet: niet binnen 120s na een door de bot
                    # afgesloten coin opnieuw adopteren (voorkomt herhalende
                    # ADOPTED->TP-CLOSE cycles als een close onverhoopt mislukt)
                    _lc_ts = float(self._last_close_ts.get(coin, 0) or 0)
                    if _lc_ts > 0 and (time.time() - _lc_ts) < 120:
                        log.warning(f"  {coin}: OKX-positie binnen 120s na lokale "
                                    f"close - NIET opnieuw adopteren (LB-fix)")
                        continue
                    log.warning(f"  {coin}: OKX positie zonder lokale state - ADOPTEREN")
                    try:
                        adopted_ok = self._adopt_orphan_position(coin, okx_p, inst_id)
                        if adopted_ok:
                            adopted.append(coin)
                        else:
                            log.error(f"  {coin}: adoptie mislukt - sluit op OKX")
                            if inst_id:
                                res = self.ex.close_position_market(
                                    inst_id, posSide="net", mgnMode=CONFIG.MARGIN_MODE
                                )
                                if res.get("ok"):
                                    orphans_closed.append(coin)
                    except Exception as e:
                        log.error(f"  {coin}: adoptie fout: {e}")
                else:
                    log.warning(f"  {coin}: OKX positie zonder lokale state - sluit op OKX (ADOPT_ORPHANS=UIT)")
                    try:
                        if inst_id:
                            res = self.ex.close_position_market(
                                inst_id, posSide="net", mgnMode=CONFIG.MARGIN_MODE
                            )
                            if res.get("ok"):
                                orphans_closed.append(coin)
                    except Exception as e:
                        log.error(f"  {coin}: orphan sluiten fout: {e}")

        for coin in (local_coins & okx_coins):
            # v175: coin weer gezien op OKX -> lege-fetch teller resetten
            getattr(self, "_okx_empty_streak", {}).pop(coin, None)
            okx_p = okx_by_coin[coin]
            local_p = self.get_position(coin)
            if local_p is None:
                continue
            try:
                okx_sz = abs(float(okx_p.get("pos", 0) or 0))
                okx_avg = float(okx_p.get("avgPx", 0) or 0)
                okx_lev = int(float(okx_p.get("lever", local_p.leverage) or local_p.leverage))
            except Exception:
                continue

            changed = False
            if abs(okx_sz - local_p.size) > 1e-9:
                log.warning(f"  {coin}: size mismatch lokaal={local_p.size} OKX={okx_sz} - sync")
                local_p.size = okx_sz
                changed = True
            if okx_avg > 0 and abs(okx_avg - local_p.entry_price) / local_p.entry_price > 0.001:
                log.warning(f"  {coin}: entry mismatch lokaal={local_p.entry_price} OKX={okx_avg} - sync")
                local_p.entry_price = okx_avg
                changed = True
            if okx_lev != local_p.leverage:
                log.warning(f"  {coin}: leverage mismatch lokaal={local_p.leverage} OKX={okx_lev} - sync")
                local_p.leverage = okx_lev
                self._leverage_synced[coin] = okx_lev
                changed = True

            try:
                inst_id = self.ex.get_xperp_instid(coin)
                if inst_id:
                    algo = self.ex.find_algo_for_inst(inst_id)
                    if algo:
                        tp_okx = safe_float(algo.get("tpTriggerPx"))
                        sl_okx = safe_float(algo.get("slTriggerPx"))
                        algo_id = algo.get("algoId", "")
                        if algo_id and algo_id != local_p.okx_algo_id:
                            local_p.okx_algo_id = algo_id
                            changed = True
                        if tp_okx > 0 and abs(tp_okx - local_p.tp_price) / max(local_p.tp_price, 1e-9) > 0.0005:
                            log.warning(f"  {coin}: TP mismatch lokaal={local_p.tp_price} OKX={tp_okx} - sync")
                            local_p.tp_price = tp_okx
                            changed = True
                        if sl_okx > 0 and abs(sl_okx - local_p.sl_price) / max(local_p.sl_price, 1e-9) > 0.0005:
                            log.warning(f"  {coin}: SL mismatch lokaal={local_p.sl_price} OKX={sl_okx} - sync")
                            local_p.sl_price = sl_okx
                            changed = True
            except Exception as e:
                log.error(f"  {coin}: TP/SL sync fout: {e}")

            if changed:
                synced.append(coin)

        if self.cfg.CLEANUP_DANGLING_ALGO:
            try:
                all_pending = self.ex.fetch_algo_orders_pending()
                active_insts = set()
                for p in self.positions:
                    inst_id = self.ex.get_xperp_instid(p.coin)
                    if inst_id:
                        active_insts.add(inst_id)
                for algo in all_pending:
                    inst = str(algo.get("instId", ""))
                    algo_id = str(algo.get("algoId", ""))
                    if not inst or not algo_id:
                        continue
                    coin = inst.split("-")[0].upper()
                    if coin not in CONFIG.BASE_COINS:
                        continue
                    if inst not in active_insts:
                        log.warning(f"  DANGLING algo order voor {inst} - annuleren")
                        try:
                            self.ex.cancel_algo(inst, algoId=algo_id)
                            dangling_algo_cancelled.append(inst)
                        except Exception as e:
                            log.error(f"  Dangling cancel fout: {e}")
            except Exception as e:
                log.error(f"  Dangling algo cleanup fout: {e}")

        self.reconcile_report = {
            "local_before": sorted(local_coins),
            "okx": sorted(okx_coins),
            "removed_external": sorted(closed_external),
            "orphans_closed": sorted(orphans_closed),
            "adopted": sorted(adopted),
            "synced": sorted(synced),
            "dangling_algo_cancelled": sorted(dangling_algo_cancelled),
            "ts": ams_now().isoformat(),
        }
        # v47: bij de periodieke (quiet) reconcile alleen loggen als er
        # iets veranderde; de startup-reconcile logt altijd volledig.
        has_changes = bool(closed_external or orphans_closed or adopted
                           or synced or dangling_algo_cancelled)
        if (not quiet) or has_changes:
            log.info(f"Reconciliation klaar: {self.reconcile_report}")
            if quiet:
                log.info("=" * 60)
        save_state(self)

    def _adopt_orphan_position(self, coin, okx_p, inst_id) -> bool:
        try:
            pos_sz = float(okx_p.get("pos", 0) or 0)
            if abs(pos_sz) < 1e-9:
                return False
            side = "LONG" if pos_sz > 0 else "SHORT"
            size = abs(pos_sz)
            entry = float(okx_p.get("avgPx", 0) or 0)
            if entry <= 0:
                entry = self.ex.fetch_ticker_price(inst_id) if inst_id else 0
            if entry <= 0:
                return False
            lev = int(float(okx_p.get("lever", CONFIG.get_contract_size(coin)) or 2))
            mgn_mode = str(okx_p.get("mgnMode", CONFIG.MARGIN_MODE)).lower()
            if mgn_mode not in ("isolated", "cross"):
                mgn_mode = CONFIG.MARGIN_MODE

            tp = 0.0
            sl = 0.0
            algo_id = ""
            algo_clord = ""
            if inst_id:
                algo = self.ex.find_algo_for_inst(inst_id)
                if algo:
                    tp = safe_float(algo.get("tpTriggerPx"))
                    sl = safe_float(algo.get("slTriggerPx"))
                    algo_id = str(algo.get("algoId", ""))
                    algo_clord = str(algo.get("algoClOrdId", ""))
                    log.info(f"  {coin}: TP/SL uit OKX algo: TP={tp} SL={sl}")

            if sl <= 0:
                sl = entry * (0.98 if side == "LONG" else 1.02)
                log.warning(f"  {coin}: geen SL op OKX - fallback SL={sl}")
            if tp <= 0:
                tp = entry * (1.02 if side == "LONG" else 0.98)
                log.warning(f"  {coin}: geen TP op OKX - fallback TP={tp}")

            sl_dist_pct = abs(entry - sl) / entry if entry > 0 else 0
            contract_size = CONFIG.get_contract_size(coin)
            notional = entry * size * contract_size
            margin_used = notional / max(lev, 1)
            gross_loss = abs(entry - sl) * size * contract_size
            equity = self.paper_balance if self.mode == "PAPER" else self.live_balance
            risk_pct = gross_loss / equity if equity > 0 else 0
            rr = abs(tp - entry) / max(abs(entry - sl), 1e-9)

            liq = compute_liq_price(entry, sl, side, lev)
            liq_val = float(liq) if liq else 0.0

            pos = Position(
                coin=coin,
                symbol=inst_id or self.cfg.rest_symbol(coin),
                side=side,
                entry_price=entry,
                size=size,
                sl_price=sl,
                tp_price=tp,
                sl_source="RECONCILE_ADOPTED",
                rr=rr,
                entry_time=ams_now(),
                current_price=entry,
                tp_source="RECONCILE_ADOPTED",
                reserved_usdc=margin_used,
                leverage=lev,
                margin_mode=mgn_mode,
                liq_price=liq_val,
                margin_used_usdc=margin_used,
                okx_algo_id=algo_id,
                okx_algo_clord_id=algo_clord,
                risk_usdc_at_entry=gross_loss,
                risk_pct_at_entry=risk_pct,
                sl_distance_pct_at_entry=sl_dist_pct,
                slippage_assumption_pct=get_slippage(coin),
                roundtrip_cost_pct=get_roundtrip_cost_pct(coin),
                risk_usdc_after_fees=gross_loss,
                entry_reason="ADOPTED_FROM_OKX",
                adopted_from_okx=True,
                initial_size=size,
                fictive_sl_at_entry=0.0,
            )
            self.positions.append(pos)
            log.info(f"  {coin}: GEADOPTEERD {side} size={size} entry={entry} "
                     f"SL={sl} TP={tp} lev={lev}x")
            return True

        except Exception as e:
            log.error(f"  _adopt_orphan_position {coin} fout: {e}")
            return False

    def _load_state_file(self):
        st = load_state()
        if not st:
            return
        try:
            self.paper_balance = float(st.get("paper_balance", self.paper_balance))
            self.live_balance = float(st.get("live_balance", self.live_balance))
            if st.get("mode") in ("PAPER", "LIVE"):
                self.mode = st["mode"]
            self.auto_trade = bool(st.get("auto_trade", self.auto_trade))
            self.day_start_equity = float(st.get("day_start_equity", self.paper_balance))
            if st.get("day_start_date"):
                try:
                    self.day_start_date = datetime.fromisoformat(st["day_start_date"]).date()
                except Exception:
                    pass
            self.realized_today = float(st.get("realized_today", 0.0))
            self.halted_for_day = bool(st.get("halted_for_day", False))

            lct = st.get("last_close_ts", {}) or {}
            for c, ts in lct.items():
                try:
                    self._last_close_ts[str(c).upper()] = float(ts)
                except Exception:
                    pass

            lpc = st.get("leverage_per_coin", {}) or {}
            for c, lev in lpc.items():
                try:
                    CONFIG.LEVERAGE_PER_COIN[c.upper()] = max(1, min(
                        CONFIG.MARGIN_LEVERAGE_MAX, int(lev)))
                except Exception:
                    pass
            for p in st.get("positions", []):
                p["entry_time"] = datetime.fromisoformat(p["entry_time"]) if p.get("entry_time") else ams_now()
                allowed = {f for f in Position.__dataclass_fields__}
                p = {k: v for k, v in p.items() if k in allowed}
                if not p.get("initial_size"):
                    p["initial_size"] = float(p.get("size", 0) or 0)
                self.positions.append(Position(**p))
            for t in st.get("closed_trades", []):
                t["entry_time"] = datetime.fromisoformat(t["entry_time"]) if t.get("entry_time") else ams_now()
                t["exit_time"] = datetime.fromisoformat(t["exit_time"]) if t.get("exit_time") else ams_now()
                allowed = {f for f in ClosedTrade.__dataclass_fields__}
                t = {k: v for k, v in t.items() if k in allowed}
                self.closed_trades.append(ClosedTrade(**t))
        except Exception as e:
            log.error(f"_load_state_file fout: {e}")

    @property
    def balance(self):
        if self.mode == "PAPER":
            return self.paper_balance
        return self.live_balance

    def _refresh_balance(self, force=False):
        now = time.time()
        if not force and (now - self._balance_last_refresh) < self.cfg.BALANCE_REFRESH_SEC:
            return self.live_balance
        try:
            details = self.ex.fetch_usd_balance_details()
            self.live_balance_details = details
            total = float(details.get("total", 0.0))
            self.live_balance = total
            if total > 0:
                self.live_balance_last_error = ""
                if not self._balance_logged:
                    ccy = details.get("ccy", "USD")
                    log.info(f"OKX {ccy} saldo: ${total:.2f} "
                             f"(avail ${details.get('avail', 0):.2f}, "
                             f"frozen ${details.get('frozen', 0):.2f})")
                    self._balance_logged = True
            else:
                self.live_balance_last_error = self.ex._last_balance_error or ""
        except Exception as e:
            self.live_balance_last_error = str(e)
            log.error(f"balance ophalen mislukt: {e}")
        self._balance_last_refresh = now
        return self.live_balance

    def get_equity(self):
        with self.lock:
            upl = sum(p.unrealized_pnl for p in self.positions)
        if self.mode == "PAPER":
            return self.paper_balance + upl
        self._refresh_balance()
        # v178.1: equity gecorrigeerd voor OKX-orphan-uPnL, zodat de
        # dagstop-check, sizing en dashboard de volledige account-equiteit
        # zien (bot-posities zitten al in upl, orphans niet).
        orphan_upl = self._okx_orphan_unrealized()
        return self.live_balance + upl + orphan_upl

    def log(self, msg):
        line = f"[{ams_str('%H:%M:%S')} AMS] {msg}"
        self.log_lines.append(line)
        self.log_lines = self.log_lines[-300:]
        log.info(msg)

    def get_position(self, coin):
        with self.lock:
            for p in self.positions:
                if p.coin == coin:
                    return p
        return None

    def _has_position(self, coin):
        with self.lock:
            return any(p.coin == coin for p in self.positions)

    # -----------------------------------------------------------------
    # v178.1: OKX-posities ophalen (gecached) + normaliseren
    # -----------------------------------------------------------------
    def _fetch_okx_positions(self, force: bool = False) -> Optional[List[Dict[str, Any]]]:
        """Haal ruwe OKX SWAP-posities op, met korte cache.
        v175: None = fetch onbekend/mislukt zonder geldige cache."""
        now = time.time()
        ts, cached = self._okx_pos_cache
        if not force and (now - ts) < self.OKX_POS_CACHE_TTL:
            return cached
        try:
            res = self.ex._private("GET", "/api/v5/account/positions",
                                   params={"instType": "FUTURES"},
                                   tag="reconcile-pos")
            if not isinstance(res, dict) or res.get("code") != "0":
                log.error(f"[okx-pos] call faalde: {res}")
                # v175-fix: zonder eerder geslaagde fetch (ts==0) NOOIT een
                # lege lijst faken - None = onbekend.
                if ts <= 0:
                    return None
                return cached  # val terug op laatste bekende
            data = res.get("data", []) or []
            self._okx_pos_cache = (now, data)
            return data
        except Exception as e:
            log.error(f"[okx-pos] exceptie: {e}")
            if ts <= 0:
                return None
            return cached

    def _open_okx_positions(self) -> Optional[List[Dict[str, Any]]]:
        """Alleen posities met pos != 0. v175: None = fetch onbekend/mislukt."""
        raw = self._fetch_okx_positions()
        if raw is None:
            return None
        return [p for p in raw
                if safe_float(p.get("pos")) != 0.0]

    def _count_open_positions_okx(self) -> int:
        """Aantal werkelijke open posities op OKX (bot + orphans).
        v175: bij onbekende OKX-state conservatief het lokale aantal tellen
        (het maximum van beide telt in _can_open_new_position)."""
        try:
            open_pos = self._open_okx_positions()
            if open_pos is None:
                log.warning("[maxpos] OKX posities onbekend (fetch faalde) - "
                            "conservatief lokaal aantal gebruiken")
                return len(self.positions)
            return len(open_pos)
        except Exception as e:
            log.error(f"[maxpos] tellen faalde: {e}")
            return len(self.positions)

    def _okx_total_unrealized(self) -> float:
        """uPnL van ALLE OKX-posities (bot + orphans)."""
        try:
            open_pos = self._open_okx_positions()
            if open_pos is None:
                return 0.0
            return sum(safe_float(p.get("upl")) for p in open_pos)
        except Exception:
            return 0.0

    def _okx_orphan_unrealized(self) -> float:
        """uPnL van uitsluitend OKX-posities waar de bot GEEN lokale
        state voor heeft (dubbel-tellen van bot-posities voorkomen)."""
        try:
            with self.lock:
                local_coins = {p.coin for p in self.positions}
            open_pos = self._open_okx_positions()
            if open_pos is None:
                return 0.0
            total = 0.0
            for p in open_pos:
                coin = coin_from_inst_id(p.get("instId", ""))
                if coin and coin not in local_coins:
                    total += safe_float(p.get("upl"))
            return total
        except Exception:
            return 0.0

    def _can_open_new_position(self) -> Tuple[bool, str]:
        """Strengste van lokaal vs. OKX telt voor MAX_POSITIONS."""
        local_n = len(self.positions)
        okx_n = self._count_open_positions_okx()
        effective_n = max(local_n, okx_n)
        if effective_n >= self.cfg.MAX_POSITIONS:
            return False, (f"MAX_POSITIES bereikt: lokaal={local_n} "
                           f"OKX={okx_n} max={self.cfg.MAX_POSITIONS}")
        return True, ""

    # -----------------------------------------------------------------
    # v178.1: reconcile-debug + matching op genormaliseerde instId
    # -----------------------------------------------------------------
    def _debug_okx_positions(self):
        """Log ruwe OKX-posities vs. wat de bot verwacht (startup)."""
        data = self._fetch_okx_positions(force=True)
        if data is None:
            log.warning("[reconcile-debug] OKX posities onbekend (fetch faalde)")
            data = []
        log.info(f"[reconcile-debug] OKX geeft {len(data)} ruwe posities terug")
        for p in data:
            log.info(f"[reconcile-debug]   instId={p.get('instId', '?')} "
                     f"pos={p.get('pos', '?')} side={p.get('posSide', '?')} "
                     f"upl={p.get('upl', '?')}")
        for c in self.cfg.BASE_COINS:
            log.info(f"[reconcile-debug] bot verwacht {c} -> "
                     f"{self.cfg.rest_symbol(c)} "
                     f"(norm={normalize_inst_id(self.cfg.rest_symbol(c))})")
        # mismatch-detectie
        okx_n = len([p for p in data if safe_float(p.get("pos")) != 0])
        if okx_n != len(self.positions):
            log.warning(f"[reconcile-debug] MISMATCH: lokaal={len(self.positions)} "
                        f"OKX={okx_n}")

    def _find_okx_position_for_coin(self, coin: str) -> Optional[Dict[str, Any]]:
        """Zoek OKX-positie voor coin via genormaliseerde instId."""
        want = normalize_inst_id(self.cfg.rest_symbol(coin))
        # v175: None = onbekend -> geen match (aankoper: caller behandelt dat
        # als twijfel, niet als 'positie bestaat niet')
        open_pos = self._open_okx_positions()
        if open_pos is None:
            return None
        for p in open_pos:
            if normalize_inst_id(p.get("instId", "")) == want:
                return p
        return None

    def _check_daily_reset(self):
        today = ams_now().date()
        if today != self.day_start_date:
            with self.lock:
                self.day_start_date = today
                self.day_start_equity = (self.paper_balance
                                          if self.mode == "PAPER"
                                          else self.live_balance)
                self.realized_today = 0.0
                self.halted_for_day = False
            self.log(f"Nieuwe handelsdag (AMS) - start equity ${self.day_start_equity:.2f}")

    def _check_risk_limits(self, direction: Optional[str] = None):
        with self.lock:
            # v178.1: equity_effective (balance + bot-uPnL + orphan-uPnL)
            # i.p.v. kale balance voor de MIN_EQUITY-guard.
            eq = self.get_equity()
            if eq < self.cfg.MIN_EQUITY_USDC:
                return False, f"Equity ${eq:.2f} < MIN ${self.cfg.MIN_EQUITY_USDC:.2f}"
            if self.day_start_equity > 0:
                loss_pct = self.realized_today / self.day_start_equity
                if loss_pct <= -self.cfg.MAX_DAILY_LOSS_PCT:
                    if not self.halted_for_day:
                        self.halted_for_day = True
                        self.log(f"DAGSTOP: verlies {loss_pct*100:.2f}% "
                                 f"(limiet {self.cfg.MAX_DAILY_LOSS_PCT*100:.2f}%)")
                    return False, f"Dagverlies {loss_pct*100:.2f}%"
            if self.halted_for_day:
                return False, "Dagstop actief"
            # v178.1: strengste van lokaal vs. OKX telt (incl. orphans)
            if len(self.positions) >= self.cfg.MAX_POSITIONS:
                return False, f"Max posities ({self.cfg.MAX_POSITIONS})"
            try:
                ok, reason = self._can_open_new_position()
                if not ok:
                    return False, f"Entry geblokkeerd: {reason}"
            except Exception as e:
                log.error(f"[maxpos] OKX-telling faalde: {e}")

            if direction and self.cfg.ONLY_ONE_DIRECTION_AT_A_TIME and self.positions:
                dirs = {p.side for p in self.positions}
                if direction not in dirs and len(dirs) > 0:
                    return False, f"Correlatie: alleen {','.join(dirs)} toegestaan"

            if direction:
                same = [p for p in self.positions if p.side == direction]
                if len(same) >= self.cfg.CORRELATION_MAX_SAME_DIRECTION:
                    return False, f"Max {self.cfg.CORRELATION_MAX_SAME_DIRECTION} posities in {direction}"

        return True, ""

    def start(self):
        with self.lock:
            if self.running:
                return
            self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.log(f"Bot gestart (mode={self.mode})")

    def stop(self):
        self.running = False
        save_state(self)
        self.log("Bot gestopt")

    def _warmup(self):
        for coin in self.cfg.BASE_COINS:
            try:
                self._prefetch_coin(coin)
            except Exception as e:
                log.error(f"warmup {coin}: {e}")

    def _chart_refresh_loop(self):
        time.sleep(2)
        while True:
            for coin in self.cfg.BASE_COINS:
                try:
                    self.get_chart_image(coin, force_refresh=True)
                except Exception as e:
                    log.error(f"chart loop {coin}: {e}")
            time.sleep(self.cfg.CHART_REFRESH_SEC)

    def _prefetch_coin(self, coin):
        df_1h, sym1h = fetch_df_cached_multi(self.ex, coin, self.cfg.TF, self.cfg.FETCH_LIMIT)

        if df_1h is None or len(df_1h) < CONFIG.CHART_MIN_RENDER_ROWS:
            self.last_tick_status[coin] = {
                "error": f"geen 1H data ({sym1h})",
                "price": 0.0,
            }
            return

        with self._df_cache_lock:
            self._df_cache[coin] = df_1h
            if sym1h:
                self._df_symbol_used[coin] = sym1h

        try:
            # v46 REPAINT-FIX: ook in de prefetch alleen verse analyse
            # rond de candle-sluiting; anders cache hergebruiken.
            if should_run_fresh_analysis():
                entry = analyse_entry_mstt(
                    df_1h,
                    htf=fetch_mstt_htf(self.ex, coin),
                    coin=coin,
                )
            else:
                # v51 FIX: lege cache -> alsnog een verse analyse (fallback
                # bij startup buiten het candle-close-venster); zie _tick_coin.
                with self._df_cache_lock:
                    cached = self._analysis_cache.get(coin)
                if cached and cached.get("ok"):
                    entry = cached
                else:
                    try:
                        entry = analyse_entry_mstt(
                            df_1h,
                    htf=fetch_mstt_htf(self.ex, coin),
                            coin=coin,
                        )
                    except Exception as e2:
                        log.error(f"prefetch analyse fallback {coin}: {e2}")
                        entry = {"ok": False}
        except Exception as e:
            log.error(f"prefetch analyse {coin}: {e}")
            entry = {"ok": False}

        with self._df_cache_lock:
            self._analysis_cache[coin] = entry

        self.last_tick_status[coin] = {
            "ts": time.time(),
            "price": entry.get("price", 0.0) if entry.get("ok") else 0.0,
            "entry": entry,
            "has_position": self._has_position(coin),
            "symbol_used": sym1h or "",
        }

        try:
            self.get_chart_image(coin, force_refresh=True)
        except Exception as e:
            log.error(f"prefetch chart {coin}: {e}")

    def _loop(self):
        while self.running:
            try:
                # v189: periodieke klok-check (elke 15 min) - voorkomt OKX
                # 50102 "Timestamp request expired" door klokdrift (>1s drift
                # wordt gelogd als live-order-risico).
                now_ts_ts = time.time()
                if (now_ts_ts - self._last_timesync_ts) >= 900:
                    self._last_timesync_ts = now_ts_ts
                    try:
                        self.ex.sync_server_time()
                    except Exception as e:
                        log.error(f"[timesync] periodieke sync fout: {e}")

                # v178.1: periodieke reconcile (max 1x per 60s)
                now_ts = time.time()
                if (now_ts - self._last_reconcile_ts) >= self.RECONCILE_INTERVAL_SEC:
                    self._last_reconcile_ts = now_ts
                    try:
                        if hasattr(self, "_reconcile_with_okx"):
                            # v47: periodieke reconcile is quiet - geen
                            # banner-spam; logt alleen bij echte veranderingen
                            self._reconcile_with_okx(quiet=True)
                        # mismatch-warning
                        local_n = len(self.positions)
                        okx_n = self._count_open_positions_okx()
                        if local_n != okx_n:
                            orphans = max(0, okx_n - local_n)
                            log.warning(
                                f"[reconcile] MISMATCH: lokaal={local_n} OKX={okx_n} "
                                f"-> orphans={orphans}. "
                                f"({'MAX_POSITIONS telt het maximum van beide;' if orphans else 'Let op: OKX telt lager dan lokaal; '}"
                                f"_can_open_new_position gebruikt het strengste van beide.)")
                    except Exception as e:
                        log.error(f"[periodic-reconcile] fout: {e}")
                self.tick()
            except Exception as e:
                log.error(f"Tick fout: {e}")
                traceback.print_exc()
            time.sleep(self.cfg.LOOP_SLEEP)

    def _current_price(self, coin, df_1h):
        inst_id = self.ex.get_xperp_instid(coin)
        ws_sym = inst_id if inst_id else self.cfg.ws_symbol(coin)
        p = self.ticker.get_price(ws_sym)
        if p is not None and p > 0:
            return p
        if inst_id:
            try:
                p2 = self.ex.fetch_ticker_price(inst_id)
                if p2 is not None and p2 > 0:
                    return p2
            except Exception:
                pass
        if df_1h is not None and len(df_1h) > 0:
            return float(df_1h["close"].iloc[-1])
        return None

    def tick(self):
        self._check_daily_reset()
        self._refresh_balance()
        for coin in self.cfg.BASE_COINS:
            try:
                self._tick_coin(coin)
            except Exception as e:
                log.error(f"tick {coin}: {e}")
        if int(time.time()) % 60 < self.cfg.LOOP_SLEEP:
            save_state(self)

    def _cooldown_remaining(self, coin: str) -> float:
        if self.cfg.COOLDOWN_SEC <= 0:
            return 0.0
        last = self._last_close_ts.get(coin.upper(), 0.0)
        if last <= 0:
            return 0.0
        elapsed = time.time() - last
        remaining = self.cfg.COOLDOWN_SEC - elapsed
        return max(0.0, remaining)

    def _tick_coin(self, coin):
        df_1h, sym1h = fetch_df_cached_multi(self.ex, coin, self.cfg.TF, self.cfg.FETCH_LIMIT)

        if df_1h is None or len(df_1h) < CONFIG.CHART_MIN_RENDER_ROWS:
            self.last_tick_status[coin] = {"error": "no data 5m", "price": 0.0}
            return

        with self._df_cache_lock:
            self._df_cache[coin] = df_1h
            if sym1h:
                self._df_symbol_used[coin] = sym1h

        price = self._current_price(coin, df_1h)
        if price is None:
            return

        entry = {"ok": False}
        try:
            # v46 REPAINT-FIX: verse analyse alleen rond de 1H-candle-sluiting;
            # buiten dat venster de gecachte analyse van het sluitmoment hergebruiken.
            if should_run_fresh_analysis():
                entry = analyse_entry_mstt(
                    df_1h,
                    htf=fetch_mstt_htf(self.ex, coin),
                    coin=coin,
                )
            else:
                # v51 FIX: bij een lege cache (bv. direct na startup buiten
                # het candle-close-venster) alsnog een verse analyse draaien.
                # De gating geldt alleen voor VERVERSINGEN; zonder deze
                # fallback bleef de bot tot de eerstvolgende 1H-sluiting op
                # {"ok": False} staan: "1H entry data missing", RSI 0.0 en
                # geen GF/RSI/MACD op de chart.
                with self._df_cache_lock:
                    cached = self._analysis_cache.get(coin)
                if cached and cached.get("ok"):
                    entry = cached
                else:
                    entry = analyse_entry_mstt(
                        df_1h,
                    htf=fetch_mstt_htf(self.ex, coin),
                        coin=coin,
                    )
        except Exception as e:
            log.error(f"analyse {coin}: {e}")

        with self._df_cache_lock:
            self._analysis_cache[coin] = entry


        pos = self.get_position(coin)
        if pos is not None:
            pos.update_pnl(price)
            self._manage_position(pos, price, df_1h=df_1h, e=entry)
            pos = self.get_position(coin)

        long_entry = bool(entry.get("long_entry")) if entry.get("ok") else False
        short_entry = bool(entry.get("short_entry")) if entry.get("ok") else False

        if (self.mode == "LIVE" and not self.cfg.ALLOW_LIVE_SHORT):
            short_entry = False

        if long_entry and entry.get("ok"):
            tb = entry.get("triangle_age_long")
            tb = 0 if tb is None else int(tb)
            if tb > self.cfg.MSTT_SETUP_MAX_AGE_BARS:
                self.log(f"skip {coin}: LONG setup te oud ({tb} bars > {self.cfg.MSTT_SETUP_MAX_AGE_BARS})")
                self._record_skip(coin, f"LONG setup te oud (>{self.cfg.MSTT_SETUP_MAX_AGE_BARS} bars)")
                long_entry = False
        if short_entry and entry.get("ok"):
            tb = entry.get("triangle_age_short")
            tb = 0 if tb is None else int(tb)
            if tb > self.cfg.MSTT_SETUP_MAX_AGE_BARS:
                self.log(f"skip {coin}: SHORT setup te oud ({tb} bars > {self.cfg.MSTT_SETUP_MAX_AGE_BARS})")
                self._record_skip(coin, f"SHORT setup te oud (>{self.cfg.MSTT_SETUP_MAX_AGE_BARS} bars)")
                short_entry = False

        cd_remaining = self._cooldown_remaining(coin)
        if cd_remaining > 0:
            if long_entry or short_entry:
                self._record_skip(coin, f"cooldown {int(cd_remaining)}s")
            long_entry = False
            short_entry = False

        slip_now = get_slippage(coin)
        roundtrip_now = get_roundtrip_cost_pct(coin)

        skip_reasons = []
        if not self.auto_trade:
            skip_reasons.append("auto_trade OFF")
        else:
            ok_risk, reason_risk = self._check_risk_limits()
            if not ok_risk:
                skip_reasons.append(reason_risk)
            if self._has_position(coin):
                skip_reasons.append("already has position")
            if not entry.get("ok"):
                skip_reasons.append("5m entry data missing")
            if cd_remaining > 0:
                skip_reasons.append(f"cooldown {int(cd_remaining)}s")
            if entry.get("ok") and not long_entry and not short_entry:
                if entry.get("long_triangle") or entry.get("short_triangle"):
                    if (not entry.get("long_on_time")) and (not entry.get("short_on_time")):
                        skip_reasons.append(
                            f"BOS-setup buiten entry-venster "
                            f"(max {CONFIG.MSTT_ENTRY_MAX_AGE_BARS} bars na BOS-candle)")
                    if entry.get("long_triangle") and not entry.get("long_cond_ok"):
                        if entry.get("long_invalidated"):
                            skip_reasons.append("LONG BOS-setup geïnvalideerd (Auto-Invalidate: close terug door BOS-lijn)")
                        if not entry.get("long_candle_ok"):
                            skip_reasons.append("LONG: entry-candle niet bullish")
                        if not entry.get("long_rsi_ok"):
                            skip_reasons.append(f"LONG: LTF-RSI <= {CONFIG.MSTT_LTF_RSI_BUY_MIN:.0f}")
                        if entry.get("golden_long") and not entry.get("long_cond_ok"):
                            if not entry.get("htf_valid"):
                                skip_reasons.append("LONG: HTF-data ongeldig (EXTENDED geblokkeerd)")
                            elif safe_float(entry.get("htf_rsi")) <= CONFIG.MSTT_HTF_RSI_BUY_MIN:
                                skip_reasons.append(f"LONG: HTF-RSI <= {CONFIG.MSTT_HTF_RSI_BUY_MIN:.0f}")
                    if entry.get("short_triangle") and not entry.get("short_cond_ok"):
                        if entry.get("short_invalidated"):
                            skip_reasons.append("SHORT BOS-setup geïnvalideerd (Auto-Invalidate: close terug door BOS-lijn)")
                        if not entry.get("short_candle_ok"):
                            skip_reasons.append("SHORT: entry-candle niet bearish")
                        if CONFIG.MSTT_SELL_LTF_RSI_ENABLED and not entry.get("short_rsi_ok"):
                            skip_reasons.append(f"SHORT: LTF-RSI >= {CONFIG.MSTT_LTF_RSI_SELL_MAX:.0f}")
                        if entry.get("golden_short") and not entry.get("short_cond_ok"):
                            if not entry.get("htf_valid"):
                                skip_reasons.append("SHORT: HTF-data ongeldig (EXTENDED geblokkeerd)")
                            elif safe_float(entry.get("htf_rsi")) >= CONFIG.MSTT_HTF_RSI_SELL_MAX:
                                skip_reasons.append(f"SHORT: HTF-RSI >= {CONFIG.MSTT_HTF_RSI_SELL_MAX:.0f}")
                else:
                    skip_reasons.append("geen MSTT BOS-break binnen lookback")

        with self.lock:
            if coin not in self.skip_counters:
                self.skip_counters[coin] = {}
            for r in skip_reasons:
                key = r.split("(")[0].strip()[:60]
                self.skip_counters[coin][key] = self.skip_counters[coin].get(key, 0) + 1

        entry_reason = ""
        if long_entry:
            entry_reason = (f"MSTT_LONG_BOS_BREAK_LTF_TREND_BULL_HTF_DIR_BULL_"
                            f"HTF_RSI_ABOVE_{int(CONFIG.MSTT_HTF_RSI_BUY_MIN)}_"
                            f"LTF_RSI_ABOVE_{int(CONFIG.MSTT_LTF_RSI_BUY_MIN)}_"
                            f"MODE_{entry.get('long_mode', 'EXTENDED')}")
        elif short_entry:
            entry_reason = (f"MSTT_SHORT_BOS_BREAK_LTF_TREND_BEAR_HTF_DIR_BEAR_"
                            f"HTF_RSI_BELOW_{int(CONFIG.MSTT_HTF_RSI_SELL_MAX)}_"
                            f"LTF_RSI_BELOW_{int(CONFIG.MSTT_LTF_RSI_SELL_MAX)}_"
                            f"MODE_{entry.get('short_mode', 'EXTENDED')}")

        self.last_tick_status[coin] = {
            "ts": time.time(),
            "price": price,
            "entry": entry,
            "has_position": pos is not None,
            "min_tp_pct": get_min_tp_distance_pct(coin) * 100,
            "slippage": slip_now,
            "slippage_source": "dyn" if self.cfg.DYN_SLIPPAGE_ENABLED else "static",
            "roundtrip_cost_pct": roundtrip_now,
            "gf_line": entry.get("gf_line", 0) if entry.get("ok") else 0,
            "gf_is_up": bool(entry.get("gf_is_up")) if entry.get("ok") else False,
            "long_triangle": bool(entry.get("long_triangle")) if entry.get("ok") else False,
            "short_triangle": bool(entry.get("short_triangle")) if entry.get("ok") else False,
            "triangle_bar_long": entry.get("triangle_bar_long") if entry.get("ok") else None,
            "triangle_bar_short": entry.get("triangle_bar_short") if entry.get("ok") else None,
            "macd_hist": entry.get("macd_hist", 0) if entry.get("ok") else 0,
            "rsi": entry.get("rsi", 0) if entry.get("ok") else 0,
            "long_macd_rsi_ok": bool(entry.get("long_macd_rsi_ok")) if entry.get("ok") else False,
            "short_macd_rsi_ok": bool(entry.get("short_macd_rsi_ok")) if entry.get("ok") else False,
            "long_cond_ok": bool(entry.get("long_cond_ok")) if entry.get("ok") else False,
            "short_cond_ok": bool(entry.get("short_cond_ok")) if entry.get("ok") else False,
            "long_entry": long_entry,
            "short_entry": short_entry,
            "long_tp_ref": entry.get("long_tp_ref") if entry.get("ok") else None,
            "long_setup_consumed": bool(entry.get("long_setup_consumed")) if entry.get("ok") else False,
            "long_tp_reached": bool(entry.get("long_tp_reached")) if entry.get("ok") else False,
            "long_tp_dist_pct": entry.get("long_tp_dist_pct") if entry.get("ok") else None,
            "short_tp_ref": entry.get("short_tp_ref") if entry.get("ok") else None,
            "short_setup_consumed": bool(entry.get("short_setup_consumed")) if entry.get("ok") else False,
            "short_tp_reached": bool(entry.get("short_tp_reached")) if entry.get("ok") else False,
            "short_tp_dist_pct": entry.get("short_tp_dist_pct") if entry.get("ok") else None,
            # v187: MSTT-status voor het dashboard
            "mstt_ltf_trend": entry.get("ltf_trend") if entry.get("ok") else 0,
            "mstt_htf_dir": entry.get("htf_dir") if entry.get("ok") else 0,
            "mstt_htf_valid": bool(entry.get("htf_valid")) if entry.get("ok") else False,
            "mstt_htf_rsi": entry.get("htf_rsi") if entry.get("ok") else 0.0,
            "mstt_htf_tf": entry.get("htf_timeframe", CONFIG.MSTT_HTF_TF) if entry.get("ok") else CONFIG.MSTT_HTF_TF,
            "mstt_long_mode": entry.get("long_mode", "") if entry.get("ok") else "",
            "mstt_short_mode": entry.get("short_mode", "") if entry.get("ok") else "",
            "mstt_bos_kind_long": entry.get("bos_kind_long") if entry.get("ok") else None,
            "mstt_bos_kind_short": entry.get("bos_kind_short") if entry.get("ok") else None,
            "long_sl_ref": entry.get("long_sl_ref") if entry.get("ok") else None,
            "short_sl_ref": entry.get("short_sl_ref") if entry.get("ok") else None,
            "long_tp1_ref": entry.get("long_tp1_ref") if entry.get("ok") else None,
            "short_tp1_ref": entry.get("short_tp1_ref") if entry.get("ok") else None,
            "entry_long_zone_ok": entry.get("entry_long_zone") is not None if entry.get("ok") else False,
            "entry_short_zone_ok": entry.get("entry_short_zone") is not None if entry.get("ok") else False,
            "psar_trend": entry.get("psar_trend", 0) if entry.get("ok") else 0,
            "psar_flip_age_long": entry.get("psar_flip_age_long") if entry.get("ok") else None,
            "psar_flip_age_short": entry.get("psar_flip_age_short") if entry.get("ok") else None,
            "entry_reason": entry_reason,
            "skip_reasons": list(skip_reasons),
            "skip_counters": dict(self.skip_counters.get(coin, {})),
            "symbol_used": sym1h or "",
            "leverage": CONFIG.get_leverage(coin),
            "risk_per_trade_pct": self.cfg.RISK_PER_TRADE_PCT,
            "risk_pct_coin": self.cfg.get_risk_pct(coin),
            "partial_tp_enabled": self.cfg.PARTIAL_TP_ENABLED,
            "partial_tp_fraction_1": self.cfg.PARTIAL_TP_FRACTION_1,
            "partial_tp_fraction_2": self.cfg.PARTIAL_TP_FRACTION_2,
            "max_positions": self.cfg.MAX_POSITIONS,
            "daily_stop_loss_pct": self.cfg.MAX_DAILY_LOSS_PCT,
            "gf_length": self.cfg.GF_LENGTH,
            "gf_poles": self.cfg.GF_POLES,
            "gf_signal_lookback": self.cfg.GF_SIGNAL_LOOKBACK,
            "gf_setup_max_age_bars": self.cfg.MSTT_SETUP_MAX_AGE_BARS,
            "cooldown_sec": self.cfg.COOLDOWN_SEC,
            "cooldown_remaining_sec": cd_remaining,
            "sl_source_30m": "MSTT ATR-SL (geen 30m-zones)",
            "ws_price": self.ticker.get_price(
                self.ex.get_xperp_instid(coin) or self.cfg.ws_symbol(coin)
            ) or 0.0,
        }

        if not self.auto_trade:
            return

        if long_entry:
            ok, _ = self._check_risk_limits(direction="LONG")
            if not ok or self._has_position(coin):
                return
            if not entry.get("ok"):
                return
            zone = entry.get("entry_long_zone")
            self._open_position(
                coin, price, "LONG", zone,
                gf_line=entry.get("gf_line", 0),
                atr_value=entry.get("atr", 0.0),
                entry_reason=entry_reason,
                flip_age=entry.get("psar_flip_age_long"),
                tp_ref=entry.get("long_tp_ref"),
                fictive_sl_ref=entry.get("long_fictive_sl_ref"),
                entry_ref=entry.get("long_entry_ref"),
                triangle_bar_offset=entry.get("triangle_bar_long"),
                tp1_price=entry.get("long_tp1_ref"),
                tp2_price=entry.get("long_tp2_ref"),
                mstt_mode=entry.get("long_mode", ""),
            )
            return

        if short_entry:
            ok, _ = self._check_risk_limits(direction="SHORT")
            if not ok or self._has_position(coin):
                return
            if not entry.get("ok"):
                return
            zone = entry.get("entry_short_zone")
            self._open_position(
                coin, price, "SHORT", zone,
                gf_line=entry.get("gf_line", 0),
                atr_value=entry.get("atr", 0.0),
                entry_reason=entry_reason,
                flip_age=entry.get("psar_flip_age_short"),
                tp_ref=entry.get("short_tp_ref"),
                fictive_sl_ref=entry.get("short_fictive_sl_ref"),
                entry_ref=entry.get("short_entry_ref"),
                triangle_bar_offset=entry.get("triangle_bar_short"),
                tp1_price=entry.get("short_tp1_ref"),
                tp2_price=entry.get("short_tp2_ref"),
                mstt_mode=entry.get("short_mode", ""),
            )
            return

    def _record_skip(self, coin, msg):
        with self.lock:
            if coin not in self.last_tick_status:
                self.last_tick_status[coin] = {}
            if not isinstance(self.last_tick_status[coin], dict):
                self.last_tick_status[coin] = {}
            self.last_tick_status[coin].setdefault("skip_reasons", [])
            if msg not in self.last_tick_status[coin]["skip_reasons"]:
                self.last_tick_status[coin]["skip_reasons"].append(msg)

    def _open_position(self, coin, price, direction, zone,
                       gf_line=0.0, atr_value=0.0,
                       leverage_override=None, force=False, entry_reason="",
                       flip_age=None,
                       tp_ref=None, fictive_sl_ref=None, entry_ref=None,
                       triangle_bar_offset=None,
                       tp1_price=None, tp2_price=None, mstt_mode=""):
        with self.lock:
            if self._has_position(coin):
                self.log(f"skip {coin}: heeft al een positie")
                self._record_skip(coin, "heeft al een positie")
                return

            if (self.mode == "LIVE" and direction == "SHORT"
                    and not self.cfg.ALLOW_LIVE_SHORT):
                self.log(f"skip {coin}: LIVE short uitgeschakeld")
                self._record_skip(coin, "LIVE short uitgeschakeld")
                return

            cd_remaining = self._cooldown_remaining(coin)
            if cd_remaining > 0 and not force:
                msg = f"cooldown actief ({int(cd_remaining)}s resterend)"
                self.log(f"skip {coin}: {msg}")
                self._record_skip(coin, msg)
                return

            ok_corr, reason_corr = self._check_risk_limits(direction=direction)
            if not ok_corr and not force:
                self.log(f"skip {coin}: {reason_corr}")
                self._record_skip(coin, f"risk: {reason_corr}")
                return

            lev = int(leverage_override if leverage_override is not None else CONFIG.get_leverage(coin))
            lev = max(1, min(CONFIG.MARGIN_LEVERAGE_MAX, lev))
            td_mode = CONFIG.MARGIN_MODE

            # v188 (MSTT-CLEAN): de indicator geeft de SL aan
            # (SL ATR Multi x ATR). Bij handmatige orders (zonder
            # MSTT-setup) valt de bot terug op een pure ATR-SL.
            _sl_atr = atr_value
            if _sl_atr <= 0:
                msg = f"SL=None (geen geldige ATR voor {coin})"
                self.log(f"skip {coin}: {msg}")
                self._record_skip(coin, msg)
                return
            _mult = CONFIG.MSTT_DEFAULT_SL_ATR_MULT if mstt_mode == "DEFAULT" else CONFIG.MSTT_SL_ATR_MULT
            if fictive_sl_ref is not None and fictive_sl_ref > 0:
                real_sl = quantize_price(coin, fictive_sl_ref)
                sl_src = (f"MSTT-SL ({mstt_mode or 'EXTENDED'}: "
                          f"{_mult}x ATR)")
                _fictive_fallback = fictive_sl_ref
            else:
                if direction == "LONG":
                    raw_sl = price - _mult * _sl_atr
                else:
                    raw_sl = price + _mult * _sl_atr
                real_sl = quantize_price(coin, raw_sl)
                sl_src = f"ATR-SL ({_mult}x ATR)"
                _fictive_fallback = real_sl

            real_sl = quantize_price(coin, real_sl)
            # v49: hard vangnet - de SL mag maximaal 10% van de entry staan
            # (geldt voor ALLE coins, ook na quantisatie).
            if real_sl is not None and price > 0:
                _cap = max(0.0, CONFIG.SL_ABS_MAX_DISTANCE_PCT)
                if direction == "LONG" and real_sl < price * (1.0 - _cap):
                    real_sl = quantize_price(coin, price * (1.0 - _cap))
                elif direction == "SHORT" and real_sl > price * (1.0 + _cap):
                    real_sl = quantize_price(coin, price * (1.0 + _cap))
            sl_dist_pct = abs(price - real_sl) / price

            # v188: TP uit de MSTT-ladder (TP3 = vast doel)
            if tp_ref is not None and fictive_sl_ref is not None and entry_ref is not None:
                if tp_ref <= 0 or (direction == "LONG" and tp_ref <= entry_ref) \
                        or (direction == "SHORT" and tp_ref >= entry_ref):
                    msg = "TP ref ongeldig (setup)"
                    self.log(f"skip {coin}: {msg}")
                    self._record_skip(coin, msg)
                    return
                tp = quantize_price(coin, tp_ref)
                fictive_sl = quantize_price(coin, fictive_sl_ref)
                ref_risk = abs(entry_ref - fictive_sl_ref)
                rr = (abs(tp - entry_ref) / ref_risk) if ref_risk > 0 else self.cfg.RISK_REWARD
                tp_src = "MSTT_TARGETS_" + (mstt_mode or "EXTENDED")
            else:
                # fallback (handmatige orders zonder setup-TP)
                if _fictive_fallback is None or _fictive_fallback <= 0:
                    self.log(f"skip {coin}: fictive_sl invalid (fallback)")
                    self._record_skip(coin, "fictive_sl invalid (fallback)")
                    return
                fictive_sl = quantize_price(coin, _fictive_fallback)
                tp_rr, rr, tp_src0 = compute_tp_rr(
                    price, fictive_sl, direction, self.cfg.RISK_REWARD)
                if tp_rr is None:
                    self.log(f"skip {coin}: TP=None ({tp_src0})")
                    self._record_skip(coin, f"TP=None ({tp_src0})")
                    return

            if not force:
                if direction == "SHORT" and tp >= price:
                    msg = (f"SHORT setup te oud - TP ${format_price(coin, tp)} ligt boven "
                           f"prijs ${format_price(coin, price)} "
                           f"({triangle_bar_offset or 0} bars terug)")
                    self.log(f"skip {coin}: {msg}")
                    self._record_skip(coin, "setup te oud (prijs voorbij TP)")
                    return
                if direction == "LONG" and tp <= price:
                    msg = (f"LONG setup te oud - TP ${format_price(coin, tp)} ligt onder "
                           f"prijs ${format_price(coin, price)} "
                           f"({triangle_bar_offset or 0} bars terug)")
                    self.log(f"skip {coin}: {msg}")
                    self._record_skip(coin, "setup te oud (prijs voorbij TP)")
                    return

            min_tp = get_min_tp_distance_pct(coin)
            actual_tp_dist = abs(tp - price) / price
            if actual_tp_dist < min_tp and not force:
                msg = (f"TP te dichtbij "
                       f"({actual_tp_dist*100:.3f}% < {min_tp*100:.3f}%)")
                self.log(f"skip {coin}: {msg}")
                self._record_skip(coin, msg)
                return

            # --- Sizing (v169/v172: risk-based size, minimaal 1 contract) ---
            equity = self.get_equity()
            risk_pct = self.cfg.get_risk_pct(coin)

            # v46: schaal het risico omlaag bij een lage werkelijke RR
            # i.p.v. de trade te weigeren (meer data, minder variantie).
            if self.cfg.RISK_SCALE_ON_LOW_RR_ENABLED and rr and rr > 0:
                scale = min(1.0, max(self.cfg.RISK_SCALE_MIN_FACTOR,
                                     rr / max(self.cfg.RISK_REWARD, 0.1)))
                risk_pct = risk_pct * scale

            size, notional, margin, risk_usdc, risk_after_fees, roundtrip_pct = \
                compute_size_for_risk(equity, price, real_sl, risk_pct, lev, coin)

            if size is None or size <= 0 or risk_after_fees <= 0:
                msg = "sizing mislukt (risk_after_fees <= 0 of geen geldige size)"
                # v45a: log maar 1x per COOLDOWN per coin (voorkomt spam elke tick)
                key = f"{coin}:{msg}"
                last_log = self._last_sizing_skip_log.get(key, 0.0)
                if (time.time() - last_log) >= self.cfg.COOLDOWN_SEC:
                    self._last_sizing_skip_log[key] = time.time()
                    self.log(f"skip {coin}: {msg}")
                self._record_skip(coin, msg)
                return

            if margin > equity:
                msg = (f"margin past niet: ${margin:.2f} > equity "
                       f"${equity:.2f} (lev={lev}x)")
                self.log(f"skip {coin}: {msg}")
                self._record_skip(coin, msg)
                return

            sl_dist_pct_entry = abs(price - real_sl) / price if price > 0 else 0.0
            gross_loss = abs(price - real_sl) * size * CONFIG.get_contract_size(coin)
            liq = compute_liq_price(price, real_sl, direction, lev)
            liq_val = float(liq) if liq else 0.0

            inst_id = None
            order_id = ""
            clord = ""
            algo_id = ""
            algo_clord = ""
            fill_price = price
            entry_slip_actual = 0.0

            if self.mode == "LIVE":
                if not self.ex.apiKey:
                    msg = "LIVE mode zonder API keys"
                    self.log(f"skip {coin}: {msg}")
                    self._record_skip(coin, msg)
                    return
                inst_id = self.ex.get_xperp_instid(coin)
                if not inst_id:
                    msg = "geen X-PERP instrument gevonden"
                    self.log(f"skip {coin}: {msg}")
                    self._record_skip(coin, msg)
                    return

                lev_res = self.ex.set_leverage(
                    inst_id, lev, mgnMode=CONFIG.MARGIN_MODE, posSide="net")
                if not lev_res.get("ok"):
                    self.log(f"waarschuwing {coin}: set_leverage mislukt: {lev_res.get('error')}")

                side_okx = "buy" if direction == "LONG" else "sell"
                ores = self.ex.create_market_order(
                    inst_id, side_okx, size,
                    tdMode=CONFIG.MARGIN_MODE, posSide=None, lever=lev)
                if not ores.get("ok"):
                    msg = f"OKX market order geweigerd: {ores.get('error')}"
                    self.log(f"skip {coin}: {msg}")
                    self._record_skip(coin, msg)
                    return

                order_id = ""
                try:
                    odata = (ores.get("result") or {}).get("data") or []
                    if odata:
                        order_id = str(odata[0].get("ordId", "") or "")
                except Exception:
                    pass

                try:
                    time.sleep(0.4)
                    fill = self.ex.find_recent_fill(inst_id, side=side_okx)
                    if fill and float(fill.get("fill_px", 0) or 0) > 0:
                        fill_price = float(fill["fill_px"])
                        entry_slip_actual = abs(fill_price - price) / price \
                            if price > 0 else 0.0
                        self.log(f"OKX entry-fill {coin}: {fill_price}")
                except Exception as e:
                    log.debug(f"entry fill ophalen {coin}: {e}")

                # TP/SL als OCO algo (geprotteerd: SL-only fallback)
                close_side = "sell" if direction == "LONG" else "buy"
                ares = self.ex.place_oco_protected(
                    inst_id, close_side, size, tp, real_sl,
                    tdMode=CONFIG.MARGIN_MODE, posSide="net", fill_price=fill_price)
                if ares.get("ok"):
                    try:
                        adata = (ares.get("result") or {}).get("data") or []
                        if adata:
                            algo_id = str(adata[0].get("algoId", "") or "")
                            algo_clord = str(adata[0].get("algoClOrdId", "") or "")
                    except Exception:
                        pass
                    self.log(f"OKX OCO {coin}: TP={tp} SL={real_sl} "
                             f"mode={ares.get('mode')}")
                else:
                    self.log(f"waarschuwing {coin}: TP/SL algo mislukt: "
                             f"{ares.get('error')} - SL/TP volgt via bot-loop")

            entry_eff = fill_price
            if entry_eff <= 0:
                entry_eff = price

            if margin * (entry_eff / price if price > 0 else 1.0) > equity \
                    and self.mode == "LIVE" and not force:
                msg = "margin past niet (na entry-fill)"
                self.log(f"skip {coin}: {msg}")
                self._record_skip(coin, msg)
                return

            risk_pct_at_entry = gross_loss / equity if equity > 0 else 0.0
            p = Position(
                coin=coin,
                symbol=inst_id or self.cfg.rest_symbol(coin),
                side=direction,
                entry_price=entry_eff,
                size=size,
                sl_price=real_sl,
                tp_price=tp,
                sl_source=sl_src,
                rr=rr if rr else self.cfg.RISK_REWARD,
                entry_time=ams_now(),
                entry_zone_kind="",
                entry_zone_top=0.0,
                entry_zone_bottom=0.0,
                current_price=entry_eff,
                tp_source=tp_src,
                flip_start_level=0.0,
                reserved_usdc=margin,
                leverage=lev,
                margin_mode=CONFIG.MARGIN_MODE,
                liq_price=liq_val,
                margin_used_usdc=margin,
                okx_order_id=order_id,
                okx_clord_id=clord,
                okx_algo_id=algo_id,
                okx_algo_clord_id=algo_clord,
                okx_last_fill_px=entry_eff,
                risk_usdc_at_entry=gross_loss,
                risk_pct_at_entry=risk_pct_at_entry,
                sl_distance_pct_at_entry=sl_dist_pct_entry,
                slippage_assumption_pct=get_slippage(coin),
                roundtrip_cost_pct=roundtrip_pct,
                risk_usdc_after_fees=risk_after_fees,
                entry_reason=entry_reason,
                flip_age_at_entry=(int(flip_age) if flip_age is not None else -1),
                gf_line_at_entry=gf_line,
                fictive_sl_at_entry=fictive_sl,
                entry_ref_at_setup=(entry_ref if entry_ref else 0.0),
                triangle_bar_offset=int(triangle_bar_offset or 0),
                tp_dist_pct_at_entry=(actual_tp_dist * 100.0),
                initial_size=size,
                tp1_price=(float(tp1_price) if tp1_price else 0.0),
                tp2_price=(float(tp2_price) if tp2_price else 0.0),
            )
            self.positions.append(p)
            save_state(self)

            self.log(f"OPEN {direction} {coin} size={int(size)} "
                     f"@ ${format_price(coin, entry_eff)} | SL=${format_price(coin, real_sl)} "
                     f"({sl_src}) | TP=${format_price(coin, tp)} (RR {p.rr:.2f}) | "
                     f"lev={lev}x margin=${margin:.2f} risk=${gross_loss:.2f}")

    def _manage_position(self, p, price, df_1h=None, e=None):
        # v173 ongewijzigd — partial-TP logica blijft hetzelfde.
        with self.lock:

            # v178: break-even-SL met kostenbuffer zodra TP1 gevraagd is
            try:
                self._ensure_breakeven_sl_locked(p, price)
            except Exception as _be_err:
                # v180: NIET meer slukken op debug - volledige traceback
                log.warning(f"BE-SL check fout {p.coin}: {_be_err}\n"
                            f"{traceback.format_exc()}")



            if self.cfg.GF_TOUCH_EXIT_ONLY:
                gf_now = safe_float(e.get("gf_line", 0.0)) if (e and e.get("ok")) else 0.0
                if gf_now > 0:
                    if p.side == "LONG" and price <= gf_now:
                        self.log(f"GF-TOUCH EXIT {p.coin} LONG @ ${format_price(p.coin, price)} "
                                 f"<= GF ${format_price(p.coin, gf_now)}")
                        self._close_position_locked(p, price, "GF_TOUCH")
                        return
                    if p.side == "SHORT" and price >= gf_now:
                        self.log(f"GF-TOUCH EXIT {p.coin} SHORT @ ${format_price(p.coin, price)} "
                                 f">= GF ${format_price(p.coin, gf_now)}")
                        self._close_position_locked(p, price, "GF_TOUCH")
                        return

            # =================================================================
            # v187 (MSTT48): 3-TP-LADDER op ABSOLUTE niveaus (Show Entry/SL/TP):
            #   TP1 (4x ATR) geraakt -> sluit 33%, SL naar entry (break-even)
            #   TP2 (8x ATR) geraakt -> sluit nog 33%, SL blijft op entry
            #   TP3 (12x ATR = p.tp_price) geraakt -> sluit de resterende positie
            # In DEFAULT-modus (Golden Rule conflict) staan TP1=TP2=TP3 op het
            # kleine default-TP1-niveau, dus de ladder valt samen op TP1.
            # De SL wordt slechts EENMAAL verplaatst (na TP1, door de
            # BE-SL-mechaniek hieronder); daarna NIET verder getraild
            # (EARLY-BE en TRAILING zijn in MSTT48 standaard UIT).
            # =================================================================
            if (self.cfg.PARTIAL_TP_ENABLED
                    and p.size > 0
                    and not self.cfg.GF_TOUCH_EXIT_ONLY):
                try:
                    initial = p.initial_size if getattr(p, "initial_size", 0) > 0 else p.size
                    tp1 = getattr(p, "tp1_price", 0.0) or p.tp_price
                    tp2 = getattr(p, "tp2_price", 0.0) or p.tp_price

                    def _mstt_hit(level):
                        if not level or level <= 0:
                            return False
                        return (price >= level) if p.side == "LONG" else (price <= level)

                    if initial < 2:
                        if not (p.tp1_done and p.tp2_done) and _mstt_hit(tp1):
                            # v46 FIX: partials overgeslagen (size < 2), maar
                            # tp1_done activeert wél de BE-SL (SL naar entry).
                            p.tp1_done = True
                            p.tp2_done = True
                            self.log(f"info {p.coin}: partial-TP overgeslagen "
                                     f"(size={int(initial)} < 2 contracten -> hele "
                                     f"positie naar TP3); TP1 gehit -> BE-SL nu "
                                     f"geactiveerd")
                            save_state(self)
                    else:
                        if not p.tp1_done and _mstt_hit(tp1):
                            target = int(round(initial * self.cfg.PARTIAL_TP_FRACTION_1))
                            # houd minimaal 1 contract over voor TP2 én TP3
                            max_target = p.size - 2
                            if max_target < 1:
                                p.tp1_done = True
                                self.log(f"info {p.coin}: TP1-partial overgeslagen "
                                         f"(geen contracten te reserveren)")
                                save_state(self)
                            else:
                                target = max(1, min(target, max_target))
                                if target <= p.size and self._take_partial_locked(
                                        p, price, target, "TP1_PARTIAL_MSTT"):
                                    p.tp1_done = True
                                    # Golden Rule: SL naar entry punt (break-even)
                                    save_state(self)

                        if (p.tp1_done and not p.tp2_done and _mstt_hit(tp2)):
                            target = int(round(initial * self.cfg.PARTIAL_TP_FRACTION_2))
                            max_target = p.size - 1
                            if max_target < 1:
                                p.tp2_done = True
                                self.log(f"info {p.coin}: TP2-partial overgeslagen "
                                         f"(geen contract te reserveren voor TP3)")
                                save_state(self)
                                target = 0
                            else:
                                target = max(1, min(target, max_target))
                            if target > 0 and self._take_partial_locked(
                                    p, price, target, "TP2_PARTIAL_MSTT"):
                                p.tp2_done = True
                                save_state(self)
                except Exception as _err:
                    # v180: NIET slikken op debug - volledige traceback
                    log.warning(f"PARTIAL-TP check fout {p.coin}: {_err}\n"
                                f"{traceback.format_exc()}")
            if p.liq_price > 0:
                if p.side == "LONG" and price <= p.liq_price:
                    self.log(f"LIQUIDATIE {p.coin} @ ${format_price(p.coin, price)}")
                    self._close_position_locked(p, price, "LIQUIDATED")
                    return
                if p.side == "SHORT" and price >= p.liq_price:
                    self.log(f"LIQUIDATIE {p.coin} @ ${format_price(p.coin, price)}")
                    self._close_position_locked(p, price, "LIQUIDATED")
                    return

            if p.side == "LONG":
                if price <= p.sl_price:
                    self._close_position_locked(p, price, "SL")
                    return
                if (not self.cfg.GF_TOUCH_EXIT_ONLY) and price >= p.tp_price:
                    self._close_position_locked(p, price, "TP")
                    return
            else:
                if price >= p.sl_price:
                    self._close_position_locked(p, price, "SL")
                    return
                if (not self.cfg.GF_TOUCH_EXIT_ONLY) and price <= p.tp_price:
                    self._close_position_locked(p, price, "TP")
                    return

    def _partial_progress(self, p, price):
        if p.tp_price <= 0 or p.entry_price <= 0:
            return 0.0
        dist_total = abs(p.tp_price - p.entry_price)
        if dist_total <= 0:
            return 0.0
        if p.side == "LONG":
            progressed = price - p.entry_price
        else:
            progressed = p.entry_price - price
        return max(0.0, min(2.0, progressed / dist_total))

    def _ensure_breakeven_sl_locked(self, p, price, require_tp1=True):
        """v178: verschuif de SL naar break-even + kostenbuffer na TP1.

        INTACTE GARANTIES:
        - max/min t.o.v. de oude SL: de SL wordt NOOIT slechter.
        - LIVE: de OKX algo-order wordt eerst ge-amend; lokaal sl_price
          wordt pas bijgewerkt als dat lukt (geen desync), met retry.
        - PAPER: lokaal sl_price wordt direct bijgewerkt.
        """
        if not CONFIG.BE_SL_AFTER_TP1_ENABLED:
            return
        if getattr(p, "be_sl_applied", False) or getattr(p, "reduce_only", False):
            return
        if require_tp1 and not getattr(p, "tp1_done", False):
            return
        if p.entry_price <= 0 or p.sl_price <= 0:
            return
        if getattr(p, "be_sl_pending", False):
            # vorige amend faalde; check poging-limiet
            if getattr(p, "be_sl_attempts", 0) >= CONFIG.BE_SL_MAX_ATTEMPTS:
                self.log(f"waarschuwing {p.coin}: BE-SL amend gaf op na "
                         f"{CONFIG.BE_SL_MAX_ATTEMPTS} pogingen; lokale "
                         f"sl_price blijft ${format_price(p.coin, p.sl_price)} "
                         f"(let op: de OKX-SL kan inmiddels wel trailing zijn; "
                         f"de trailing-loop maakt dat recht)")
                p.be_sl_applied = True   # lokale fallback al toegepast
                p.be_sl_pending = False
                return

        new_sl, improved = compute_breakeven_sl(
            p.entry_price, p.sl_price, p.side, p.coin)
        if not improved or new_sl <= 0:
            # oude SL was al beter of gelijk aan break-even: niks doen
            p.be_sl_applied = True
            p.be_sl_price = p.sl_price
            p.be_sl_waiting = False
            p.be_sl_wait_reason = ""
            save_state(self)
            return

        # v180 GUARD 1: de SL mag NOOIT voorbij de TP komen. Als de
        # BE-vloer aan de verkeerde kant van de TP uitkomt (TP dichterbij
        # dan de vloer), vuurt de TP sowieso eerst: markeer de BE
        # definitief als overgeslagen i.p.v. eeuwig te retry-en.
        if p.side == "LONG" and new_sl >= p.tp_price:
            p.be_sl_applied = True
            p.be_sl_waiting = False
            p.be_sl_wait_reason = "vloer voorbij TP - TP vuurt eerst, BE overgeslagen"
            self.log(f"info {p.coin} LONG: BE-SL overgeslagen "
                     f"(vloer ${format_price(p.coin, new_sl)} >= TP "
                     f"${format_price(p.coin, p.tp_price)}; TP vuurt eerst)")
            save_state(self)
            return
        if p.side == "SHORT" and new_sl <= p.tp_price:
            p.be_sl_applied = True
            p.be_sl_waiting = False
            p.be_sl_wait_reason = "vloer voorbij TP - TP vuurt eerst, BE overgeslagen"
            self.log(f"info {p.coin} SHORT: BE-SL overgeslagen "
                     f"(vloer ${format_price(p.coin, new_sl)} <= TP "
                     f"${format_price(p.coin, p.tp_price)}; TP vuurt eerst)")
            save_state(self)
            return

        # v180 GUARD 2 ("wacht als de vloer aan de verkeerde kant van de
        # prijs ligt"): de SL moet aan de BESCHERMENDE kant van de
        # actuele prijs blijven, anders vuurt hij direct bij de volgende
        # check en verliest de positie zijn gegarandeerde min-winst.
        #   LONG : new_sl moet ONDER de prijs liggen
        #   SHORT: new_sl moet BOVEN de prijs liggen
        _eps = 0.0002  # minimale afstand t.o.v. de prijs (0,02%)
        if p.side == "LONG" and not (new_sl < price * (1.0 - _eps)):
            p.be_sl_waiting = True
            p.be_sl_wait_reason = (
                f"wacht: vloer ${format_price(p.coin, new_sl)} ligt boven/te dicht "
                f"bij prijs ${format_price(p.coin, price)} (TP1 te dichtbij); "
                f"BE zodra prijs boven de vloer komt")
            return  # wachten; volgende cycle opnieuw proberen
        if p.side == "SHORT" and not (new_sl > price * (1.0 + _eps)):
            p.be_sl_waiting = True
            p.be_sl_wait_reason = (
                f"wacht: vloer ${format_price(p.coin, new_sl)} ligt onder/te dicht "
                f"bij prijs ${format_price(p.coin, price)} (SHORT-crash-gevaar); "
                f"BE zodra prijs onder de vloer komt")
            return  # wachten; volgende cycle opnieuw proberen
        p.be_sl_waiting = False
        p.be_sl_wait_reason = ""

        if self.mode == "LIVE" and self.ex.apiKey:
            inst_id = self.ex.get_xperp_instid(p.coin)
            if inst_id and p.okx_algo_id:
                close_side = "sell" if p.side == "LONG" else "buy"
                res = self.ex.amend_algo(inst_id, p.okx_algo_id,
                                         new_sl=new_sl, close_side=close_side)
                if res.get("ok"):
                    p.be_sl_applied = True
                    p.be_sl_pending = False
                    p.be_sl_price = new_sl
                    p.sl_price = new_sl
                    p.be_sl_attempts = 0
                    self.log(f"BE-SL {p.coin} {p.side}: SL -> ${format_price(p.coin, new_sl)} "
                             f"(break-even + roundtrip-kosten + minimale winst; okx amend OK)")
                    save_state(self)
                else:
                    p.be_sl_pending = True
                    p.be_sl_attempts = getattr(p, "be_sl_attempts", 0) + 1
                    self.log(f"waarschuwing {p.coin}: BE-SL amend mislukt "
                             f"(poging {p.be_sl_attempts}/{CONFIG.BE_SL_MAX_ATTEMPTS}): "
                             f"{res.get('error')} - retry volgende cycle")
                return
            elif inst_id and not p.okx_algo_id:
                # geen algo-id bekend: probeer te vinden en dan te amend-en
                algo = self.ex.find_algo_for_inst(inst_id)
                if algo and algo.get("algoId"):
                    p.okx_algo_id = algo.get("algoId")
                    return  # amend in de volgende cyclus
                p.be_sl_pending = True
                p.be_sl_attempts = getattr(p, "be_sl_attempts", 0) + 1
                return

        # PAPER (of LIVE zonder exchange): direct lokaal bijwerken
        p.be_sl_applied = True
        p.be_sl_pending = False
        p.be_sl_price = new_sl
        p.sl_price = new_sl
        self.log(f"BE-SL {p.coin} {p.side}: SL -> ${format_price(p.coin, new_sl)} "
                 f"(break-even + roundtrip-kosten + minimale winst)")
        save_state(self)

    def _take_partial_locked(self, p, price, target, reason_tag):
        """v170/v173: reduce-only partial market order, met retry."""
        target = int(max(1, min(target, p.size)))
        if target <= 0:
            return False

        ok = False
        last_err = ""
        if self.mode == "LIVE" and self.ex.apiKey:
            inst_id = self.ex.get_xperp_instid(p.coin)
            close_side = "sell" if p.side == "LONG" else "buy"
            if inst_id:
                for attempt in range(3):
                    res = self.ex.create_market_order(
                        inst_id, close_side, target,
                        tdMode=p.margin_mode, posSide="net",
                        lever=p.leverage, reduce_only=True)
                    if res.get("ok"):
                        ok = True
                        break
                    last_err = str(res.get("error", ""))
                    time.sleep(0.4)
            if not ok:
                self.log(f"waarschuwing {p.coin}: partial {reason_tag} mislukt na 3x: {last_err}")
                return False

        contract_size = CONFIG.get_contract_size(p.coin)
        gross = compute_gross_pnl(p.coin, p.side, p.entry_price, price, target)
        fees = (p.entry_price * target * contract_size
                + price * target * contract_size) * CONFIG.FEE_RATE
        net = gross - fees

        p.partial_pnl_usdc += net
        p.partial_count += 1

        if self.mode == "PAPER":
            self.paper_balance += net
        else:
            self.live_balance += net
        self.realized_today += net

        p.size = max(0.0, p.size - target)
        self.log(f"{reason_tag} {p.coin} size={target} @ ${format_price(p.coin, price)} "
                 f"net=${net:.4f} rest={p.size}")

        if p.size <= 0:
            self.log(f"info {p.coin}: partial sloot positie volledig (size=0)")
            p.tp3_done = True
            self._close_position_locked(p, price, "TP3")
            return True

        save_state(self)
        return True

    def _close_position_locked(self, p, price, reason):
        # identiek aan v173; voeg tp_capped toe aan ClosedTrade
        if p not in self.positions:
            return

        raw_reason = reason
        if reason == "TP" and getattr(p, "partial_count", 0) > 0:
            reason = "TP3"
        if reason in ("TP", "TP3"):
            p.tp3_done = True

        contract_size = CONFIG.get_contract_size(p.coin)
        net_at_exit = getattr(p, "net_unrealized_pnl", 0.0)
        is_reduce_only = bool(getattr(p, "reduce_only", False))

        if self.mode == "LIVE" and self.ex.apiKey and reason != "RECONCILE_EXTERNAL":
            inst_id = self.ex.get_xperp_instid(p.coin)
            if inst_id:
                # v174-FIX: reden "TP"/"SL" betekent niet automatisch dat het
                # OKX-algo-orders de afsluiting uitvoerde (bot-side TP/SL en
                # TP-cap triggeren eerder). Eerst algo annuleren, daarna
                # controleren of de OKX-positie nog echt open is en zo nodig
                # sluiten. Anders blijft de positie op OKX staan, her-adopteert
                # de reconcile die elke cycle opnieuw (de TP-close-loop/dubbele
                # ADOPTED trades uit de v174-logs).
                if p.okx_algo_id:
                    cres = self.ex.cancel_algo(inst_id, algoId=p.okx_algo_id)
                    if not cres.get("ok"):
                        err = cres.get("error")
                        # v45a: 51400 = order al filled/canceled/bestaat niet:
                        # onschuldig, als info loggen in plaats van warning
                        already_done = False
                        try:
                            data = (err or {}).get("data") or []
                            already_done = any(
                                str(d.get("sCode")) == "51400" for d in data)
                        except Exception:
                            already_done = False
                        if already_done:
                            log.info(f"[cancel-algo] {p.coin}: algo was al "
                                     f"filled/canceled (OKX 51400), geen actie nodig")
                        else:
                            self.log(f"waarschuwing {p.coin}: cancel algo mislukt: {cres}")
                elif p.okx_algo_clord_id:
                    self.ex.cancel_algo(inst_id, algoClOrdId=p.okx_algo_clord_id)

                # Is er op OKX nog echt een open positie?
                okx_still_open = False
                try:
                    okx_still_open = self.ex.get_position_row(inst_id) is not None
                except Exception as e:
                    log.error(f"{p.coin}: check open OKX-positie fout: {e}")
                    # twijfelgeval: dichterbij sluiten is veiliger dan latere
                    # positie laten staan
                    okx_still_open = True

                if okx_still_open:
                    close_res = self.ex.close_position_market(
                        inst_id, posSide="net", mgnMode=p.margin_mode
                    )
                    if not close_res.get("ok"):
                        self.log(f"waarschuwing {p.coin}: close-position mislukt: "
                                 f"{close_res} - fallback reduce-only market order")
                        if p.side == "LONG":
                            self.ex.create_market_order(
                                inst_id, "sell", p.size,
                                tdMode=p.margin_mode, posSide="net",
                                lever=p.leverage, reduce_only=True)
                        else:
                            self.ex.create_market_order(
                                inst_id, "buy", p.size,
                                tdMode=p.margin_mode, posSide="net",
                                lever=p.leverage, reduce_only=True)

                close_side = "sell" if p.side == "LONG" else "buy"
                try:
                    time.sleep(0.4)
                    # v174-fix: alleen fills van na het sluitingsmoment (max
                    # 2 min oud) accepteren - geen stale fills meer als
                    # fictieve exittyprijs.
                    fill = self.ex.find_recent_fill(inst_id, side=close_side,
                                                    max_age_sec=120)
                    if fill and fill.get("fill_px", 0) > 0:
                        price = float(fill["fill_px"])
                        self.log(f"OKX exit-fill {p.coin}: {price}")
                    else:
                        self.log(f"info {p.coin}: geen verse OKX exit-fill -> "
                                 f"marktprijs ${format_price(p.coin, price)} gebruiken")
                except Exception as e:
                    log.debug(f"exit fill ophalen {p.coin}: {e}")

        if p.side == "LONG":
            pnl = (price - p.entry_price) * p.size * contract_size
        else:
            pnl = (p.entry_price - price) * p.size * contract_size

        exit_slip_actual = 0.0
        entry_slip_actual = 0.0
        try:
            exit_slip_actual = get_slippage(p.coin)
            entry_slip_actual = p.slippage_assumption_pct
        except Exception:
            pass

        total_slip_actual = entry_slip_actual + exit_slip_actual
        slip_assumption_roundtrip = 2 * p.slippage_assumption_pct
        slip_ratio = (total_slip_actual / slip_assumption_roundtrip) \
            if slip_assumption_roundtrip > 0 else 1.0

        slip = get_slippage(p.coin)
        notional = p.entry_price * p.size * contract_size
        fees = (notional * (self.cfg.FEE_RATE + slip)
                + price * p.size * contract_size * (self.cfg.FEE_RATE + slip))
        net = pnl - fees

        if self.mode == "PAPER":
            self.paper_balance += net
        else:
            self.live_balance += net
        self.realized_today += net

        fees_estimated = (notional * (self.cfg.FEE_RATE + p.slippage_assumption_pct)
                          + price * p.size * contract_size * (self.cfg.FEE_RATE + p.slippage_assumption_pct))

        closed = ClosedTrade(
            coin=p.coin, side=p.side, entry_price=p.entry_price,
            exit_price=price, size=p.size, entry_time=p.entry_time,
            exit_time=ams_now(), realized_pnl=net,
            fees=fees, exit_reason=reason, sl_source=p.sl_source, rr=p.rr,
            leverage=p.leverage, margin_mode=p.margin_mode,
            risk_usdc_at_entry=p.risk_usdc_at_entry,
            risk_pct_at_entry=p.risk_pct_at_entry,
            sl_distance_pct_at_entry=p.sl_distance_pct_at_entry,
            slippage_assumption_pct=p.slippage_assumption_pct,
            entry_slippage_actual_pct=entry_slip_actual,
            exit_slippage_actual_pct=exit_slip_actual,
            total_slippage_actual_pct=total_slip_actual,
            slippage_ratio=slip_ratio,
            fees_estimated_usdc=fees_estimated,
            entry_reason=p.entry_reason,
            flip_age_at_entry=p.flip_age_at_entry,
            net_unrealized_at_exit=net_at_exit,
            reduce_only_close=is_reduce_only,
            fictive_sl_at_entry=getattr(p, "fictive_sl_at_entry", 0.0),
            entry_ref_at_setup=getattr(p, "entry_ref_at_setup", 0.0),
            triangle_bar_offset=getattr(p, "triangle_bar_offset", 0),
            tp_capped=getattr(p, "tp_capped", False),           # v174
        )
        self.closed_trades.append(closed)
        self.positions.remove(p)
        self._last_close_ts[p.coin] = time.time()

        risk_txt = ""
        if p.risk_pct_at_entry > 0:
            risk_txt = f" | netto-risk {p.risk_pct_at_entry*100:.2f}%"

        slip_diag = ""
        if slip_assumption_roundtrip > 0:
            slip_diag = f" | slip: aanname {slip_assumption_roundtrip*100:.3f}% " \
                        f"werkelijk {total_slip_actual*100:.3f}% " \
                        f"(ratio {slip_ratio:.2f}x)"

        adopted_txt = " | ADOPTED" if getattr(p, "adopted_from_okx", False) else ""
        ro_txt = " | REDUCE-ONLY" if is_reduce_only else ""
        cd_txt = f" | cooldown {self.cfg.COOLDOWN_SEC}s" if self.cfg.COOLDOWN_SEC > 0 else ""
        cap_txt = f" | TP-CAPPED ({getattr(p, 'tp_cap_reason', '')})" if getattr(p, "tp_capped", False) else ""

        self.log(f"{reason} CLOSE {p.coin} @ ${format_price(p.coin, price)} | "
                 f"PnL=${net:.4f}{risk_txt}{slip_diag}{adopted_txt}{ro_txt}{cd_txt}{cap_txt}")

        if slip_assumption_roundtrip > 0 and slip_ratio > 1.3:
            self.log(f"waarschuwing {p.coin}: werkelijke slippage {slip_ratio:.2f}x hoger "
                     f"dan aanname")

        if self.mode == "LIVE" and self.ex.apiKey:
            self._refresh_balance(force=True)

        CHART_RENDERER.invalidate(p.coin)
        save_state(self)

    def _close_position(self, p, price, reason):
        with self.lock:
            self._close_position_locked(p, price, reason)

    def close_all(self):
        with self.lock:
            for p in list(self.positions):
                self._close_position_locked(p, p.current_price or p.entry_price, "MANUAL")

    def close_coin(self, coin):
        with self.lock:
            p = self.get_position(coin)
            if p is None:
                return False
            self._close_position_locked(p, p.current_price or p.entry_price, "MANUAL")
            return True

    def set_mode(self, mode: str):
        mode = mode.upper()
        if mode not in ("PAPER", "LIVE"):
            return self.mode
        if mode == self.mode:
            return self.mode

        with self.lock:
            if self.positions:
                n = len(self.positions)
                self.log(f"Mode switch naar {mode}: {n} open positie(s) worden gesloten")
                for p in list(self.positions):
                    try:
                        price = p.current_price or p.entry_price
                        self._close_position_locked(p, price, f"MODE_SWITCH_{mode}")
                    except Exception as e:
                        self.log(f"Fout bij sluiten {p.coin}: {e}")

            old = self.mode
            self.mode = mode

            if mode == "LIVE":
                self._refresh_balance(force=True)
                self.log(f"Mode: {old} -> LIVE | OKX USD saldo: ${self.live_balance:.2f}")
            else:
                self.log(f"Mode: {old} -> PAPER | paper balans: ${self.paper_balance:.2f}")

            self._reset_daily_stop()

            save_state(self)
            return self.mode

    def toggle_auto(self):
        with self.lock:
            self.auto_trade = not self.auto_trade
        save_state(self)
        return self.auto_trade

    def set_leverage(self, coin, lev):
        lev = CONFIG.set_leverage(coin, lev)
        self.log(f"leverage {coin} -> {lev}x")
        if self.mode == "LIVE" and self.ex.apiKey and lev > 1:
            inst_id = self.ex.get_xperp_instid(coin)
            if inst_id:
                res = self.ex.set_leverage(inst_id, lev, CONFIG.MARGIN_MODE, posSide="net")
                if not res.get("ok"):
                    self.log(f"OKX set-leverage mislukt voor {coin}: {res}")
                else:
                    self.log(f"OKX set-leverage OK voor {coin} ({lev}x {CONFIG.MARGIN_MODE})")
                    with self.lock:
                        self._leverage_synced[coin] = lev
        save_state(self)
        return lev

    def update_position_sl_tp(self, coin, sl, tp):
        with self.lock:
            p = self.get_position(coin)
            if p is None:
                return False
            changed = False
            if sl is not None and sl > 0:
                p.sl_price = quantize_price(coin, float(sl)); changed = True
            if tp is not None and tp > 0:
                p.tp_price = quantize_price(coin, float(tp)); changed = True
            if changed:
                self.log(f"SL/TP {coin} -> SL ${format_price(coin, p.sl_price)} "
                         f"TP ${format_price(coin, p.tp_price)}")
                if p.leverage > 1:
                    liq = compute_liq_price(p.entry_price, p.sl_price, p.side, p.leverage)
                    p.liq_price = float(liq) if liq else 0.0

                if (self.mode == "LIVE" and self.ex.apiKey and p.okx_algo_id):
                    inst_id = self.ex.get_xperp_instid(coin)
                    if inst_id:
                        close_side = "sell" if p.side == "LONG" else "buy"
                        res = self.ex.amend_algo(
                            inst_id, p.okx_algo_id,
                            new_tp=p.tp_price if tp is not None else None,
                            new_sl=p.sl_price if sl is not None else None,
                            close_side=close_side,
                        )
                        if not res.get("ok") and res.get("error") == "amend_skipped_wrong_side":
                            self.log(f"SL/TP {coin} NIET gezet: prijs aan verkeerde "
                                     f"kant van de actuele last price ({res.get('last')})")
                        elif not res.get("ok"):
                            self.log(f"OKX amend_algo (SL/TP) niet toegepast: {res}")
                CHART_RENDERER.invalidate(coin)
                save_state(self)
            return changed

    def update_position_price(self, coin, entry):
        with self.lock:
            p = self.get_position(coin)
            if p is None or entry is None or entry <= 0:
                return False
            p.entry_price = float(entry)
            if p.leverage > 1:
                liq = compute_liq_price(p.entry_price, p.sl_price, p.side, p.leverage)
                p.liq_price = float(liq) if liq else 0.0
            CHART_RENDERER.invalidate(coin)
            save_state(self)
            return True

    def manual_open(self, coin, direction, leverage_override=None):
        with self.lock:
            if self._has_position(coin):
                return
            if (self.mode == "LIVE" and direction == "SHORT"
                    and not self.cfg.ALLOW_LIVE_SHORT):
                self.log(f"LIVE short uitgeschakeld voor {coin}")
                return

        df_1h, _ = fetch_df_cached_multi(self.ex, coin, self.cfg.TF, self.cfg.FETCH_LIMIT)
        if df_1h is None or len(df_1h) < CONFIG.CHART_MIN_RENDER_ROWS:
            return
        price = self._current_price(coin, df_1h)
        if price is None:
            return
        atr_s = atr_wilder(df_1h["high"], df_1h["low"], df_1h["close"], self.cfg.MSTT_ATR_LENGTH)
        atr_val = safe_float(atr_s.iloc[-1])
        zone = None

        try:
            _m_manual = compute_mstt(df_1h.iloc[:-1], CONFIG)
            gf_val = safe_float(_m_manual["bos_line_series"].iloc[-1])
        except Exception:
            gf_val = 0.0

        _, trend = parabolic_sar(df_1h["high"], df_1h["low"],
                                 self.cfg.PSAR_AF, self.cfg.PSAR_MAX)
        idx = find_psar_flip_start(trend, direction, self.cfg.PSAR_FLIP_LOOKBACK)
        flip_age = (len(trend) - 1 - idx) if idx is not None else None

        self._open_position(coin, price, direction, zone,
                            gf_line=gf_val,
                            atr_value=atr_val,
                            leverage_override=leverage_override,
                            force=True,
                            entry_reason="MANUAL",
                            flip_age=flip_age)

    # v189 FIX: def-header was eerder weggevallen; hierdoor bestond
    # get_chart_image niet terwijl prefetch/warmup/dashboard hem aanroepen
    # (AttributeError in _prefetch_coin en _chart_refresh_loop).
    def get_chart_image(self, coin, force_refresh=False):
        with self._df_cache_lock:
            df = self._df_cache.get(coin)
            analysis = self._analysis_cache.get(coin)

        if df is None or len(df) < CONFIG.CHART_MIN_RENDER_ROWS:
            try:
                df_new, sym = fetch_df_cached_multi(
                    self.ex, coin, self.cfg.TF, self.cfg.FETCH_LIMIT)
                if df_new is not None and len(df_new) >= CONFIG.CHART_MIN_RENDER_ROWS:
                    with self._df_cache_lock:
                        self._df_cache[coin] = df_new
                        if sym:
                            self._df_symbol_used[coin] = sym
                    df = df_new
                    if analysis is None:
                        try:
                            analysis = analyse_entry_mstt(
                                df,
                    htf=fetch_mstt_htf(self.ex, coin),
                                coin=coin,                       # v174
                            )
                            with self._df_cache_lock:
                                self._analysis_cache[coin] = analysis
                        except Exception:
                            pass
            except Exception as e:
                log.error(f"chart fetch {coin}: {e}")

        if force_refresh:
            CHART_RENDERER.invalidate(coin)

        pos = self.get_position(coin)
        status_reason = ""
        if df is None or len(df) < CONFIG.CHART_MIN_RENDER_ROWS:
            status_reason = "geen marktdata"
        elif analysis is None or not analysis.get("ok"):
            status_reason = "analyse niet beschikbaar"

        return CHART_RENDERER.get_png_base64(coin, df, analysis, pos,
                                              status_reason=status_reason)

    def get_chart_image_safe(self, coin) -> str:
        try:
            b = self.get_chart_image(coin)
            if b and b.startswith("data:image/png;base64,") and len(b) > 500:
                return b
            return CHART_RENDERER._render_minimal(coin)
        except Exception as e:
            log.error(f"chart safe {coin}: {e}")
            try:
                return CHART_RENDERER._render_minimal(coin)
            except Exception:
                return CHART_RENDERER.get_last_good(coin) or ""

    def get_status(self):
        with self.lock:
            total_pnl = sum(t.realized_pnl for t in self.closed_trades)
            total_fees = sum(t.fees for t in self.closed_trades)
            wins = sum(1 for t in self.closed_trades if t.realized_pnl > 0)
            win_rate = (wins / len(self.closed_trades) * 100) if self.closed_trades else 0
            ws_info = self.ticker.get_ws_info()

            slip_ratios = [t.slippage_ratio for t in self.closed_trades
                           if t.slippage_ratio > 0]
            avg_slip_ratio = (sum(slip_ratios) / len(slip_ratios)) if slip_ratios else 0.0

            partial_takes = sum(1 for t in self.closed_trades
                                if getattr(t, "partial_take", False))
            reduce_only_closes = sum(1 for t in self.closed_trades
                                     if getattr(t, "reduce_only_close", False))
            tp_capped_closes = sum(1 for t in self.closed_trades
                                   if getattr(t, "tp_capped", False))

            positions_snapshot = [asdict(p) for p in self.positions]
            closed_snapshot = [asdict(t) for t in self.closed_trades]
            logs_snapshot = list(self.log_lines[-80:])
            lev_snapshot = dict(CONFIG.LEVERAGE_PER_COIN)
            reconcile = dict(self.reconcile_report)

        return {
            "running": self.running,
            "mode": self.mode,
            "paper_mode": self.mode == "PAPER",
            "auto_trade": self.auto_trade,
            "balance": self.balance,
            "paper_balance": self.paper_balance,
            "live_balance": self.live_balance,
            "live_balance_details": dict(self.live_balance_details),
            "live_balance_last_error": self.live_balance_last_error,
            "balance_last_refresh": self._balance_last_refresh,
            "balance_age_sec": max(0.0, time.time() - self._balance_last_refresh)
                               if self._balance_last_refresh else -1,
            "equity": self.get_equity(),
            # v189 PAPER-FIX: gescheiden Paper- en Live-equity in het dashboard
            "paper_balance": self.paper_balance,
            "live_balance": self.live_balance,
            "paper_equity": self.paper_balance,
            "live_equity": self.get_equity() if self.mode == "LIVE" else self.live_balance,
            "day_start_equity": self.day_start_equity,
            "realized_today": self.realized_today,
            "halted_for_day": self.halted_for_day,
            "max_daily_loss_pct": self.cfg.MAX_DAILY_LOSS_PCT,
            "ws_info": ws_info,
            "positions": positions_snapshot,
            "closed_trades": closed_snapshot,
            "stats": {
                "total_trades": len(self.closed_trades),
                "win_rate": win_rate,
                "net_pnl": total_pnl,
                "total_fees": total_fees,
                "open_positions": len(self.positions),
                "avg_slippage_ratio": avg_slip_ratio,
                "partial_takes": partial_takes,
                "reduce_only_closes": reduce_only_closes,
                "tp_capped_closes": tp_capped_closes,          # v174
            },
            "last_tick": self.last_tick_status,
            "logs": logs_snapshot,
            "leverage_per_coin": lev_snapshot,
            "margin_max": CONFIG.MARGIN_LEVERAGE_MAX,
            "dyn_slippage_snapshot": DYN_SLIPPAGE.snapshot(),
            "last_order_error": self.last_order_error,
            "xperp_instruments": self.ex._xperp_instruments,
            "contract_sizes": dict(self.ex._contract_sizes),
            "ws_symbols": self._ws_symbols,
            "api_keys_valid": API_KEYS_VALID,
            "active_rest_base": self.ex._get_base(),
            "reconcile_report": reconcile,
            "entry_config": {
                "exchange": f"OKX X-Perps - regio {OKX_REGION}",
                "timezone": "Europe/Amsterdam",
                "quote": self.cfg.QUOTE,
                "mode": "X-PERPS (FUTURES) - MSTT op 5m (HTF 1H) - max 10x",
                "timeframe": self.cfg.TF,
                "paper_start_usdc": self.cfg.PAPER_START_USDC,
                "allow_live_short": self.cfg.ALLOW_LIVE_SHORT,
                "allow_live_margin": self.cfg.ALLOW_LIVE_MARGIN,
                "margin_mode": self.cfg.MARGIN_MODE,
                "margin_max": CONFIG.MARGIN_LEVERAGE_MAX,
                "gf_length": self.cfg.GF_LENGTH,
                "gf_poles": self.cfg.GF_POLES,
                "gf_std_length": self.cfg.GF_STD_LENGTH,
                "gf_std_dev": self.cfg.GF_STD_DEV,
                "gf_signal_lookback": self.cfg.GF_SIGNAL_LOOKBACK,
                "gf_setup_max_age_bars": self.cfg.MSTT_SETUP_MAX_AGE_BARS,
                "entry_bar_min": self.cfg.ENTRY_BAR_MIN,
                "entry_bar_max": self.cfg.ENTRY_BAR_MAX,
                "gf_touch_exit_only": self.cfg.GF_TOUCH_EXIT_ONLY,
                "cooldown_sec": self.cfg.COOLDOWN_SEC,
                "rsi_period": self.cfg.RSI_PERIOD,
                "rsi_middle": self.cfg.RSI_MIDDLE,
                "macd_fast": self.cfg.MACD_HTF_FAST,
                "macd_slow": self.cfg.MACD_HTF_SLOW,
                "macd_sig": self.cfg.MACD_HTF_SIG,
                "fee_rate": self.cfg.FEE_RATE,
                "min_net_profit_pct": self.cfg.MIN_NET_PROFIT_PCT,
                "profit_margin_pct": self.cfg.PROFIT_MARGIN_PCT,
                "risk_reward": self.cfg.RISK_REWARD,
                "risk_per_trade_pct": self.cfg.RISK_PER_TRADE_PCT,
                "risk_per_trade_pct_per_coin": dict(self.cfg.RISK_PER_TRADE_PCT_PER_COIN),
                "partial_tp_enabled": self.cfg.PARTIAL_TP_ENABLED,
                "partial_tp_fraction_1": self.cfg.PARTIAL_TP_FRACTION_1,
                "partial_tp_fraction_2": self.cfg.PARTIAL_TP_FRACTION_2,
                "partial_tp_summary": self.cfg.partial_tp_summary(),
                "max_positions": self.cfg.MAX_POSITIONS,
                "daily_stop_loss_pct": self.cfg.MAX_DAILY_LOSS_PCT,
                "reset_daily_stop_on_start": self.cfg.RESET_DAILY_STOP_ON_START,
                "only_one_direction": self.cfg.ONLY_ONE_DIRECTION_AT_A_TIME,
                "correlation_max_same_direction": self.cfg.CORRELATION_MAX_SAME_DIRECTION,
                "entry_timing": "LONG: BOS-candle close door BOS-lijn, LTF-trend bull, HTF-dir bull, HTF-RSI>40, LTF-RSI>60, bullish candle | SHORT: gespiegeld (HTF-RSI<40)",
                "sl_mode": "SL = MSTT indicator (SL ATR Multi x ATR(14)) | na TP1 eenmalig SL -> entry (break-even) | daarna niet getraild",
                "be_sl_after_tp1_enabled": self.cfg.BE_SL_AFTER_TP1_ENABLED,
                "be_sl_min_profit_guaranteed_pct": (self.cfg.MIN_NET_PROFIT_PCT
                                                     + self.cfg.PROFIT_MARGIN_PCT),
                "tp_mode": "MSTT-doelen: TP1=4xATR (33%), TP2=8xATR (33%), TP3=12xATR (rest); DEFAULT-modus (Golden Rule conflict): alleen kleine default-doelen",
                "entry_mode": "Market Structure Target Tracker (MarkitTick): BOS-break op candle-close, Swing Length 5, Auto-Invalidate aan",
                "setup_consumed_mode": "Auto-Invalidate: setup vervalt bij close terug door de BOS-lijn",
                "dashboard_port": self.cfg.DASHBOARD_PORT,
                "api_key_present": bool(self.ex.apiKey),
                "api_keys_valid": API_KEYS_VALID,
                "reduce_only_close": True,
                "gf_sl_buffer_pct": self.cfg.GF_SL_BUFFER_PCT,
                "mstt_swing_length": self.cfg.MSTT_SWING_LENGTH,
                "mstt_atr_length": self.cfg.MSTT_ATR_LENGTH,
                "mstt_sl_atr_mult": self.cfg.MSTT_SL_ATR_MULT,
                "mstt_tp1_atr_mult": self.cfg.MSTT_TP1_ATR_MULT,
                "mstt_tp2_atr_mult": self.cfg.MSTT_TP2_ATR_MULT,
                "mstt_tp3_atr_mult": self.cfg.MSTT_TP3_ATR_MULT,
                "mstt_default_sl_atr_mult": self.cfg.MSTT_DEFAULT_SL_ATR_MULT,
                "mstt_default_tp1_atr_mult": self.cfg.MSTT_DEFAULT_TP1_ATR_MULT,
                "mstt_htf_tf": self.cfg.MSTT_HTF_TF,
                "mstt_htf_rsi_period": self.cfg.MSTT_HTF_RSI_PERIOD,
                "mstt_htf_rsi_buy_min": self.cfg.MSTT_HTF_RSI_BUY_MIN,
                "mstt_htf_rsi_sell_max": self.cfg.MSTT_HTF_RSI_SELL_MAX,
                "mstt_ltf_rsi_period": self.cfg.MSTT_LTF_RSI_PERIOD,
                "mstt_ltf_rsi_buy_min": self.cfg.MSTT_LTF_RSI_BUY_MIN,
                "mstt_ltf_rsi_sell_max": self.cfg.MSTT_LTF_RSI_SELL_MAX,
                "mstt_auto_invalidate": self.cfg.MSTT_AUTO_INVALIDATE,
                "signature_version": "v187-mstt48-market-structure-target-tracker",
            },
        }


# =====================================================================
# DASHBOARD (met TP-cap kolom)
# =====================================================================
def create_dashboard(bot):
    app = dash.Dash(
        __name__,
        suppress_callback_exceptions=True,
        external_stylesheets=["https://codepen.io/chriddyp/pen/bWLwgP.css"],
    )
    app.logger.setLevel(logging.ERROR)
    app.server.logger.setLevel(logging.ERROR)

    def btn(label, color, id_):
        return html.Button(label, id=id_, n_clicks=0,
                           style={"backgroundColor": color, "color": "white",
                                  "padding": "6px 14px", "margin": "2px",
                                  "border": "none", "borderRadius": "4px",
                                  "cursor": "pointer", "fontWeight": "bold"})

    def coin_card(coin, idx):
        bg = "#1a2a1a" if idx % 2 == 0 else "#1a1a2e"
        return html.Div(
            [
                html.Div(
                    [
                        html.Span(coin, style={"color": "#00ff88", "fontWeight": "bold",
                                                "fontSize": "15px", "marginRight": "8px"}),
                        html.Span(id=f"card_{coin}_side", style={"fontSize": "11px",
                                                                    "fontWeight": "bold",
                                                                    "marginRight": "8px"}),
                        html.Span(id=f"card_{coin}_price", style={"fontSize": "12px",
                                                                    "color": "#88ddff"}),
                    ],
                    style={"marginBottom": "4px"},
                ),
                html.Div(
                    [
                        html.Label(f"{coin} leverage:", style={"color": "#ffaa44",
                                                                "fontSize": "11px",
                                                                "fontWeight": "bold",
                                                                "marginRight": "6px"}),
                        dcc.Slider(
                            id=f"lev_{coin}",
                            min=1, max=CONFIG.MARGIN_LEVERAGE_MAX, step=1,
                            value=CONFIG.get_leverage(coin),
                            marks={i: str(i) for i in range(1, CONFIG.MARGIN_LEVERAGE_MAX + 1)},
                            tooltip={"placement": "bottom", "always_visible": True},
                            updatemode="drag",
                        ),
                    ],
                    style={"padding": "4px 2px", "marginBottom": "4px",
                           "backgroundColor": "#0a0a0a", "borderRadius": "3px"},
                ),
                html.Div(id=f"card_{coin}_body",
                         style={"fontSize": "10px", "minHeight": "60px"}),
                html.Div(id=f"card_{coin}_diag",
                         style={"fontSize": "10px", "minHeight": "40px",
                                "backgroundColor": "#0a0a0a",
                                "padding": "4px", "borderRadius": "3px",
                                "marginTop": "4px"}),
                html.Div(
                    ([
                        dcc.Checklist(
                            id=f"pin_{coin}",
                            options=[{"label": " 📌 vastzetten (zoom bewaren)", "value": "pin"}],
                            value=[],
                            style={"color": "#00ffff", "fontSize": "10px",
                                   "marginBottom": "2px"},
                            labelStyle={"display": "inline-block"},
                        ),
                        dcc.Graph(
                            id=f"chart_{coin}",
                            style={"width": "100%", "height": "660px"},
                            config={
                                "scrollZoom": True,
                                "displayModeBar": True,
                                "doubleClick": "reset",
                                "displaylogo": False,
                                "modeBarButtonsToRemove": ["lasso2d", "toggleSpikelines"],
                                "toImageButtonOptions": {"format": "png", "scale": 1.5},
                            },
                        ),
                        dcc.Store(id=f"zoom_{coin}"),
                    ]) if HAS_PLOTLY else (
                        html.Img(id=f"chart_{coin}",
                                 src=CHART_RENDERER._render_minimal(coin),
                                 style={"width": "100%", "maxWidth": "720px",
                                        "marginTop": "6px", "borderRadius": "4px",
                                        "border": "1px solid #333",
                                        "backgroundColor": "#000"}),
                    ),
                    style={"textAlign": "center"},
                ),
                html.Div(
                    [
                        html.Label("SL:", style={"color": "white", "fontSize": "10px", "marginRight": "2px"}),
                        dcc.Input(id=f"inp_{coin}_sl", type="number", value=None, placeholder="SL",
                                  style={"width": "70px", "fontSize": "10px", "marginRight": "4px"}),
                        html.Label("TP:", style={"color": "white", "fontSize": "10px", "marginRight": "2px"}),
                        dcc.Input(id=f"inp_{coin}_tp", type="number", value=None, placeholder="TP",
                                  style={"width": "70px", "fontSize": "10px", "marginRight": "4px"}),
                        html.Label("Entry:", style={"color": "white", "fontSize": "10px", "marginRight": "2px"}),
                        dcc.Input(id=f"inp_{coin}_entry", type="number", value=None, placeholder="Entry",
                                  style={"width": "70px", "fontSize": "10px", "marginRight": "4px"}),
                    ],
                    style={"marginTop": "4px"},
                ),
                html.Div(
                    [
                        html.Button("Save SL/TP", id=f"btn_{coin}_save", n_clicks=0,
                                    style={"backgroundColor": "#3498db", "color": "white",
                                           "padding": "2px 8px", "fontSize": "10px",
                                           "border": "none", "borderRadius": "3px",
                                           "cursor": "pointer", "fontWeight": "bold",
                                           "marginRight": "4px"}),
                        html.Button("Long", id=f"btn_{coin}_long", n_clicks=0,
                                    style={"backgroundColor": "#27ae60", "color": "white",
                                           "padding": "2px 8px", "fontSize": "10px",
                                           "border": "none", "borderRadius": "3px",
                                           "cursor": "pointer", "fontWeight": "bold",
                                           "marginRight": "4px"}),
                        html.Button("Short", id=f"btn_{coin}_short", n_clicks=0,
                                    style={"backgroundColor": "#c0392b", "color": "white",
                                           "padding": "2px 8px", "fontSize": "10px",
                                           "border": "none", "borderRadius": "3px",
                                           "cursor": "pointer", "fontWeight": "bold",
                                           "marginRight": "4px"}),
                        html.Button("Close", id=f"btn_{coin}_close", n_clicks=0,
                                    style={"backgroundColor": "#7f8c8d", "color": "white",
                                           "padding": "2px 8px", "fontSize": "10px",
                                           "border": "none", "borderRadius": "3px",
                                           "cursor": "pointer", "fontWeight": "bold"}),
                    ],
                    style={"marginTop": "4px"},
                ),
                html.Div(id=f"msg_{coin}",
                         style={"fontSize": "10px", "color": "#88ff88",
                                "marginTop": "2px", "minHeight": "12px"}),
            ],
            style={"backgroundColor": bg, "padding": "8px", "borderRadius": "6px",
                   "display": "inline-block", "margin": "4px",
                   "minWidth": "500px", "maxWidth": "760px", "verticalAlign": "top",
                   "border": "1px solid #333"},
        )

    app.layout = html.Div(
        [
            html.H1(
                "MSTT48 - Market Structure Target Tracker Bot - OKX X-PERPS - 5m - TP1/2/3-ladder + BE-SL",
                style={"color": "#00ff88", "textAlign": "center",
                       "fontSize": "14px", "marginBottom": "8px"},
            ),
            html.Div(id="api_status_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="reconcile_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="usdc_balance_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="order_error_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="xperp_info_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="ws_status_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="fee_status_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="dyn_slip_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="gf_signal_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="partial_tp_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="margin_status_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="risk_status_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="sl_status_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(id="mode_bar", style={"textAlign": "center", "marginBottom": "8px"}),
            html.Div(
                [
                    btn("PAPER MODE", "#9b59b6", "btn_paper"),
                    btn("LIVE MODE", "#e67e22", "btn_live"),
                ],
                style={"textAlign": "center", "marginBottom": "6px"},
            ),
            html.Div(
                [
                    btn("Start", "#2ecc71", "btn_start"),
                    btn("Stop", "#e74c3c", "btn_stop"),
                    btn("Toggle Auto", "#f39c12", "btn_auto"),
                    btn("Close All", "#7f8c8d", "btn_close"),
                ],
                style={"textAlign": "center"},
            ),
            html.Div(id="stats_bar", style={"backgroundColor": "#1a1a2e", "padding": "10px",
                                             "borderRadius": "6px", "margin": "10px auto",
                                             "maxWidth": "1800px", "textAlign": "center",
                                             "fontSize": "13px"}),
            html.Div(
                [coin_card(c, i) for i, c in enumerate(CONFIG.BASE_COINS)],
                style={"textAlign": "center", "maxWidth": "1800px", "margin": "0 auto"},
            ),
            html.Hr(),
            html.H3("Open Positions",
                    style={"color": "white", "textAlign": "center", "fontSize": "14px"}),
            dash_table.DataTable(
                id="tbl_pos",
                columns=[
                    {"name": "Coin", "id": "coin"},
                    {"name": "Side", "id": "side"},
                    {"name": "Lev", "id": "lev"},
                    {"name": "Entry", "id": "entry"},
                    {"name": "Entry-tijd", "id": "entry_time"},
                    {"name": "Current", "id": "current"},
                    {"name": "Size", "id": "size"},
                    {"name": "SL", "id": "sl"},
                    {"name": "SL-bron", "id": "gftrail"},
                    {"name": "FICTIVE", "id": "fictive"},
                    {"name": "TP (vast)", "id": "tp"},
                    {"name": "Driehoek", "id": "tri"},
                    {"name": "RR", "id": "rr"},
                    {"name": "uPnL", "id": "upnl"},
                    {"name": "Netto-PnL", "id": "netpnl"},
                    {"name": "Partials", "id": "partials"},
                    {"name": "Partial-PnL", "id": "partialpnl"},
                    {"name": "ReduceOnly", "id": "reduceonly"},
                    {"name": "Reason", "id": "reason"},
                ],
                style_cell={"backgroundColor": "#111", "color": "white", "fontSize": "11px",
                            "textAlign": "center", "padding": "4px"},
                style_header={"backgroundColor": "#333", "color": "white",
                              "fontWeight": "bold", "fontSize": "11px"},
                style_table={"overflowX": "auto"},
                page_size=10,
            ),
            html.H3("Closed Trades",
                    style={"color": "white", "textAlign": "center",
                           "fontSize": "14px", "marginTop": "12px"}),
            dash_table.DataTable(
                id="tbl_closed",
                columns=[
                    {"name": "Coin", "id": "coin"},
                    {"name": "Side", "id": "side"},
                    {"name": "Entry", "id": "entry"},
                    {"name": "Exit", "id": "exit"},
                    {"name": "PnL", "id": "pnl"},
                    {"name": "Fees", "id": "fees"},
                    {"name": "Reason", "id": "reason"},
                    {"name": "ReduceOnly", "id": "reduceonly"},
                    {"name": "Entry-reason", "id": "entryreason"},
                    {"name": "Driehoek", "id": "tri"},
                    {"name": "RR", "id": "rr"},
                    {"name": "Slip-ratio", "id": "slipratio"},
                ],
                style_cell={"backgroundColor": "#111", "color": "white", "fontSize": "11px",
                            "textAlign": "center", "padding": "4px"},
                style_header={"backgroundColor": "#333", "color": "white",
                              "fontWeight": "bold", "fontSize": "11px"},
                page_size=15,
            ),
            html.H3("Log", style={"color": "white", "textAlign": "center",
                                   "fontSize": "14px", "marginTop": "12px"}),
            html.Pre(id="log_box", style={"backgroundColor": "#0a0a1a", "color": "#88ff88",
                                           "padding": "10px", "fontSize": "11px",
                                           "maxHeight": "280px", "overflowY": "auto",
                                           "borderRadius": "6px", "maxWidth": "1800px",
                                           "margin": "0 auto"}),
            dcc.Interval(id="tick", interval=CONFIG.DASHBOARD_REFRESH_MS, n_intervals=0),
        ],
        style={"backgroundColor": "#0a0a1a", "color": "white",
               "padding": "12px", "minHeight": "100vh"},
    )

    @app.callback(Output("api_status_bar", "children"), Input("tick", "n_intervals"))
    def update_api_status(_):
        st = bot.get_status()
        ec = st.get("entry_config", {})
        valid = ec.get("api_keys_valid", False)
        active_base = st.get("active_rest_base", "")
        fb_base = CONFIG.OKX_REST_FALLBACK

        if valid:
            color = "#00ff88"; bg = "#0a2a1a"; border = "#22ff66"; icon = "OK"
        else:
            color = "#ff4444"; bg = "#2a0000"; border = "#ff4444"; icon = "MIST"

        return html.Div(
            [
                html.Span("API KEYS: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span(icon, style={"color": color, "fontWeight": "bold", "fontSize": "14px", "marginRight": "14px"}),
                html.Span(f"primary: {active_base}  ", style={"color": "#88ff88", "fontSize": "11px", "fontFamily": "monospace"}),
                html.Span(f"fallback: {fb_base}", style={"color": "#ffaa44", "fontSize": "11px", "fontFamily": "monospace"}),
                html.Span(f"  | regio {OKX_REGION} | simulated={OKX_SIMULATED}", style={"color": "#aaa", "fontSize": "11px"}),
                html.Span(f"  | TF={ec.get('timeframe', '1H')}", style={"color": "#00ffff", "fontSize": "11px", "fontWeight": "bold"}),
                html.Span("  | ENTRY=bar 0 (driehoek-candle zelf) + MACD/RSI", style={"color": "#ff66ff", "fontSize": "11px", "fontWeight": "bold"}),
                html.Span(f"  | RR=1:{ec.get('risk_reward', 1.5)}", style={"color": "#ffdd00", "fontSize": "11px", "fontWeight": "bold"}),
                html.Span(f"  | MPL-LOCK=AAN", style={"color": "#ff66ff", "fontSize": "11px", "fontWeight": "bold"}),
                html.Span(f"  | ENTRY-BAR: {ec.get('entry_bar_min')}..{ec.get('entry_bar_max')}",
                          style={"color": "#00ffff", "fontSize": "11px", "fontWeight": "bold"}),
            ],
            style={"backgroundColor": bg, "padding": "6px", "borderRadius": "6px", "border": f"1px solid {border}", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("reconcile_bar", "children"), Input("tick", "n_intervals"))
    def update_reconcile(_):
        st = bot.get_status()
        rep = st.get("reconcile_report", {}) or {}
        if not rep:
            return html.Div(
                html.Span("Reconciliation: niet uitgevoerd", style={"color": "#888", "fontSize": "12px"}),
                style={"backgroundColor": "#1a1a1a", "padding": "6px", "borderRadius": "6px", "border": "1px solid #444", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
            )
        local = rep.get("local_before", []); okx = rep.get("okx", [])
        removed = rep.get("removed_external", []); orphans = rep.get("orphans_closed", [])
        adopted = rep.get("adopted", []); synced = rep.get("synced", [])
        dangling = rep.get("dangling_algo_cancelled", []); err = rep.get("error", "")
        color = "#00ff88" if not removed and not orphans and not err else "#ffaa44"
        if adopted: color = "#00ffff"
        if err: color = "#ff4444"
        return html.Div(
            [
                html.Span("RECONCILE: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span(f"lokaal={local or 'geen'} | OKX={okx or 'geen'} | ", style={"color": "#88ff88", "fontSize": "11px", "fontFamily": "monospace"}),
                html.Span(f"extern-gesloten={removed or 'geen'} | ", style={"color": "#ffaa44", "fontSize": "11px", "fontFamily": "monospace"}),
                html.Span(f"orphans-gesloten={orphans or 'geen'} | ", style={"color": "#ff6666", "fontSize": "11px", "fontFamily": "monospace"}),
                html.Span(f"GEADOPTEERD={adopted or 'geen'} | ", style={"color": "#00ffff", "fontSize": "11px", "fontFamily": "monospace", "fontWeight": "bold"}),
                html.Span(f"gesynct={synced or 'geen'} | ", style={"color": "#88ff88", "fontSize": "11px", "fontFamily": "monospace"}),
                html.Span(f"dangling-algo={dangling or 'geen'}", style={"color": "#ffaa44", "fontSize": "11px", "fontFamily": "monospace"}),
            ],
            style={"backgroundColor": "#0a1a2a", "padding": "6px", "borderRadius": "6px", "border": f"1px solid {color}", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center", "wordBreak": "break-all"},
        )

    @app.callback(Output("order_error_bar", "children"), Input("tick", "n_intervals"))
    def update_order_error(_):
        st = bot.get_status()
        err = st.get("last_order_error", "") or ""
        if not err:
            return html.Div(
                html.Span("Laatste order-fout: geen (alles OK)", style={"color": "#00ff88", "fontSize": "12px"}),
                style={"backgroundColor": "#0a2a1a", "padding": "6px", "borderRadius": "6px", "border": "1px solid #00ff88", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
            )
        return html.Div(
            [
                html.Span("Laatste order-fout: ", style={"color": "#ff8888", "fontWeight": "bold", "fontSize": "12px"}),
                html.Span(err, style={"color": "#ff4444", "fontSize": "11px", "fontFamily": "monospace"}),
            ],
            style={"backgroundColor": "#2a0000", "padding": "6px", "borderRadius": "6px", "border": "1px solid #ff4444", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center", "wordBreak": "break-all"},
        )

    @app.callback(Output("xperp_info_bar", "children"), Input("tick", "n_intervals"))
    def update_xperp_info(_):
        st = bot.get_status()
        insts = st.get("xperp_instruments", {}) or {}
        contract_sizes = st.get("contract_sizes", {}) or {}
        if not insts:
            return html.Div(
                html.Span("X-Perps instrumenten: nog niet gevonden", style={"color": "#ffaa44", "fontSize": "12px"}),
                style={"backgroundColor": "#2a1a00", "padding": "6px", "borderRadius": "6px", "border": "1px solid #ffaa44", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
            )
        parts = [html.Span("X-Perps instrumenten: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "12px"})]
        for c, inst in insts.items():
            cs = contract_sizes.get(c, "?")
            parts.append(html.Span(f"{c}={inst} (ct={cs})  ", style={"color": "#88ff88", "fontSize": "11px", "fontFamily": "monospace", "marginRight": "10px"}))
        return html.Div(parts, style={"backgroundColor": "#0a2a1a", "padding": "6px", "borderRadius": "6px", "border": "1px solid #00ff88", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center", "wordBreak": "break-all"})

    @app.callback(Output("usdc_balance_bar", "children"), Input("tick", "n_intervals"))
    def update_usdc_balance(_):
        st = bot.get_status()
        det = st.get("live_balance_details", {}) or {}
        total = float(det.get("total", 0.0)); avail = float(det.get("avail", 0.0))
        frozen = float(det.get("frozen", 0.0)); ccy = det.get("ccy", "USD")
        err = st.get("live_balance_last_error", "") or ""
        age = st.get("balance_age_sec", -1)
        mode = st.get("mode", "PAPER")
        if mode == "PAPER":
            color_total = color_avail = color_frozen = "#aaa"
            label = f"OKX {ccy} (PAPER)"
        else:
            color_total = "#00ff88"; color_avail = "#88ff88"; color_frozen = "#ffaa44"
            label = f"OKX {ccy} LIVE"
        if err:
            status_txt = f"FOUT {err[:100]}"; status_color = "#ff4444"
        elif age >= 0:
            status_txt = f"ververst {age:.0f}s geleden"; status_color = "#88ff88"
        else:
            status_txt = "..."; status_color = "#888"
        return html.Div(
            [
                html.Span(f"{label}: ", style={"color": "#ff66ff", "fontWeight": "bold", "fontSize": "14px"}),
                html.Span(f"Trading ${total:,.2f}", style={"color": color_total, "fontWeight": "bold", "fontSize": "15px", "marginRight": "14px"}),
                html.Span(f"Beschikbaar ${avail:,.2f}", style={"color": color_avail, "fontSize": "13px", "marginRight": "14px"}),
                html.Span(f"Gereserveerd ${frozen:,.2f}", style={"color": color_frozen, "fontSize": "13px", "marginRight": "14px"}),
                html.Span(f"| {status_txt}", style={"color": status_color, "fontSize": "12px"}),
            ],
            style={"backgroundColor": "#1a1a3e", "padding": "10px", "borderRadius": "6px", "border": "1px solid #444", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("fee_status_bar", "children"), Input("tick", "n_intervals"))
    def update_fee_status(_):
        fee_pct = CONFIG.FEE_RATE * 100
        rt_pct = 2 * CONFIG.FEE_RATE * 100
        min_net = CONFIG.MIN_NET_PROFIT_PCT * 100
        return html.Div(
            [
                html.Span("OKX Fee: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span(f"Taker {fee_pct:.2f}% / order", style={"color": "#ffaa44", "fontWeight": "bold", "fontSize": "13px", "marginRight": "10px"}),
                html.Span(f"(round-trip {rt_pct:.2f}%)", style={"color": "#aaa", "fontSize": "12px", "marginRight": "14px"}),
                html.Span(f"MIN_NET: {min_net:.2f}%", style={"color": "#ff66ff", "fontWeight": "bold", "fontSize": "13px", "marginRight": "14px"}),
                html.Span(f"RR: 1:{CONFIG.RISK_REWARD:.1f}", style={"color": "#ffdd00", "fontWeight": "bold", "fontSize": "13px", "marginRight": "14px"}),
                html.Span(f"PARTIAL-TP: {CONFIG.partial_tp_summary()}", style={"color": "#00ff88", "fontWeight": "bold", "fontSize": "13px"}),
            ],
            style={"backgroundColor": "#2a1a00", "padding": "8px", "borderRadius": "6px", "border": "1px solid #ffaa44", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("dyn_slip_bar", "children"), Input("tick", "n_intervals"))
    def update_dyn_slip(_):
        st = bot.get_status()
        ec = st.get("entry_config", {})
        snap = st.get("dyn_slippage_snapshot", {}) or {}
        enabled = ec.get("dyn_slippage_enabled", False)
        color = "#00ff88" if enabled else "#ffaa44"
        lbl = "AAN" if enabled else "UIT (statisch)"
        parts = [
            html.Span("Dynamische slippage: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
            html.Span(lbl, style={"color": color, "fontWeight": "bold", "fontSize": "13px", "marginRight": "14px"}),
        ]
        for c in CONFIG.BASE_COINS:
            v = snap.get(c, 0.0)
            parts.append(html.Span(f"{c} {v*100:.3f}%  ", style={"color": "#88ff88", "fontWeight": "bold", "fontSize": "11px", "marginRight": "6px"}))
        return html.Div(parts, style={"backgroundColor": "#0a2a2a", "padding": "6px", "borderRadius": "6px", "border": f"1px solid {color}", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"})

    @app.callback(Output("gf_signal_bar", "children"), Input("tick", "n_intervals"))
    def update_gf_signal(_):
        st = bot.get_status()
        lt_all = st.get("last_tick", {}) or {}
        ec = st.get("entry_config", {})
        parts = [
            html.Span(f"MSTT Market Structure Target Tracker (5m, HTF={CONFIG.MSTT_HTF_TF}) - Swing={CONFIG.MSTT_SWING_LENGTH} SL={CONFIG.MSTT_SL_ATR_MULT}xATR TP1={CONFIG.MSTT_TP1_ATR_MULT} TP2={CONFIG.MSTT_TP2_ATR_MULT} TP3={CONFIG.MSTT_TP3_ATR_MULT} ATR={CONFIG.MSTT_ATR_LENGTH}: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
            html.Span(f"max-age={CONFIG.MSTT_ENTRY_MAX_AGE_BARS}b", style={"color": "#ffdd00", "fontWeight": "bold", "fontSize": "11px", "marginRight": "10px"}),
        ]
        for c in CONFIG.BASE_COINS:
            lt = lt_all.get(c, {}) if isinstance(lt_all, dict) else {}
            if not isinstance(lt, dict): lt = {}
            le = lt.get("long_entry", False)
            se = lt.get("short_entry", False)
            tbl = lt.get("triangle_bar_long")
            tbs = lt.get("triangle_bar_short")
            lc = "#00ff88" if le else "#666"; sc = "#00ff88" if se else "#666"
            lt_tri = "▲" if lt.get("long_triangle") else "△"
            st_tri = "▼" if lt.get("short_triangle") else "▽"
            ltp = lt.get("long_tp_dist_pct")
            stp = lt.get("short_tp_dist_pct")
            bar_txt = ""
            htf_dir = lt.get("mstt_htf_dir", 0)
            htf_rsi = lt.get("mstt_htf_rsi", 0.0) or 0.0
            lmode = lt.get("mstt_long_mode", "")
            smode = lt.get("mstt_short_mode", "")
            t_txt = "▲" if lt.get("mstt_ltf_trend", 0) > 0 else ("▼" if lt.get("mstt_ltf_trend", 0) < 0 else "•")
            h_txt = "HTF▲" if htf_dir > 0 else ("HTF▼" if htf_dir < 0 else "HTF?")
            m_txt = (f" [{lmode or smode or '-'}]")
            if tbl is not None: bar_txt += f"L@{tbl} "
            if tbs is not None: bar_txt += f"S@{tbs} "
            tp_txt = ""
            if ltp is not None: tp_txt += f" LTP:{ltp:.2f}%"
            if stp is not None: tp_txt += f" STP:{stp:.2f}%"
            if lt.get("long_tp_reached"): tp_txt += " L-TP-AL-GEHAD"
            if lt.get("short_tp_reached"): tp_txt += " S-TP-AL-GEHAD"
            parts.append(html.Span(f"{c}: {t_txt}{h_txt} RSI(HTF)={htf_rsi:.0f} {bar_txt}L({'OK' if le else 'no'}{m_txt if lmode else ''}) S({'OK' if se else 'no'}{m_txt if smode else ''}){tp_txt}  ", style={"color": lc if le else sc, "fontWeight": "bold", "fontSize": "11px", "marginRight": "8px"}))
        return html.Div(parts, style={"backgroundColor": "#1a0a2a", "padding": "8px", "borderRadius": "6px", "border": "1px solid #aa44ff", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"})

    @app.callback(Output("partial_tp_bar", "children"), Input("tick", "n_intervals"))
    def update_partial_tp(_):
        st = bot.get_status()
        ec = st.get("entry_config", {}); s = st.get("stats", {})
        enabled = ec.get("partial_tp_enabled", True)
        f1 = ec.get("partial_tp_fraction_1", 0.50)
        f2 = ec.get("partial_tp_fraction_2", 0.25)
        rest = max(0.0, 1.0 - f1 - f2)
        takes = s.get("partial_takes", 0)
        color = "#00ff88" if enabled else "#ff6666"
        lbl = "AAN" if enabled else "UIT"
        per_coin = ec.get("risk_per_trade_pct_per_coin", {}) or {}
        per_coin_txt = ", ".join(f"{c}={p*100:.1f}%" for c, p in per_coin.items()) or "geen"
        parts = [
            html.Span("PARTIAL-TP (3 DELEN, REDUCE-ONLY): ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
            html.Span(lbl, style={"color": color, "fontWeight": "bold", "fontSize": "13px", "marginRight": "14px"}),
            html.Span(f"TP1: {f1*100:.0f}% @ {CONFIG.MSTT_TP1_ATR_MULT}xATR (SL->entry) | ", style={"color": "#00ff88", "fontWeight": "bold", "fontSize": "12px"}),
            html.Span(f"TP2: {f2*100:.0f}% @ {CONFIG.MSTT_TP2_ATR_MULT}xATR | ", style={"color": "#ffdd00", "fontWeight": "bold", "fontSize": "12px"}),
            html.Span(f"TP3: {rest*100:.0f}% @ {CONFIG.MSTT_TP3_ATR_MULT}xATR (vast)", style={"color": "#88ff88", "fontWeight": "bold", "fontSize": "12px"}),
            html.Span(f" | partial-closes: {takes}", style={"color": "#ffaa44", "fontWeight": "bold", "fontSize": "12px"}),
            html.Span(f" | RISK-OVERRIDE: {per_coin_txt}", style={"color": "#00ffff", "fontWeight": "bold", "fontSize": "12px"}),
        ]
        for p in st.get("positions", []):
            if not p.get("tp1_done") and not p.get("tp2_done"):
                continue
            marks = ("TP1-OK " if p.get("tp1_done") else "") + ("TP2-OK" if p.get("tp2_done") else "")
            ppnl = p.get("partial_pnl_usdc", 0.0) or 0.0
            parts.append(html.Span(f" | {p.get('coin','')}: {marks} (${ppnl:.4f})", style={"color": "#00ff88", "fontSize": "12px"}))
        return html.Div(
            parts,
            style={"backgroundColor": "#0a2a0a", "padding": "8px", "borderRadius": "6px", "border": f"1px solid {color}", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("margin_status_bar", "children"), Input("tick", "n_intervals"))
    def update_margin_status(_):
        st = bot.get_status()
        ec = st.get("entry_config", {})
        return html.Div(
            [
                html.Span("X-Perps Margin: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span(f"{ec.get('margin_mode', 'isolated')} - max {ec.get('margin_max', 10)}x", style={"color": "#ffaa44", "fontWeight": "bold", "fontSize": "12px"}),
                html.Span(f" | v188: MSTT-ladder actief", style={"color": "#00ffff", "fontWeight": "bold", "fontSize": "12px"}),
            ],
            style={"backgroundColor": "#0a2a1a", "padding": "8px", "borderRadius": "6px", "border": "1px solid #00ff88", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("risk_status_bar", "children"), Input("tick", "n_intervals"))
    def update_risk_status(_):
        st = bot.get_status()
        ec = st.get("entry_config", {})
        risk_pct = ec.get("risk_per_trade_pct", 0.01) * 100
        per_coin = ec.get("risk_per_trade_pct_per_coin", {}) or {}
        per_coin_txt = ", ".join(f"{c}={p*100:.2f}%" for c, p in per_coin.items()) or "-"
        max_pos = ec.get("max_positions", 3)
        day_stop = ec.get("daily_stop_loss_pct", 0.03) * 100
        reset_start = ec.get("reset_daily_stop_on_start", True)
        reset_color = "#00ff88" if reset_start else "#ff6666"
        reset_lbl = "JA (reset bij startup)" if reset_start else "NEE"
        cd = ec.get("cooldown_sec", 3600)
        max_age = ec.get("gf_setup_max_age_bars", 8)
        return html.Div(
            [
                html.Span("RISICO: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span(f"Risk/trade: {risk_pct:.2f}%", style={"color": "#ffdd00", "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
                html.Span(f"Per-coin: {per_coin_txt}", style={"color": "#00ffff", "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
                html.Span(f"Max pos: {max_pos}", style={"color": "#ffdd00", "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
                html.Span(f"Dagstop: -{day_stop:.1f}%", style={"color": "#ff6666", "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
                html.Span(f"Reset-bij-startup: {reset_lbl}", style={"color": reset_color, "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
                html.Span(f"COOLDOWN: {cd}s", style={"color": "#ffaa44", "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
                html.Span(f"SETUP-MAX-AGE: {max_age}b", style={"color": "#ffaa44", "fontWeight": "bold", "fontSize": "12px", "marginRight": "12px"}),
            ],
            style={"backgroundColor": "#1a0a2a", "padding": "8px", "borderRadius": "6px", "border": "1px solid #aa44ff", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("sl_status_bar", "children"), Input("tick", "n_intervals"))
    def update_sl_status(_):
        st = bot.get_status()
        rows = []
        for p in st.get("positions", []):
            coin = p.get("coin", "?"); side = p.get("side", "?")
            sl = p.get("sl_price", 0.0)
            fictive = p.get("fictive_sl_at_entry", 0.0)
            tp = p.get("tp_price", 0.0)
            be_tag = " [BE-SL]" if p.get("be_sl_applied", False) else ""
            rows.append(html.Span(
                f"{coin} {side}: SL ${sl:,.6f} ({p.get('sl_source', '?')}) | FICTIVE ${fictive:,.6f} | TP ${tp:,.6f}{be_tag} | ",
                style={"color": "#00ff88", "fontWeight": "bold", "fontSize": "12px", "marginRight": "10px"}))
        if not rows:
            rows = [html.Span("geen open posities", style={"color": "#888", "fontSize": "12px"})]
        return html.Div(
            [
                html.Span("SL-CONTRACT: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span("MSTT ATR-SL | BE+MIN-WINST-SL na TP1 | TP=MSTT-ladder (4x/8x/12x ATR)", style={"color": "#00ff88", "fontWeight": "bold", "fontSize": "12px", "marginRight": "14px"}),
                *rows,
            ],
            style={"backgroundColor": "#0a2a2a", "padding": "8px", "borderRadius": "6px", "border": "1px solid #00ff88", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("ws_status_bar", "children"), Input("tick", "n_intervals"))
    def update_ws_status(_):
        st = bot.get_status()
        ws = st.get("ws_info", {}) or {}
        connected = bool(ws.get("connected")); url = ws.get("url", "") or ""
        age = ws.get("last_msg_age_sec", -1)
        symbols_seen = ws.get("symbols_seen", 0)
        if connected and age >= 0 and age < 30:
            color = "#00ff88"; txt = f"WS LIVE - {symbols_seen}/{len(CONFIG.BASE_COINS)} tickers, {age:.0f}s geleden"
            border = "#22ff66"; bg = "#0a2a1a"
        elif connected:
            color = "#ffaa44"; txt = f"WS verbonden maar stil ({age:.0f}s)"
            border = "#ffaa44"; bg = "#2a1a00"
        else:
            color = "#ffaa44"; txt = f"WS geen verbinding - REST-fallback"
            border = "#ffaa44"; bg = "#2a1000"
        return html.Div(
            [
                html.Span("WebSocket: ", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "13px"}),
                html.Span(txt, style={"color": color, "fontWeight": "bold", "fontSize": "12px"}),
                html.Span(f"  | URL: {url}", style={"color": "#aaa", "fontSize": "11px"}),
            ],
            style={"backgroundColor": bg, "padding": "6px", "borderRadius": "6px", "border": f"1px solid {border}", "maxWidth": "1800px", "margin": "0 auto", "textAlign": "center"},
        )

    @app.callback(Output("mode_bar", "children"), Input("tick", "n_intervals"))
    def update_mode(_):
        st = bot.get_status()
        mode = st["mode"]; color = "#9b59b6" if mode == "PAPER" else "#e67e22"
        auto = "ON" if st["auto_trade"] else "OFF"; acolor = "#2ecc71" if st["auto_trade"] else "#e74c3c"
        run = "RUNNING" if st["running"] else "STOPPED"; rcolor = "#2ecc71" if st["running"] else "#ff4444"
        halt = st.get("halted_for_day", False); hcolor = "#ff4444" if halt else "#888888"
        return html.Div([
            html.Span(f"{mode}", style={"color": color, "fontWeight": "bold", "fontSize": "16px", "marginRight": "14px"}),
            html.Span(f"{run}", style={"color": rcolor, "fontWeight": "bold", "fontSize": "16px", "marginRight": "14px"}),
            html.Span(f"Auto: {auto}", style={"color": acolor, "fontWeight": "bold", "fontSize": "16px", "marginRight": "14px"}),
            html.Span(f"Dagstop: {'JA' if halt else 'nee'}", style={"color": hcolor, "fontWeight": "bold", "fontSize": "16px", "marginRight": "14px"}),
            html.Span(f"{ams_str('%d-%m %H:%M:%S')} AMS", style={"color": "#88ddff", "fontWeight": "bold", "fontSize": "16px"}),
        ])

    @app.callback(Output("stats_bar", "children"), Input("tick", "n_intervals"))
    def update_stats(_):
        st = bot.get_status(); s = st["stats"]
        day_eq = st.get("day_start_equity", 0) or 1
        day_pnl = st.get("realized_today", 0)
        day_pct = (day_pnl / day_eq) * 100 if day_eq else 0
        day_color = "#ff4444" if day_pct <= -st.get("max_daily_loss_pct", 0.03) * 100 else ("#2ecc71" if day_pct >= 0 else "#ffaa44")
        return html.Div([
            html.Span(f"Mode: {st['mode']}  ", style={"color": "#9b59b6" if st['mode']=="PAPER" else "#e67e22", "fontSize": "13px", "fontWeight": "bold"}),
            # v189 PAPER-FIX: Paper- en Live-equity altijd apart zichtbaar;
            # het actieve veld is geaccentueerd.
            html.Span(f"Paper equity: ${st.get('paper_equity', 0):.2f}  ",
                      style={"color": "#9b59b6" if st['mode'] == "PAPER" else "#7a5f99",
                             "fontSize": "13px",
                             "fontWeight": "bold" if st['mode'] == "PAPER" else "normal"}),
            html.Span(f"Live equity: ${st.get('live_equity', 0):.2f}  ",
                      style={"color": "#e67e22" if st['mode'] == "LIVE" else "#a06a3b",
                             "fontSize": "13px",
                             "fontWeight": "bold" if st['mode'] == "LIVE" else "normal"}),
            html.Span(f"Open: {s['open_positions']}/{CONFIG.MAX_POSITIONS}  ", style={"color": "#ffaa44", "fontSize": "13px"}),
            html.Span(f"Trades: {s['total_trades']}  ", style={"color": "#ffffff", "fontSize": "13px"}),
            html.Span(f"WinRate: {s['win_rate']:.1f}%  ", style={"color": "#2ecc71" if s["win_rate"] > 50 else "#ff4444", "fontSize": "13px", "fontWeight": "bold"}),
            html.Span(f"PnL: ${s['net_pnl']:.4f}  ", style={"color": "#2ecc71" if s["net_pnl"] >= 0 else "#ff4444", "fontSize": "13px", "fontWeight": "bold"}),
            html.Span(f"Dag: ${day_pnl:.2f} ({day_pct:+.2f}%)  ", style={"color": day_color, "fontSize": "13px", "fontWeight": "bold"}),
            html.Span(f"Fees: ${s['total_fees']:.4f}", style={"color": "#ffaa44", "fontSize": "12px"}),
        ])

    def _make_lev_cb(coin):
        @app.callback(
            Output(f"msg_{coin}", "children", allow_duplicate=True),
            Input(f"lev_{coin}", "value"),
            prevent_initial_call=True,
        )
        def _cb(val, coin=coin):
            if val is None: return ""
            bot.set_leverage(coin, val)
            return f"{coin} leverage -> {val}x"
    for c in CONFIG.BASE_COINS:
        _make_lev_cb(c)

    def _make_coin_card_cb(coin):
        if HAS_PLOTLY:
            @app.callback(
                [
                    Output(f"card_{coin}_side", "children"),
                    Output(f"card_{coin}_side", "style"),
                    Output(f"card_{coin}_price", "children"),
                    Output(f"card_{coin}_body", "children"),
                    Output(f"card_{coin}_diag", "children"),
                    Output(f"chart_{coin}", "figure"),
                    Output(f"zoom_{coin}", "data"),
                ],
                Input("tick", "n_intervals"),
                Input(f"chart_{coin}", "relayoutData"),
                State(f"pin_{coin}", "value"),
                State(f"zoom_{coin}", "data"),
            )
            def _cb(_, relayout, pin, zoom_saved, coin=coin):
                return _coin_card_update(coin, _, relayout, pin, zoom_saved)
        else:
            @app.callback(
                [
                    Output(f"card_{coin}_side", "children"),
                    Output(f"card_{coin}_side", "style"),
                    Output(f"card_{coin}_price", "children"),
                    Output(f"card_{coin}_body", "children"),
                    Output(f"card_{coin}_diag", "children"),
                    Output(f"chart_{coin}", "src"),
                ],
                Input("tick", "n_intervals"),
            )
            def _cb(_, coin=coin):
                return _coin_card_update(coin, _, None, None, None)
    for c in CONFIG.BASE_COINS:
        _make_coin_card_cb(c)

    def _coin_card_update(coin, _, relayout=None, pin=None, zoom_saved=None):
        st = bot.get_status()
        lt_all = st.get("last_tick", {}) or {}
        lt = lt_all.get(coin, {}) if isinstance(lt_all, dict) else {}
        if not isinstance(lt, dict): lt = {}
        pos = None
        for p in st["positions"]:
            if p["coin"] == coin: pos = p; break
        price = lt.get("price", 0)
        gf_line = lt.get("gf_line", 0)
        macd_hist = lt.get("macd_hist", 0)
        rsi_val = lt.get("rsi", 0)
        tbl = lt.get("triangle_bar_long")
        tbs = lt.get("triangle_bar_short")
        ltp = lt.get("long_tp_ref")
        stp = lt.get("short_tp_ref")
        ltpc = lt.get("long_setup_consumed", False)
        stpc = lt.get("short_setup_consumed", False)
        cd_rem = lt.get("cooldown_remaining_sec", 0) or 0

        if pos:
            side_txt = pos["side"]
            side_color = "#2ecc71" if pos["side"] == "LONG" else "#e74c3c"
            side_style = {"fontSize": "11px", "fontWeight": "bold", "marginRight": "8px", "color": side_color}
        else:
            side_txt = "-"
            side_style = {"fontSize": "11px", "marginRight": "8px", "color": "#666"}

        price_txt = f"${format_price(coin, price)}" if price else "-"

        gf_trail_txt = ""
        if pos:
            gf_trail_txt = f"SL=${format_price(coin, pos['sl_price'])} ({pos.get('sl_source', '?')})"
            if pos.get("be_sl_applied"):
                gf_trail_txt += " | BE+MINW"

        body_parts = [
            html.Div(f"MSTT BOS-lijn: ${format_price(coin, gf_line)} ({'bullish' if lt.get('gf_is_up') else 'bearish'}) | "
                     f"BOS-up bar={tbl if tbl is not None else '-'} BOS-down bar={tbs if tbs is not None else '-'}",
                     style={"color": "#00ffff", "fontWeight": "bold"}),
            html.Div(f"LTF-trend (5m): {'BULLISH ▲' if (lt.get('mstt_ltf_trend', 0) or 0) > 0 else ('BEARISH ▼' if (lt.get('mstt_ltf_trend', 0) or 0) < 0 else 'NEUTRAAL •')} | "
                     f"HTF Dir ({lt.get('mstt_htf_tf', CONFIG.MSTT_HTF_TF)}): {'BULLISH ▲' if lt.get('mstt_htf_dir', 0) == 1 else ('BEARISH ▼' if lt.get('mstt_htf_dir', 0) == -1 else 'ONBEKEND')} "
                     f"| HTF-RSI: {(lt.get('mstt_htf_rsi') or 0):.1f} | RSI(14): {rsi_val:.1f}",
                     style={"color": "#ffdd00"}),
        ]
        if cd_rem > 0:
            body_parts.append(html.Div(
                f"COOLDOWN: {int(cd_rem)}s resterend",
                style={"color": "#ffaa44", "fontWeight": "bold", "fontSize": "10px"}))
        if gf_trail_txt:
            body_parts.append(html.Div(gf_trail_txt.strip(" |"),
                                        style={"color": "#00ff88", "fontWeight": "bold", "fontSize": "10px"}))
        ltpr = lt.get("long_tp_reached", False)
        stpr = lt.get("short_tp_reached", False)
        if ltp is not None:
            mode_txt = f" [{lt.get('mstt_long_mode', 'EXTENDED')}-modus]" if lt.get("mstt_long_mode") else ""
            body_parts.append(html.Div(
                f"LONG SL: ${format_price(coin, lt.get('long_sl_ref') or 0)} | "
                f"TP1: ${format_price(coin, lt.get('long_tp1_ref') or 0)} | "
                f"TP3(vast){mode_txt}: ${format_price(coin, ltp)}",
                style={"color": "#88ff88", "fontWeight": "bold", "fontSize": "10px"}))
        if stp is not None:
            mode_txt = f" [{lt.get('mstt_short_mode', 'EXTENDED')}-modus]" if lt.get("mstt_short_mode") else ""
            body_parts.append(html.Div(
                f"SHORT SL: ${format_price(coin, lt.get('short_sl_ref') or 0)} | "
                f"TP1: ${format_price(coin, lt.get('short_tp1_ref') or 0)} | "
                f"TP3(vast){mode_txt}: ${format_price(coin, stp)}",
                style={"color": "#ff8888", "fontWeight": "bold", "fontSize": "10px"}))
        body_parts.append(html.Div(
            f"LONG: {'OK' if lt.get('long_entry') else 'no'} | "
            f"SHORT: {'OK' if lt.get('short_entry') else 'no'} | "
            f"(entry op BOS-candle (max {CONFIG.MSTT_ENTRY_MAX_AGE_BARS} bars na BOS), candle-close, Auto-Invalidate={'AAN' if CONFIG.MSTT_AUTO_INVALIDATE else 'UIT'}, Golden Rule: HTF+LTF gelijk=2/4/8/12, conflict=default)",
            style={"color": "#ff66ff", "fontWeight": "bold"}))
        body = html.Div(body_parts)

        skip_reasons = lt.get("skip_reasons", []) or []
        diag_parts = []
        if skip_reasons:
            diag_parts.append(html.Div("SKIP " + " | ".join(skip_reasons), style={"color": "#ffaa44", "fontSize": "10px", "fontWeight": "bold"}))
        diag = html.Div(diag_parts) if diag_parts else html.Div("-", style={"color": "#666", "fontSize": "10px"})

        if HAS_PLOTLY:
            view = zoom_saved or {}
            new_ranges = extract_relayout_ranges(relayout)
            if new_ranges:
                view = dict(view or {})
                view.update(new_ranges)
            pinned = isinstance(pin, (list, tuple)) and "pin" in pin
            if not pinned:
                view = {}

            with bot._df_cache_lock:
                df_c = bot._df_cache.get(coin)
                an_c = bot._analysis_cache.get(coin)
            pos_obj = bot.get_position(coin)
            fig = go.Figure()
            try:
                if df_c is not None and len(df_c) >= CONFIG.CHART_MIN_RENDER_ROWS:
                    fig = build_interactive_figure(coin, df_c, an_c or {}, pos_obj,
                                                   view if pinned else None)
            except Exception as e:
                log.error(f"[plotly chart] {coin}: {type(e).__name__}: {e}")
            return side_txt, side_style, price_txt, body, diag, fig, view
        else:
            chart_src = bot.get_chart_image_safe(coin)
            if not chart_src:
                try: chart_src = CHART_RENDERER._render_minimal(coin)
                except Exception: chart_src = ""
            return side_txt, side_style, price_txt, body, diag, chart_src

    def _make_save_cb(coin):
        @app.callback(
            Output(f"msg_{coin}", "children", allow_duplicate=True),
            Input(f"btn_{coin}_save", "n_clicks"),
            State(f"inp_{coin}_sl", "value"),
            State(f"inp_{coin}_tp", "value"),
            State(f"inp_{coin}_entry", "value"),
            prevent_initial_call=True,
        )
        def _cb(n, sl, tp, entry, coin=coin):
            if not n: return ""
            ok1 = bot.update_position_sl_tp(coin, sl, tp)
            ok2 = bot.update_position_price(coin, entry)
            if ok1 or ok2: return f"{coin} SL/TP bijgewerkt"
            return f"Geen positie {coin}"
    for c in CONFIG.BASE_COINS:
        _make_save_cb(c)

    def _make_long_cb(coin):
        @app.callback(Output(f"btn_{coin}_long", "n_clicks"), Input(f"btn_{coin}_long", "n_clicks"), State(f"lev_{coin}", "value"), prevent_initial_call=True)
        def _cb(n, lev, coin=coin):
            if n and n > 0: bot.manual_open(coin, "LONG", leverage_override=lev)
            return 0

    def _make_short_cb(coin):
        @app.callback(Output(f"btn_{coin}_short", "n_clicks"), Input(f"btn_{coin}_short", "n_clicks"), State(f"lev_{coin}", "value"), prevent_initial_call=True)
        def _cb(n, lev, coin=coin):
            if n and n > 0: bot.manual_open(coin, "SHORT", leverage_override=lev)
            return 0

    def _make_close_cb(coin):
        @app.callback(Output(f"btn_{coin}_close", "n_clicks"), Input(f"btn_{coin}_close", "n_clicks"), prevent_initial_call=True)
        def _cb(n, coin=coin):
            if n and n > 0: bot.close_coin(coin)
            return 0
    for c in CONFIG.BASE_COINS:
        _make_long_cb(c); _make_short_cb(c); _make_close_cb(c)

    @app.callback(Output("tbl_pos", "data"), Input("tick", "n_intervals"))
    def update_pos(_):
        st = bot.get_status()
        rows = []
        for p in st["positions"]:
            coin = p["coin"]
            reason = p.get("entry_reason", "-") or "-"
            if p.get("adopted_from_okx"): reason = "ADOPTED"
            net_pnl = p.get("net_unrealized_pnl", 0.0)
            fictive = p.get("fictive_sl_at_entry", 0.0)
            gft = p.get("sl_source", "") or "-"
            tpd = p.get("tp_dist_pct_at_entry", 0.0)
            tri = p.get("triangle_bar_offset", 0)
            init_sz = p.get("initial_size", 0) or p.get("size", 0)

            et = p.get("entry_time")
            entry_time_str = "-"
            try:
                if isinstance(et, datetime):
                    if et.tzinfo is not None:
                        entry_time_str = et.astimezone(AMS_TZ).strftime("%d-%m %H:%M")
                    else:
                        entry_time_str = et.strftime("%d-%m %H:%M")
                elif isinstance(et, str) and et:
                    dt = datetime.fromisoformat(et)
                    if dt.tzinfo is not None:
                        dt = dt.astimezone(AMS_TZ)
                    entry_time_str = dt.strftime("%d-%m %H:%M")
            except Exception:
                entry_time_str = "-"

            tp1_p = p.get("tp1_price") or None
            tp2_p = p.get("tp2_price") or None
            tp1_str = f"${format_price(coin, tp1_p)}" if tp1_p else "-"
            tp2_str = f"${format_price(coin, tp2_p)}" if tp2_p else "-"

            ptags = []
            if p.get("tp1_done"): ptags.append("TP1")
            if p.get("tp2_done"): ptags.append("TP2")
            if p.get("tp3_done"): ptags.append("TP3")
            if p.get("be_sl_applied"): ptags.append("BE")
            partials = f"{'+'.join(ptags)} ({p.get('partial_count', 0)})" if ptags else "-"
            rows.append({
                "coin": coin, "side": p["side"], "lev": f"{p.get('leverage', 1)}x",
                "entry": f"${format_price(coin, p['entry_price'])}",
                "entry_time": entry_time_str,
                "current": f"${format_price(coin, p['current_price'])}",
                "size": f"{p['size']}/{init_sz}",
                "sl": f"${format_price(coin, p['sl_price'])}",
                "gftrail": str(gft),
                "fictive": f"${format_price(coin, fictive)}" if fictive > 0 else "-",
                "tp1_price": tp1_str,
                "tp2_price": tp2_str,
                "tp": f"${format_price(coin, p['tp_price'])}",
                "tpdist": f"{tpd*100:.3f}%" if tpd > 0 else "-",
                "tri": f"{tri}b" if tri > 0 else "-",
                "rr": f"1:{p['rr']:.1f}",
                "upnl": f"${p['unrealized_pnl']:.4f}",
                "netpnl": f"${net_pnl:.4f}",
                "partials": partials,
                "partialpnl": f"${p.get('partial_pnl_usdc', 0.0):.4f}",
                "reduceonly": "JA" if p.get("reduce_only") else "nee",
                "reason": reason,
            })
        return rows

    @app.callback(Output("tbl_closed", "data"), Input("tick", "n_intervals"))
    def update_closed(_):
        st = bot.get_status()
        rows = []
        # v45a: dubbele closed-trades (bv. herhaalde ADOPTED-closes) filteren
        seen_closed = set()
        for t in st["closed_trades"][-200:]:
            dedup_key = (t["coin"], t["side"], round(t["entry_price"], 10),
                         round(t["exit_price"], 10), round(t["realized_pnl"], 10),
                         t.get("exit_time", ""))
            if dedup_key in seen_closed:
                continue
            seen_closed.add(dedup_key)
            coin = t["coin"]
            tri = t.get("triangle_bar_offset", 0)
            rows.append({
                "coin": coin, "side": t["side"],
                "entry": f"${format_price(coin, t['entry_price'])}",
                "exit": f"${format_price(coin, t['exit_price'])}",
                "pnl": f"${t['realized_pnl']:.4f}",
                "fees": f"${t['fees']:.4f}",
                "reason": t["exit_reason"],
                "reduceonly": "JA" if t.get("reduce_only_close", False) else "nee",
                "entryreason": t.get("entry_reason", "-") or "-",
                "tri": f"{tri}b" if tri > 0 else "-",
                "rr": f"1:{t['rr']:.1f}",
                "slipratio": f"{t.get('slippage_ratio', 0):.2f}x" if t.get("slippage_ratio", 0) > 0 else "-",
            })
        return rows

    @app.callback(Output("log_box", "children"), Input("tick", "n_intervals"))
    def update_log(_):
        st = bot.get_status()
        return "\n".join(st["logs"][-40:])

    @app.callback(Output("btn_start", "n_clicks"), Input("btn_start", "n_clicks"), prevent_initial_call=True)
    def on_start(n):
        if n and n > 0: bot.start()
        return 0

    @app.callback(Output("btn_stop", "n_clicks"), Input("btn_stop", "n_clicks"), prevent_initial_call=True)
    def on_stop(n):
        if n and n > 0: bot.stop()
        return 0

    @app.callback(Output("btn_paper", "n_clicks"), Input("btn_paper", "n_clicks"), prevent_initial_call=True)
    def on_paper(n):
        if n and n > 0: bot.set_mode("PAPER")
        return 0

    @app.callback(Output("btn_live", "n_clicks"), Input("btn_live", "n_clicks"), prevent_initial_call=True)
    def on_live(n):
        # v189 PAPER-FIX: LIVE-toggle gekoppeld aan de daadwerkelijke bot-mode;
        # de switch wordt gelogd en gate't via set_mode (sluit posities).
        if n and n > 0:
            if bot.mode == "PAPER":
                bot.log("LIVE-knop ingedrukt in PAPER - schakel eerst bewust naar "
                        "LIVE via de LIVE MODE-knop (opent echte orders op OKX)")
            bot.set_mode("LIVE")
        return 0

    # v189 PAPER-FIX: knoplabels tonen de actuele bot-mode, zodat de toggle
    # altijd gekoppeld is aan wat er echt draait.
    @app.callback(
        Output("btn_paper", "children"),
        Output("btn_live", "children"),
        Input("tick", "n_intervals"),
    )
    def update_mode_buttons(_):
        st = bot.get_status()
        m = st.get("mode", "PAPER")
        return (
            f"PAPER MODE {'(ACTIEF)' if m == 'PAPER' else ''}",
            f"LIVE MODE {'(ACTIEF)' if m == 'LIVE' else ''}",
        )

    @app.callback(Output("btn_auto", "n_clicks"), Input("btn_auto", "n_clicks"), prevent_initial_call=True)
    def on_auto(n):
        if n and n > 0: bot.toggle_auto()
        return 0

    @app.callback(Output("btn_close", "n_clicks"), Input("btn_close", "n_clicks"), prevent_initial_call=True)
    def on_close(n):
        if n and n > 0: bot.close_all()
        return 0

    return app


# =====================================================================
# MAIN
# =====================================================================
def main():
    print("=" * 70)
    print("  MSTT48 Bot - Market Structure Target Tracker (MarkitTick) - OKX X-PERPS")
    print("  v189  LIVE-READY: get_chart_image hersteld, state-clean bij startup,")
    print("        w32tm /resync bij start, reconcile-validatie, ADOPT_ORPHANS=False,")
    print("        dashboard Paper/Live equity gescheiden, LIVE-toggle aan mode gekoppeld")
    print("  v188  MSTT-CLEAN: MSTT-indicator op 5m (Swing 5, SL 2xATR, TP 4/8/12xATR), HTF 1H")

    # v189 LIVE-FIX: klok-offset vóór live-orders.
    # Op Windows: probeer expliciet w32tm /resync (administrator vereist).
    # Faalt dat, dan blijft de OKX server-offset-correctie (sync_server_time)
    # actief als vangnet; log een duidelijke waarschuwing bij drift > 1s.
    if sys.platform == "win32" or _os_mod.name == "nt":
        try:
            _r = subprocess.run(["w32tm", "/resync"], capture_output=True,
                                text=True, timeout=15)
            if _r.returncode == 0:
                print("  TIMESYNC     : Windows-klok gesynchroniseerd (w32tm /resync OK)")
            else:
                _err = (_r.stderr or _r.stdout or "").strip()
                print(f"  TIMESYNC     : w32tm /resync mislukt ({_err}) - "
                      f"start de prompt als Administrator of zet tijdsynchronisatie aan")
        except Exception as _e:
            print(f"  TIMESYNC     : w32tm /resync kon niet worden uitgevoerd ({_e}) - "
                  f"de bot corrigeert de offset via de OKX-servertijd")
    else:
        print("  TIMESYNC     : geen Windows - OKX server-offset-correctie blijft actief")
    print("  v187  Golden Rule: HTF+LTF gelijk -> 2/4/8/12, conflict -> default")
    print("  v187  Trade management: TP1 33% + SL->entry, TP2 33%, TP3 rest")
    print("  v187  STDFN/GF-indicator VERWIJDERD; dashboard volledig behouden")
    print("  v170  Partial-TP (TP1/TP2/TP3, risk-based size min. 1 contract)")
    print("=" * 70)
    print(f"  Coins        : {', '.join(CONFIG.BASE_COINS)} (quote: USD)")
    print(f"  Dashboard    : http://{CONFIG.DASHBOARD_HOST}:{CONFIG.DASHBOARD_PORT}")
    print(f"  Persistentie : {STATE_FILE}")
    print(f"  Paper start  : ${CONFIG.PAPER_START_USDC:.2f}")
    print(f"  Dagstop      : -{CONFIG.MAX_DAILY_LOSS_PCT*100:.1f}% (RESET bij startup={CONFIG.RESET_DAILY_STOP_ON_START})")
    print(f"  Timeframe    : {CONFIG.TF} + HTF {CONFIG.MSTT_HTF_TF}")
    print(f"  MSTT         : Swing Length={CONFIG.MSTT_SWING_LENGTH}, ATR Length={CONFIG.MSTT_ATR_LENGTH}")
    print(f"  MSTT-doelen  : SL={CONFIG.MSTT_SL_ATR_MULT}xATR | TP1={CONFIG.MSTT_TP1_ATR_MULT} TP2={CONFIG.MSTT_TP2_ATR_MULT} TP3={CONFIG.MSTT_TP3_ATR_MULT} | default: SL={CONFIG.MSTT_DEFAULT_SL_ATR_MULT} TP1={CONFIG.MSTT_DEFAULT_TP1_ATR_MULT}")
    print(f"  HTF-filter   : {CONFIG.MSTT_HTF_TF} trend (MSTT) + HTF-RSI({CONFIG.MSTT_HTF_RSI_PERIOD}) buy>{CONFIG.MSTT_HTF_RSI_BUY_MIN} / sell<{CONFIG.MSTT_HTF_RSI_SELL_MAX}")
    print(f"  LTF-RSI      : period={CONFIG.MSTT_LTF_RSI_PERIOD} buy>{CONFIG.MSTT_LTF_RSI_BUY_MIN} sell<{CONFIG.MSTT_LTF_RSI_SELL_MAX} (sell-filter {'AAN' if CONFIG.MSTT_SELL_LTF_RSI_ENABLED else 'UIT'})")
    print(f"  BOS-entry    : max {CONFIG.MSTT_ENTRY_MAX_AGE_BARS} bars na BOS-candle (0 = BOS-candle zelf), Auto-Invalidate={'AAN' if CONFIG.MSTT_AUTO_INVALIDATE else 'UIT'}")
    print(f"  RSI          : {CONFIG.RSI_PERIOD} (dashboard-referentie)")
    print(f"  RR           : 1:{CONFIG.RISK_REWARD:.1f}")
    print(f"  TP           : MSTT-ladder TP1/TP2/TP3 (33%/33%/rest) | vaste TP = TP3")
    print(f"  SL           : MSTT-SL (SL ATR Multi x ATR) | na TP1 eenmalig naar entry | cap max {CONFIG.SL_ABS_MAX_DISTANCE_PCT*100:.0f}% van entry (alle coins)")
    print(f"  BREAK-EVEN   : {'AAN' if CONFIG.BE_SL_AFTER_TP1_ENABLED else 'UIT'} - hit op BE-SL = gegarandeerde minimale nettowinst per coin")
    print(f"  REPAINT-FIX  : {'AAN' if CONFIG.ENTRY_ONLY_AFTER_CLOSE else 'UIT'} (analyse op gesloten candles, venster {CONFIG.CANDLE_CLOSE_WINDOW_SEC}s na sluiting, Swing-bevestiging {CONFIG.MSTT_SWING_LENGTH} bars)")
    print(f"  COOLDOWN     : {CONFIG.COOLDOWN_SEC}s na close")
    print(f"  PARTIAL-TP   : {'AAN - ' + CONFIG.partial_tp_summary() if CONFIG.PARTIAL_TP_ENABLED else 'UIT'}")
    print(f"  RISK/trade   : {CONFIG.RISK_PER_TRADE_PCT*100:.2f}%")
    per_coin = CONFIG.RISK_PER_TRADE_PCT_PER_COIN
    print(f"  RISK-OVERRIDE: " +
          (", ".join(f"{c}={p*100:.2f}%" for c, p in per_coin.items()) if per_coin else "geen"))
    print(f"  Max posities : {CONFIG.MAX_POSITIONS}")
    print("=" * 70)

    # v189 STARTUP-FIX: state-file schoonmaken vóór startup.
    #  - CLEAN_STATE_ON_START=1: verwijder bot_state_mstt.json volledig
    #    (verse start, geen geadopteerde posities/balances).
    #  - Corrupt/onleesbare state-file: hernoem naar <state>.corrupt-<ts>
    #    zodat de bot altijd met een schone state start i.p.v. crasht.
    if _os_mod.environ.get("CLEAN_STATE_ON_START", "0").lower() in ("1", "true", "yes"):
        try:
            if os.path.exists(STATE_FILE):
                os.remove(STATE_FILE)
                print(f"  STATE-CLEAN  : {STATE_FILE} verwijderd (CLEAN_STATE_ON_START=1)")
        except Exception as _e:
            print(f"  STATE-CLEAN  : verwijderen mislukt: {_e}")
    else:
        try:
            if os.path.exists(STATE_FILE):
                with open(STATE_FILE, "r") as _f:
                    json.load(_f)
        except Exception:
            try:
                _bk = f"{STATE_FILE}.corrupt-{int(time.time())}"
                os.rename(STATE_FILE, _bk)
                print(f"  STATE-CLEAN  : corrupte state hernoemd naar {_bk} - frisse start")
            except Exception as _e:
                print(f"  STATE-CLEAN  : corrupte state kon niet weggezet worden: {_e}")

    bot = TradingBot(CONFIG)
    bot.start()
    app = create_dashboard(bot)

    print()
    print("=" * 70)
    print(f"  Dashboard draait op: http://{CONFIG.DASHBOARD_HOST}:{CONFIG.DASHBOARD_PORT}")
    print(f"  v172-pure: entry alleen op geldige driehoek-setup, pure RR-TP, dwingende zone-SL")
    print("=" * 70)
    print()

    try:
        app.run(host=CONFIG.DASHBOARD_HOST, port=CONFIG.DASHBOARD_PORT,
                debug=False, use_reloader=False)
    except KeyboardInterrupt:
        bot.stop()
        print("Shutdown.")


if __name__ == "__main__":
    main()
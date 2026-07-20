#!/usr/bin/env python3
"""
day_trading_assistant.py
========================
Pre-market intraday idea generator.

Runs before the US open (~05:30 PT / 08:30 ET), scans a universe of liquid
US stocks for pre-market gaps + volume, layers on catalyst and technical
signals, ranks the candidates, and produces 1-2 intraday trade *ideas* with
entry / stop / target / position sizing.

Output goes to a CSV file (always) and, optionally, to a Google Sheet.

⚠️  DISCLAIMER
This is an educational tool, NOT financial advice. It does not place trades.
Signals are heuristic and unvalidated. Trade at your own risk.

Configuration lives in a `.env` file (copy `.env.example` -> `.env`).
See README.md for setup.
"""

import os
import sys
import csv
import time
import random
import logging
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np
import requests
import pandas as pd
from dotenv import load_dotenv

# ──────────────────────────────────────────────────────────────────────────────
# 0️⃣  CONFIG & CONSTANTS  (env-driven; safe defaults)
# ──────────────────────────────────────────────────────────────────────────────
load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("day_trading_assistant")


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _get_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, default)))
    except (TypeError, ValueError):
        return default


# --- API keys (only POLYGON_KEY is required) ---
POLYGON_KEY = os.getenv("POLYGON_KEY")
FINNHUB_KEY = os.getenv("FINNHUB_KEY")

# --- Output config ---
ENABLE_GSHEET = os.getenv("ENABLE_GSHEET", "false").strip().lower() in ("1", "true", "yes")
SHEET_ID = os.getenv("SHEET_ID", "").strip()
SHEET_TAB = os.getenv("SHEET_TAB", "signals").strip()
GCREDS_FILE = os.getenv("GCREDS_FILE", "creds.json").strip()
CSV_OUTPUT = os.getenv("CSV_OUTPUT", "signals.csv").strip()

# --- Strategy parameters ---
BUYING_POWER = _get_float("BUYING_POWER", 1_500)   # USD total capital
MAX_TRADES = _get_int("MAX_TRADES", 2)             # how many setups to output
VOL_MIN = _get_float("VOL_MIN", 100_000)           # min pre-market shares
GAP_MIN = _get_float("GAP_MIN", 0.5)               # min % gap vs prev close
PRICE_MIN = _get_float("PRICE_MIN", 5)             # liquidity guard-rails
PRICE_MAX = _get_float("PRICE_MAX", 500)
MAX_POSITION_SIZE = _get_float("MAX_POSITION_SIZE", 0.6)  # max % of capital per trade
RISK_PER_TRADE = _get_float("RISK_PER_TRADE", 0.02)      # max % of capital risked/trade

# --- Rate limiting (defaults tuned for Polygon free tier: 5 calls/min) ---
POLYGON_CALLS_PER_MINUTE = _get_int("POLYGON_CALLS_PER_MINUTE", 5)
FINNHUB_CALLS_PER_MINUTE = _get_int("FINNHUB_CALLS_PER_MINUTE", 60)
API_RETRY_ATTEMPTS = _get_int("API_RETRY_ATTEMPTS", 3)
BASE_DELAY = _get_float("BASE_DELAY", 1.0)

# --- Ranking weights ---
W_PREMK_GAP = 1.5
W_VOLUME = 1.0
W_CATALYST = 2.0
W_VOLATILITY = -0.5
W_TECHNICAL = 1.2

# --- Universe (override via UNIVERSE env: comma-separated tickers) ---
DEFAULT_UNIVERSE = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "TSLA", "META", "NVDA", "NFLX", "AMD", "BABA",
    "SPY", "QQQ", "IWM", "DIA", "SOXL", "TQQQ", "SPXL", "ARKK", "XLF", "GLD",
    "PLTR", "NIO", "RIVN", "LCID", "AMC", "GME", "BB", "SOFI", "F", "GE",
    "BAC", "WFC", "JPM", "C", "KO", "PEP", "JNJ", "PFE", "DIS", "PYPL",
    "ADBE", "CRM", "ORCL", "INTC", "CSCO", "IBM", "UBER", "LYFT", "COIN", "SHOP",
]
_universe_env = os.getenv("UNIVERSE", "").strip()
UNIVERSE = (
    [t.strip().upper() for t in _universe_env.split(",") if t.strip()]
    if _universe_env
    else DEFAULT_UNIVERSE
)

# ──────────────────────────────────────────────────────────────────────────────
# 1️⃣  RATE-LIMITED API HELPERS
# ──────────────────────────────────────────────────────────────────────────────
class RateLimiter:
    """Simple minimum-interval limiter."""

    def __init__(self, calls_per_minute: int):
        self.min_interval = 60.0 / max(calls_per_minute, 1)
        self.last_call = 0.0

    def wait(self):
        elapsed = time.time() - self.last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self.last_call = time.time()


polygon_limiter = RateLimiter(POLYGON_CALLS_PER_MINUTE)
finnhub_limiter = RateLimiter(FINNHUB_CALLS_PER_MINUTE)


def retry_with_backoff(func, max_retries: int = API_RETRY_ATTEMPTS):
    """Retry a callable with exponential backoff + jitter."""
    for attempt in range(max_retries):
        try:
            return func()
        except requests.exceptions.RequestException as exc:
            resp = getattr(exc, "response", None)
            if resp is not None and 400 <= resp.status_code < 500 and resp.status_code != 429:
                raise  # permanent (auth/plan) error: do not retry
            if attempt == max_retries - 1:
                raise
            wait_time = BASE_DELAY * (2 ** attempt) + random.uniform(0, 1)
            logger.warning("API call failed, retrying in %.2fs: %s", wait_time, exc)
            time.sleep(wait_time)
    return None


def polygon_get(endpoint: str, params: Optional[dict] = None) -> dict:
    """Rate-limited Polygon REST GET with retry logic."""
    if not POLYGON_KEY:
        raise RuntimeError("POLYGON_KEY is not set. Add it to your .env file.")
    polygon_limiter.wait()

    def make_request():
        url = f"https://api.massive.com{endpoint}"
        params_copy = dict(params or {})
        params_copy["apiKey"] = POLYGON_KEY
        response = requests.get(url, params=params_copy, timeout=15)
        if response.status_code == 429:
            logger.warning("Rate limit hit for: %s (waiting 60s)", endpoint)
            time.sleep(60)
            raise requests.exceptions.RequestException("Rate limit exceeded")
        response.raise_for_status()
        return response.json()

    return retry_with_backoff(make_request)


def finnhub_get(endpoint: str, params: Optional[dict] = None) -> dict:
    """Rate-limited Finnhub REST GET with retry logic."""
    if not FINNHUB_KEY:
        raise requests.exceptions.RequestException("FINNHUB_KEY not set")
    finnhub_limiter.wait()

    def make_request():
        url = f"https://finnhub.io/api/v1/{endpoint}"
        params_copy = dict(params or {})
        params_copy["token"] = FINNHUB_KEY
        response = requests.get(url, params=params_copy, timeout=15)
        response.raise_for_status()
        return response.json()

    return retry_with_backoff(make_request)


def get_trading_date() -> str:
    """Most recent trading date (skips weekends) for previous-close data."""
    today = date.today()
    if today.weekday() == 5:        # Saturday -> Friday
        delta = 1
    elif today.weekday() == 6:      # Sunday -> Friday
        delta = 2
    elif today.weekday() == 0:      # Monday -> Friday
        delta = 3
    else:
        delta = 1
    return (today - timedelta(days=delta)).strftime("%Y-%m-%d")


# ──────────────────────────────────────────────────────────────────────────────
# 2️⃣  PRE-MARKET SCANNER
# ──────────────────────────────────────────────────────────────────────────────
def get_previous_close_data() -> pd.DataFrame:
    """Previous-close data for the whole market, filtered to our universe."""
    prev_day = get_trading_date()
    logger.info("Fetching previous-close data for %s", prev_day)
    try:
        grouped = polygon_get(f"/v2/aggs/grouped/locale/us/market/stocks/{prev_day}")
    except Exception as exc:
        logger.error("Error fetching grouped daily data: %s", exc)
        return pd.DataFrame()

    if not grouped.get("results"):
        logger.error("No grouped daily data received for %s", prev_day)
        return pd.DataFrame()

    df = pd.DataFrame(grouped["results"])
    df = df[df["T"].isin(UNIVERSE)]
    if df.empty:
        return df
    return df[["T", "c", "v", "h", "l"]].rename(
        columns={"T": "ticker", "c": "prev_close", "v": "prev_volume",
                 "h": "prev_high", "l": "prev_low"}
    )


def get_premarket_data(ticker: str, trading_date: str) -> Optional[Dict]:
    """Aggregate pre-market (04:00-09:30 ET) metrics for one ticker."""
    try:
        bars = polygon_get(
            f"/v2/aggs/ticker/{ticker}/range/1/minute/{trading_date}/{trading_date}",
            {"adjusted": "true", "limit": 50000},
        )
    except Exception as exc:
        logger.warning("Error fetching pre-market data for %s: %s", ticker, exc)
        return None

    if not bars.get("results"):
        return None

    df = pd.DataFrame(bars["results"])
    df["ts"] = pd.to_datetime(df["t"], unit="ms", utc=True).dt.tz_convert("US/Eastern")

    pre_start = datetime.strptime("04:00", "%H:%M").time()
    pre_end = datetime.strptime("09:30", "%H:%M").time()
    pre = df[(df["ts"].dt.time >= pre_start) & (df["ts"].dt.time < pre_end)]
    if pre.empty:
        return None

    return {
        "ticker": ticker,
        "premkt_px": float(pre.iloc[-1]["c"]),
        "premkt_high": float(pre["h"].max()),
        "premkt_low": float(pre["l"].min()),
        "premkt_vol": float(pre["v"].sum()),
        "premkt_bars": int(len(pre)),
    }


def premarket_movers() -> pd.DataFrame:
    """Scan the universe for liquid pre-market gappers."""
    logger.info("Starting pre-market scan of %d symbols...", len(UNIVERSE))

    prev_close_df = get_previous_close_data()
    if prev_close_df.empty:
        logger.error("No previous-close data available; aborting scan.")
        return pd.DataFrame()

    today = date.today().strftime("%Y-%m-%d")
    movers: List[Dict] = []

    for ticker in UNIVERSE:
        prev_row = prev_close_df[prev_close_df["ticker"] == ticker]
        if prev_row.empty:
            continue
        prev_close = float(prev_row["prev_close"].iloc[0])
        if prev_close <= 0:
            continue

        pm = get_premarket_data(ticker, today)
        if not pm:
            continue

        gap = (pm["premkt_px"] - prev_close) / prev_close * 100
        if (pm["premkt_vol"] >= VOL_MIN
                and abs(gap) >= GAP_MIN
                and PRICE_MIN <= pm["premkt_px"] <= PRICE_MAX):
            movers.append({
                "ticker": ticker,
                "premkt_px": pm["premkt_px"],
                "premkt_gap": gap,
                "premkt_vol": pm["premkt_vol"],
                "prev_close": prev_close,
                "premkt_high": pm["premkt_high"],
                "premkt_low": pm["premkt_low"],
            })
            logger.info("%s: gap %.2f%%, vol %s", ticker, gap, f"{pm['premkt_vol']:,.0f}")

    logger.info("Found %d pre-market movers.", len(movers))
    return pd.DataFrame(movers)


# ──────────────────────────────────────────────────────────────────────────────
# 3️⃣  CATALYST DETECTION  (degrades gracefully on free / missing keys)
# ──────────────────────────────────────────────────────────────────────────────
def has_catalyst(ticker: str) -> Tuple[bool, str]:
    """Check earnings / rating changes / news. Returns (bool, description)."""
    if not FINNHUB_KEY:
        return False, "none (no FINNHUB_KEY)"

    catalysts: List[str] = []
    today = date.today().isoformat()

    # Earnings in the next week (premium endpoint on free tier -> may be empty)
    try:
        earnings = finnhub_get("calendar/earnings", {
            "symbol": ticker,
            "from": today,
            "to": (date.today() + timedelta(days=7)).isoformat(),
        })
        if isinstance(earnings, dict) and earnings.get("earningsCalendar"):
            catalysts.append("earnings")
    except Exception as exc:
        logger.debug("earnings check failed for %s: %s", ticker, exc)

    # Rating changes in the last 3 days (premium on free tier)
    try:
        upgrades = finnhub_get("stock/upgrade-downgrade", {
            "symbol": ticker,
            "from": (date.today() - timedelta(days=3)).isoformat(),
        })
        if upgrades:
            catalysts.append("rating_change")
    except Exception as exc:
        logger.debug("upgrade check failed for %s: %s", ticker, exc)

    # Recent news (free tier). NOTE: Finnhub expects YYYY-MM-DD, not timestamps.
    try:
        news = finnhub_get("company-news", {
            "symbol": ticker,
            "from": (date.today() - timedelta(days=1)).isoformat(),
            "to": today,
        })
        if isinstance(news, list) and len(news) > 5:
            catalysts.append("news")
    except Exception as exc:
        logger.debug("news check failed for %s: %s", ticker, exc)

    return bool(catalysts), ", ".join(catalysts) if catalysts else "none"


# ──────────────────────────────────────────────────────────────────────────────
# 4️⃣  TECHNICAL ANALYSIS
# ──────────────────────────────────────────────────────────────────────────────
def fetch_bars(ticker: str, days: int = 10, timespan: str = "5") -> pd.DataFrame:
    """Fetch recent intraday bars (default 5-min) and keep market hours."""
    to_date = date.today().strftime("%Y-%m-%d")
    from_date = (date.today() - timedelta(days=days + 5)).strftime("%Y-%m-%d")
    try:
        bars = polygon_get(
            f"/v2/aggs/ticker/{ticker}/range/{timespan}/minute/{from_date}/{to_date}",
            {"adjusted": "true", "limit": 50000},
        )
    except Exception as exc:
        logger.error("Error fetching bars for %s: %s", ticker, exc)
        return pd.DataFrame()

    if not bars.get("results"):
        return pd.DataFrame()

    df = pd.DataFrame(bars["results"])
    df["datetime"] = pd.to_datetime(df["t"], unit="ms", utc=True).dt.tz_convert("US/Eastern")
    df.set_index("datetime", inplace=True)
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    market_hours = df.between_time("09:30", "16:00")
    return market_hours if not market_hours.empty else df


# --- Pure pandas/numpy indicator implementations (no external TA library) ----
# Kept dependency-free on purpose: pandas_ta's stable release was pulled from
# PyPI and newer versions need Python 3.12+, which made it a portability trap
# for a package meant to be shared across many machines.

def _ema(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(span=length, adjust=False).mean()


def _rsi(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    # Wilder's smoothing (RMA)
    avg_gain = gain.ewm(alpha=1 / length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _atr(high: pd.Series, low: pd.Series, close: pd.Series, length: int = 14) -> pd.Series:
    """Average True Range in PRICE units (Wilder's smoothing)."""
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / length, adjust=False).mean()


def _vwap_daily(df: pd.DataFrame) -> pd.Series:
    """Session-anchored VWAP (resets each trading day)."""
    typical = (df["high"] + df["low"] + df["close"]) / 3
    tp_vol = typical * df["volume"]
    day = df.index.date
    cum_tp_vol = tp_vol.groupby(day).cumsum()
    cum_vol = df["volume"].groupby(day).cumsum().replace(0, np.nan)
    return cum_tp_vol / cum_vol


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Add VWAP, RSI, EMAs, MACD, ATR + a normalized technical score."""
    if df.empty or len(df) < 20:
        return df
    try:
        df["VWAP_D"] = _vwap_daily(df)
        df["RSI_14"] = _rsi(df["close"], 14)
        df["EMA_9"] = _ema(df["close"], 9)
        df["EMA_21"] = _ema(df["close"], 21)

        ema_fast = _ema(df["close"], 12)
        ema_slow = _ema(df["close"], 26)
        df["macd"] = ema_fast - ema_slow
        df["macd_signal"] = _ema(df["macd"], 9)
        df["macd_histogram"] = df["macd"] - df["macd_signal"]

        df["atr"] = _atr(df["high"], df["low"], df["close"], 14)        # price units
        df["atr_pct"] = df["atr"] / df["close"]                          # fraction of price

        df = calculate_technical_score(df)
    except Exception as exc:
        logger.error("Error computing indicators: %s", exc)
    return df


def _last(df: pd.DataFrame, col: str, default=None):
    """Safe accessor for the last value of a column."""
    if col in df.columns and not df[col].dropna().empty:
        return df[col].dropna().iloc[-1]
    return default


def calculate_technical_score(df: pd.DataFrame) -> pd.DataFrame:
    """0-1 technical strength score from a handful of confirmations."""
    if df.empty:
        return df
    score = 0
    rsi = _last(df, "RSI_14")
    if rsi is not None and 30 <= rsi <= 70:
        score += 1
    if _last(df, "macd") is not None and _last(df, "macd_signal") is not None:
        if _last(df, "macd") > _last(df, "macd_signal"):
            score += 1
    if _last(df, "EMA_9") is not None and df["close"].iloc[-1] > _last(df, "EMA_9"):
        score += 1
    if _last(df, "VWAP_D") is not None and df["close"].iloc[-1] > _last(df, "VWAP_D"):
        score += 1
    if len(df) > 10:
        avg_vol = df["volume"].rolling(10).mean().iloc[-1]
        if pd.notna(avg_vol) and df["volume"].iloc[-1] > avg_vol * 1.5:
            score += 1
    df["technical_score"] = score / 5
    return df


# ──────────────────────────────────────────────────────────────────────────────
# 5️⃣  SCORING & POSITION SIZING
# ──────────────────────────────────────────────────────────────────────────────
def score_ticker(rec: dict, df: pd.DataFrame) -> float:
    vol_score = min(rec["premkt_vol"] / 1_000_000, 5) / 5
    gap_score = min(abs(rec["premkt_gap"]), 10) / 10

    atr_pct = 0.0
    atr_val = _last(df, "atr_pct")
    if atr_val is not None:
        atr_pct = atr_val * 100
    volatility_penalty = min(atr_pct / 5, 1)

    technical_score = _last(df, "technical_score", 0) if not df.empty else 0
    catalyst_boost = 1 if rec.get("catalyst", False) else 0

    score = (
        gap_score * W_PREMK_GAP
        + vol_score * W_VOLUME
        + catalyst_boost * W_CATALYST
        + technical_score * W_TECHNICAL
        - volatility_penalty * abs(W_VOLATILITY)
    )
    return max(score, 0)


def build_trade_plan(ticker: str, df: pd.DataFrame, rec: dict) -> Optional[dict]:
    """Entry/stop/target + risk-based sizing for one candidate."""
    if df.empty:
        return None

    last_close = float(df["close"].iloc[-1])
    premkt_px = rec["premkt_px"]
    gap = rec["premkt_gap"]

    vwap = _last(df, "VWAP_D", last_close)
    rsi = _last(df, "RSI_14", 50)
    tech_score = _last(df, "technical_score", 0.5)

    # Directional bias from a small signal vote
    bull, bear = 0, 0
    if gap > 0:
        bull += 1
    else:
        bear += 1
    if last_close > vwap:
        bull += 1
    else:
        bear += 1
    if rsi < 30:
        bull += 1
    elif rsi > 70:
        bear += 1
    if tech_score > 0.6:
        bull += 1
    elif tech_score < 0.4:
        bear += 1
    side = "LONG" if bull > bear else "SHORT"

    atr = _last(df, "atr", last_close * 0.02)   # price units
    if atr is None or atr <= 0:
        atr = last_close * 0.02

    if side == "LONG":
        entry = min(vwap * 1.01, premkt_px * 1.02) if gap > 0 else max(vwap, premkt_px * 1.01)
        stop = entry - atr * 2
        target = entry + atr * 3
    else:
        entry = max(vwap * 0.99, premkt_px * 0.98) if gap < 0 else min(vwap, premkt_px * 0.99)
        stop = entry + atr * 2
        target = entry - atr * 3

    risk_per_share = abs(entry - stop)
    max_loss = BUYING_POWER * RISK_PER_TRADE
    shares_by_risk = max_loss / risk_per_share if risk_per_share > 0 else 0
    # Cap each position so MAX_TRADES full positions can't exceed 100% of capital
    per_trade_cap = min(MAX_POSITION_SIZE, 1.0 / MAX_TRADES)
    shares_by_size = (BUYING_POWER * per_trade_cap) / entry if entry > 0 else 0
    shares = max(int(min(shares_by_risk, shares_by_size)), 1)

    risk_amount = shares * risk_per_share
    reward_amount = shares * abs(target - entry)
    rr_ratio = reward_amount / risk_amount if risk_amount > 0 else 0

    return {
        "date": date.today().isoformat(),
        "ticker": ticker,
        "side": side,
        "entry": round(entry, 2),
        "stop": round(stop, 2),
        "target": round(target, 2),
        "shares": shares,
        "position_size": round(shares * entry, 2),
        "risk_amount": round(risk_amount, 2),
        "reward_amount": round(reward_amount, 2),
        "rr_ratio": round(rr_ratio, 2),
        "score": round(rec.get("score", 0), 3),
        "gap": round(gap, 2),
        "catalyst": rec.get("catalyst_desc", "none"),
        "notes": f"Gap {gap:.1f}%, Vol {rec['premkt_vol']:,.0f}, RR {rr_ratio:.1f}:1",
    }


# ──────────────────────────────────────────────────────────────────────────────
# 6️⃣  OUTPUT: CSV (always) + Google Sheets (optional)
# ──────────────────────────────────────────────────────────────────────────────
SHEET_HEADERS = [
    "Date", "Ticker", "Side", "Entry", "Stop", "Target", "Shares",
    "Position_Size", "Risk_Amount", "Reward_Amount", "RR_Ratio", "Score",
    "Gap", "Catalyst", "Notes",
]


def _plan_to_row(plan: dict) -> list:
    return [
        plan["date"], plan["ticker"], plan["side"], plan["entry"], plan["stop"],
        plan["target"], plan["shares"], plan["position_size"], plan["risk_amount"],
        plan["reward_amount"], plan["rr_ratio"], plan["score"], plan["gap"],
        plan["catalyst"], plan["notes"],
    ]


def write_csv(plans: List[dict], path: str = CSV_OUTPUT) -> None:
    """Append trade plans to a CSV, writing a header if the file is new."""
    new_file = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="") as fh:
        writer = csv.writer(fh)
        if new_file:
            writer.writerow(SHEET_HEADERS)
        for plan in plans:
            writer.writerow(_plan_to_row(plan))
    logger.info("Wrote %d plan(s) to %s", len(plans), path)


def write_gsheet(plans: List[dict]) -> bool:
    """Append plans to Google Sheets. Returns True on success."""
    if not SHEET_ID:
        logger.warning("ENABLE_GSHEET is true but SHEET_ID is empty; skipping.")
        return False
    try:
        import gspread  # imported lazily so CSV-only users need no gspread creds
    except Exception as exc:
        logger.error("gspread not installed: %s", exc)
        return False

    try:
        # Credentials: prefer inline JSON in env, else the creds file.
        creds_json = os.getenv("GOOGLE_SHEETS_CREDS")
        if creds_json:
            import json
            client = gspread.service_account_from_dict(json.loads(creds_json))
        elif os.path.exists(GCREDS_FILE):
            client = gspread.service_account(filename=GCREDS_FILE)
        else:
            logger.error("No Google credentials found (GOOGLE_SHEETS_CREDS env or %s).", GCREDS_FILE)
            return False

        sheet = client.open_by_key(SHEET_ID)
        try:
            ws = sheet.worksheet(SHEET_TAB)
        except gspread.WorksheetNotFound:
            ws = sheet.add_worksheet(title=SHEET_TAB, rows=1000, cols=len(SHEET_HEADERS))
            ws.append_row(SHEET_HEADERS, value_input_option="USER_ENTERED")

        for plan in plans:
            ws.append_row(_plan_to_row(plan), value_input_option="USER_ENTERED")
        logger.info("Wrote %d plan(s) to Google Sheet tab '%s'.", len(plans), SHEET_TAB)
        return True
    except Exception as exc:
        logger.error("Error writing to Google Sheets: %s", exc)
        return False


def print_plans(plans: List[dict]) -> None:
    print("\n" + "=" * 72)
    print("TRADE IDEAS  (educational — not financial advice)")
    print("=" * 72)
    for i, p in enumerate(plans, 1):
        print(f"\n📈 IDEA {i}: {p['ticker']}  [{p['side']}]")
        print(f"   Entry ${p['entry']}  Stop ${p['stop']}  Target ${p['target']}")
        print(f"   Shares {p['shares']}  Position ${p['position_size']}  "
              f"Risk ${p['risk_amount']}  R/R {p['rr_ratio']}:1")
        print(f"   Score {p['score']}  Catalyst: {p['catalyst']}")
        print(f"   {p['notes']}")


# ──────────────────────────────────────────────────────────────────────────────
# 7️⃣  MAIN
# ──────────────────────────────────────────────────────────────────────────────
def main() -> None:
    logger.info("=" * 60)
    logger.info("Day Trading Assistant — starting")
    logger.info("=" * 60)

    if not POLYGON_KEY:
        logger.error("POLYGON_KEY is not set. Copy .env.example to .env and add your key.")
        sys.exit(1)

    movers_df = premarket_movers()
    if movers_df.empty:
        logger.warning("No pre-market movers matched the filters. "
                       "(Markets closed? Run during/after pre-market on a weekday, "
                       "or loosen GAP_MIN / VOL_MIN in .env.)")
        return

    candidates: List[dict] = []
    for _, row in movers_df.iterrows():
        ticker = row["ticker"]
        logger.info("Analyzing %s ...", ticker)
        has_cat, cat_desc = has_catalyst(ticker)
        bars = fetch_bars(ticker, days=10)
        if not bars.empty:
            bars = compute_indicators(bars)
        rec = row.to_dict()
        rec["catalyst"] = has_cat
        rec["catalyst_desc"] = cat_desc
        rec["bars"] = bars
        rec["score"] = score_ticker(rec, bars)
        candidates.append(rec)
        logger.info("%s: score=%.2f catalyst=%s", ticker, rec["score"], cat_desc)

    candidates.sort(key=lambda x: x["score"], reverse=True)
    top = candidates[:MAX_TRADES]

    plans = [p for rec in top if (p := build_trade_plan(rec["ticker"], rec["bars"], rec))]
    if not plans:
        logger.warning("No viable trade plans generated.")
        return

    print_plans(plans)
    write_csv(plans)
    if ENABLE_GSHEET:
        write_gsheet(plans)

    total_capital = sum(p["position_size"] for p in plans)
    total_risk = sum(p["risk_amount"] for p in plans)
    avg_rr = sum(p["rr_ratio"] for p in plans) / len(plans)
    print("\n📊 SUMMARY")
    print(f"   Capital used: ${total_capital:,.2f} / ${BUYING_POWER:,.0f}")
    print(f"   Total risk:   ${total_risk:,.2f} ({total_risk / BUYING_POWER * 100:.1f}% of capital)")
    print(f"   Avg R/R:      {avg_rr:.2f}:1   Ideas: {len(plans)}")
    print("=" * 72)
    logger.info("Done.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Interrupted by user.")
    except Exception as exc:
        logger.error("Fatal error: %s", exc)
        raise

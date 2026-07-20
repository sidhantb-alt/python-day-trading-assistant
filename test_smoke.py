#!/usr/bin/env python3
"""
Offline smoke tests — no API keys, no network required.

Verifies the module imports cleanly and that the pure-logic functions
(indicators, scoring, trade-plan sizing) behave on synthetic data.

Run:  python test_smoke.py   (or:  pytest -q)
"""
import numpy as np
import pandas as pd

import day_trading_assistant as dta


def _synthetic_bars(n: int = 120) -> pd.DataFrame:
    """A rising 5-min series with OHLCV, indexed by ET timestamps."""
    idx = pd.date_range("2025-01-02 09:30", periods=n, freq="5min", tz="US/Eastern")
    close = np.linspace(100, 110, n) + np.random.default_rng(0).normal(0, 0.2, n)
    df = pd.DataFrame({
        "open": close - 0.1,
        "high": close + 0.3,
        "low": close - 0.3,
        "close": close,
        "volume": np.random.default_rng(1).integers(10_000, 50_000, n),
    }, index=idx)
    return df


def test_trading_date_is_weekday():
    d = dta.get_trading_date()
    assert pd.Timestamp(d).weekday() < 5, "previous trading date should be a weekday"


def test_indicators_and_plan():
    bars = dta.compute_indicators(_synthetic_bars())
    assert "RSI_14" in bars.columns
    assert "VWAP_D" in bars.columns
    assert "technical_score" in bars.columns

    rec = {
        "ticker": "TEST",
        "premkt_px": 109.5,
        "premkt_gap": 3.2,
        "premkt_vol": 750_000,
        "catalyst": True,
        "catalyst_desc": "news",
    }
    rec["score"] = dta.score_ticker(rec, bars)
    assert rec["score"] >= 0

    plan = dta.build_trade_plan("TEST", bars, rec)
    assert plan is not None
    assert plan["side"] in ("LONG", "SHORT")
    assert plan["shares"] >= 1
    # Risk must never exceed the configured per-trade budget (+1% rounding slack)
    assert plan["risk_amount"] <= dta.BUYING_POWER * dta.RISK_PER_TRADE + 1
    # Stop and target sit on opposite sides of entry
    if plan["side"] == "LONG":
        assert plan["stop"] < plan["entry"] < plan["target"]
    else:
        assert plan["target"] < plan["entry"] < plan["stop"]


def test_empty_inputs_are_safe():
    empty = pd.DataFrame()
    assert dta.compute_indicators(empty).empty
    assert dta.build_trade_plan("X", empty, {"premkt_px": 1, "premkt_gap": 0,
                                             "premkt_vol": 0}) is None


if __name__ == "__main__":
    test_trading_date_is_weekday()
    test_indicators_and_plan()
    test_empty_inputs_are_safe()
    print("✅ All smoke tests passed.")

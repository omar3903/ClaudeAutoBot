"""Vectorised technical indicators.

Every function takes pandas Series / DataFrames and returns the same. OHLCV
frames have lowercase ``open, high, low, close, volume`` columns and a
tz-aware DatetimeIndex. Pure pandas / numpy - no TA-Lib.
"""

from __future__ import annotations

import math
from typing import Tuple

import numpy as np
import pandas as pd

_NY = "America/New_York"


# ---- averages and oscillators -------------------------------------------- #
def sma(s: pd.Series, length: int) -> pd.Series:
    return s.rolling(length, min_periods=length).mean()


def ema(s: pd.Series, length: int) -> pd.Series:
    return s.ewm(span=length, adjust=False, min_periods=length).mean()


def _smooth(columns: dict, length: int) -> np.ndarray:
    """Wilder's smoothing of several columns at once."""
    return pd.DataFrame(columns).ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean().to_numpy()


def rsi(close: pd.Series, length: int = 14) -> pd.Series:
    """Wilder's RSI."""
    x = close.to_numpy(float)
    delta = np.full(len(x), np.nan)
    delta[1:] = x[1:] - x[:-1]
    s = _smooth({"up": np.clip(delta, 0.0, None), "down": -np.clip(delta, None, 0.0)}, length)
    up, down = s[:, 0], s[:, 1]
    with np.errstate(divide="ignore", invalid="ignore"):
        out = 100.0 - 100.0 / (1.0 + up / np.where(down == 0, np.nan, down))
    return pd.Series(np.where((down == 0) | np.isnan(out), 100.0, out), index=close.index, name=close.name)


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    signal_line = line.ewm(span=signal, adjust=False).mean()
    return pd.DataFrame({"macd": line, "signal": signal_line, "hist": line - signal_line})


# ---- range and volatility -------------------------------------------------- #
def true_range(df: pd.DataFrame) -> pd.Series:
    high, low, close = (df[c].to_numpy(float) for c in ("high", "low", "close"))
    prev = np.full(len(close), np.nan)
    prev[1:] = close[:-1]
    return pd.Series(np.fmax(high - low, np.fmax(np.abs(high - prev), np.abs(low - prev))), index=df.index)


def atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()


def bollinger(close: pd.Series, length: int = 20, mult: float = 2.0) -> pd.DataFrame:
    mid = sma(close, length)
    std = close.rolling(length, min_periods=length).std(ddof=0)
    upper, lower = mid + mult * std, mid - mult * std
    return pd.DataFrame({"mid": mid, "upper": upper, "lower": lower,
                         "pct_b": (close - lower) / (upper - lower).replace(0.0, np.nan)})


def keltner(df: pd.DataFrame, length: int = 20, mult: float = 1.5, atr_len: int = 20) -> pd.DataFrame:
    mid = ema(df["close"], length)
    band = atr(df, atr_len)
    return pd.DataFrame({"mid": mid, "upper": mid + mult * band, "lower": mid - mult * band})


def adx(df: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    high, low = df["high"].to_numpy(float), df["low"].to_numpy(float)
    up, down = np.full(len(high), np.nan), np.full(len(low), np.nan)
    up[1:], down[1:] = high[1:] - high[:-1], low[:-1] - low[1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        s = _smooth({"plus": np.where((up > down) & (up > 0), up, 0.0),
                     "minus": np.where((down > up) & (down > 0), down, 0.0), "tr": true_range(df).to_numpy()}, length)
        tr = np.where(s[:, 2] == 0, np.nan, s[:, 2])
        plus_di, minus_di = 100.0 * s[:, 0] / tr, 100.0 * s[:, 1] / tr
        total = np.where(plus_di + minus_di == 0, np.nan, plus_di + minus_di)
        dx = 100.0 * np.abs(plus_di - minus_di) / total
    return pd.DataFrame({"adx": _smooth({"dx": dx}, length)[:, 0], "plus_di": plus_di, "minus_di": minus_di}, index=df.index)


def beta(asset_close: pd.Series, market_close: pd.Series, sessions: int = 252) -> float:
    """Sensitivity of the asset's daily returns to the market's."""
    returns = pd.concat([asset_close.pct_change(), market_close.pct_change()], axis=1,
                        join="inner").dropna().tail(sessions)
    if len(returns) < 60:
        return math.nan
    variance = returns.iloc[:, 1].var()
    return float(returns.cov().iloc[0, 1] / variance) if variance else math.nan


# ---- intraday -------------------------------------------------------------- #
def _ny_clock(index: pd.DatetimeIndex) -> Tuple[np.ndarray, np.ndarray]:
    """Each bar's New York day and minute of the day, as numbers (index.date builds a Python object per bar)."""
    local = index.tz_convert(_NY).tz_localize(None).to_numpy()
    day = local.astype("datetime64[D]")
    return day.astype(np.int64), (local - day).astype("timedelta64[m]").astype(np.int64)


def session_vwap(df: pd.DataFrame) -> pd.Series:
    """Volume-weighted average price, reset at each session."""
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    day, _ = _ny_clock(df.index)
    pv = (typical * df["volume"]).groupby(day).cumsum()
    volume = df["volume"].groupby(day).cumsum()
    return pv / volume.where(volume != 0.0)


def opening_range(df: pd.DataFrame, minutes: int = 15) -> pd.DataFrame:
    """Each session's first-``minutes`` high and low, aligned to every bar."""
    day, minute = _ny_clock(df.index)
    in_range = (minute >= 570) & (minute < 570 + minutes)
    return pd.DataFrame({
        "or_high": df["high"].where(in_range).groupby(day).transform("max").ffill(),
        "or_low": df["low"].where(in_range).groupby(day).transform("min").ffill(),
    }, index=df.index)


def rel_volume_intraday(intraday: pd.DataFrame, lookback_days: int = 20) -> float:
    """Today's volume so far against the average volume by the same time of
    day over recent sessions. Above 1 means unusually active.

    The newest candle is taken as the one still printing, as the setups take it: it holds only the
    seconds since it began, so both sides are measured through today's last closed candle - today's
    closed candles against each earlier session's candles up to the same start. Counting it would
    read a normal stock as quiet just after every close."""
    day, minute = _ny_clock(intraday.index)
    volume = intraday["volume"].to_numpy(dtype=float)
    today = day == day[-1]
    today[-1] = False                       # the candle still printing
    if not today.any():
        return 1.0
    earlier = (day != day[-1]) & (minute <= minute[today].max())
    by_session = pd.Series(volume[earlier]).groupby(day[earlier]).sum()
    by_session = by_session[by_session > 0].tail(lookback_days)
    if by_session.empty:
        return 1.0
    return float(volume[today].sum() / by_session.mean())


# ---- momentum structure and divergence (Murphy) ------------------------------ #
def consecutive_run(close: pd.Series) -> int:
    """Signed length of the current run of higher (+) or lower (-) closes.
    Aziz's reversal setups key off five or more candles one way."""
    n = 0
    for x in close.diff().to_numpy()[::-1]:
        if x > 0 and n >= 0:
            n += 1
        elif x < 0 and n <= 0:
            n -= 1
        else:
            break
    return n


def _last_two_extremes(series: pd.Series, lookback: int, want_high: bool):
    arr = series.tail(lookback).to_numpy()
    if len(arr) < 6:
        return None
    pick = np.max if want_high else np.min
    idx = [i for i in range(2, len(arr) - 2) if arr[i] == pick(arr[i - 2:i + 3])]
    return (float(arr[idx[-2]]), float(arr[idx[-1]])) if len(idx) >= 2 else None


def rsi_divergence(close: pd.Series, rsi_series: pd.Series, lookback: int = 40) -> str:
    """'bullish' = price made a lower low but the oscillator a higher low;
    'bearish' = price a higher high, the oscillator a lower high; else ''."""
    p_low, r_low = _last_two_extremes(close, lookback, False), _last_two_extremes(rsi_series, lookback, False)
    if p_low and r_low and p_low[1] < p_low[0] and r_low[1] > r_low[0]:
        return "bullish"
    p_hi, r_hi = _last_two_extremes(close, lookback, True), _last_two_extremes(rsi_series, lookback, True)
    if p_hi and r_hi and p_hi[1] > p_hi[0] and r_hi[1] < r_hi[0]:
        return "bearish"
    return ""


def macd_divergence(close: pd.Series, lookback: int = 40) -> str:
    return rsi_divergence(close, macd(close)["hist"], lookback)

"""Tính chỉ báo và sinh tín hiệu đa điều kiện (dùng chung cho live, paper và backtest).

Nguyên tắc:
- Chỉ dùng nến ĐÃ ĐÓNG. Mọi chỉ báo là nhân quả (không nhìn tương lai).
- Bộ lọc bắt buộc (hard filters): xu hướng khung lớn, có trigger, RSI không quá đà, ATR hợp lý.
- Điểm (score): cộng trọng số các điều kiện xác nhận, chuẩn hóa về 0..1.
  Điều kiện thiếu dữ liệu (ví dụ OI lịch sử) bị bỏ khỏi mẫu số, không bị coi là fail.
"""
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from config import Params


@dataclass
class Signal:
    symbol: str
    side: str            # "long" | "short"
    ts: pd.Timestamp     # thời điểm mở của nến tín hiệu
    price: float         # giá đóng nến tín hiệu
    atr: float
    sl: float
    tp: float
    score: float
    conds: dict = field(default_factory=dict)
    qv: float = 0.0          # khối lượng 24h (USDT) của token
    tier: str = ""           # bậc thanh khoản L1/L2/L3
    slip: "float | None" = None  # slippage áp dụng cho token này


def _wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1 / n, adjust=False).mean()


def add_features(df: pd.DataFrame, p: Params) -> pd.DataFrame:
    df = df.copy()
    c, h, l = df["close"], df["high"], df["low"]
    df["ema_f"] = c.ewm(span=p.ema_fast, adjust=False).mean()
    df["ema_s"] = c.ewm(span=p.ema_slow, adjust=False).mean()

    d = c.diff()
    rs = _wilder(d.clip(lower=0), p.rsi_period) / _wilder((-d).clip(lower=0), p.rsi_period).replace(0, np.nan)
    df["rsi"] = 100 - 100 / (1 + rs)

    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = _wilder(tr, 14)
    df["atr"] = atr

    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    df["macd_hist"] = macd - macd.ewm(span=9, adjust=False).mean()

    up, dn = h.diff(), -l.diff()
    plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    pdi = 100 * _wilder(plus_dm, 14) / atr
    mdi = 100 * _wilder(minus_dm, 14) / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    df["adx"] = _wilder(dx.fillna(0), 14)

    df["don_hi"] = h.rolling(p.donchian).max().shift(1)
    df["don_lo"] = l.rolling(p.donchian).min().shift(1)
    df["vol_ratio"] = df["volume"] / df["volume"].rolling(20).mean()

    bull = ((df["ema_f"] > df["ema_s"]) & (df["ema_f"].shift() <= df["ema_s"].shift())).astype(float)
    bear = ((df["ema_f"] < df["ema_s"]) & (df["ema_f"].shift() >= df["ema_s"].shift())).astype(float)
    df["bull_cross3"] = bull.rolling(3, min_periods=1).max() > 0
    df["bear_cross3"] = bear.rolling(3, min_periods=1).max() > 0
    return df


def htf_trend(df_htf: pd.DataFrame) -> pd.Series:
    """+1 xu hướng tăng, -1 giảm, 0 đi ngang; index = thời điểm nến HTF ĐÓNG (tránh look-ahead)."""
    c = df_htf["close"]
    e50, e200 = c.ewm(span=50, adjust=False).mean(), c.ewm(span=200, adjust=False).mean()
    t = pd.Series(0, index=df_htf.index)
    t[(e50 > e200) & (c > e50)] = 1
    t[(e50 < e200) & (c < e50)] = -1
    # chỉ hợp lệ khi đã đủ dữ liệu cho EMA200
    t.iloc[:200] = 0
    return t


def _ns(x):
    """Chuẩn hóa index về datetime64[ns] (pandas 3 có thể trộn ms/us làm merge_asof lỗi)."""
    if x is None:
        return None
    x = x.copy()
    x.index = pd.DatetimeIndex(x.index).astype("datetime64[ns]")
    return x


def attach_extras(df, htf_df=None, oi=None, funding=None, htf_ms=14_400_000):
    """Ghép trend khung lớn, OI, funding vào khung chính bằng merge_asof (chỉ nhìn về quá khứ)."""
    df, htf_df, oi, funding = _ns(df.sort_index()), _ns(htf_df), _ns(oi), _ns(funding)
    if htf_df is not None and len(htf_df):
        tr = htf_trend(htf_df).to_frame("htf")
        tr.index = (tr.index + pd.Timedelta(milliseconds=htf_ms)).astype("datetime64[ns]")  # hiệu lực khi nến HTF đóng
        df = pd.merge_asof(df, tr, left_index=True, right_index=True, direction="backward")
    else:
        df["htf"] = np.nan
    if oi is not None and len(oi):
        df = pd.merge_asof(df, oi, left_index=True, right_index=True, direction="backward",
                           tolerance=pd.Timedelta("3h"))
        df["oi_chg"] = df["oi"].pct_change(4)
    else:
        df["oi"], df["oi_chg"] = np.nan, np.nan
    if funding is not None and len(funding):
        df = pd.merge_asof(df, funding, left_index=True, right_index=True, direction="backward",
                           tolerance=pd.Timedelta("9h"))
    else:
        df["funding"] = np.nan
    return df


def _conditions(row, prev, side, p: Params):
    """Trả về dict điều kiện -> True/False/None (None = thiếu dữ liệu)."""
    L = side == "long"
    conds = {}
    conds["ema_align"] = bool((row.ema_f > row.ema_s and row.close > row.ema_f) if L
                              else (row.ema_f < row.ema_s and row.close < row.ema_f))
    conds["breakout"] = bool((row.close > row.don_hi) if L else (row.close < row.don_lo))
    if L:
        mom = 50 < row.rsi < p.rsi_long_max and row.macd_hist > 0 and row.macd_hist > prev.macd_hist
    else:
        mom = p.rsi_short_min < row.rsi < 50 and row.macd_hist < 0 and row.macd_hist < prev.macd_hist
    conds["momentum"] = bool(mom)
    conds["adx"] = bool(row.adx >= p.adx_min)
    conds["volume"] = bool(row.vol_ratio >= p.vol_mult)
    # OI: giá đi theo hướng + OI tăng = dòng tiền mới xác nhận xu hướng
    conds["oi"] = None if pd.isna(row.oi_chg) else bool(row.oi_chg >= p.oi_change_min)
    # Funding: tránh vào cùng chiều với phe đang quá đông
    if pd.isna(row.funding):
        conds["funding"] = None
    else:
        conds["funding"] = bool(row.funding <= p.funding_max) if L else bool(row.funding >= -p.funding_max)
    return conds


def evaluate_row(df: pd.DataFrame, i: int, p: Params, symbol: str = "") -> "Signal | None":
    """Đánh giá nến thứ i (đã đóng). Trả về Signal tốt nhất hoặc None."""
    if i < 60:
        return None
    row, prev = df.iloc[i], df.iloc[i - 1]
    if any(pd.isna(getattr(row, k)) for k in ("ema_f", "ema_s", "rsi", "atr", "adx", "don_hi", "vol_ratio", "htf")):
        return None
    atr_pct = row.atr / row.close
    if not (p.atr_min_pct <= atr_pct <= p.atr_max_pct):
        return None

    best = None
    for side, want_trend in (("long", 1), ("short", -1)):
        if row.htf != want_trend:                      # HARD: xu hướng khung lớn
            continue
        trigger = (row.close > row.don_hi or row.bull_cross3) if side == "long" \
            else (row.close < row.don_lo or row.bear_cross3)
        if not trigger:                                # HARD: phải có trigger
            continue
        conds = _conditions(row, prev, side, p)
        if not conds["ema_align"]:                     # HARD: cấu trúc EMA phải đồng thuận
            continue
        if side == "long" and row.rsi >= p.rsi_long_max:
            continue
        if side == "short" and row.rsi <= p.rsi_short_min:
            continue
        ext = (row.close - row.ema_f) / row.atr if side == "long" else (row.ema_f - row.close) / row.atr
        if ext > p.ext_max_atr:                        # HARD: giá đã chạy quá xa khỏi EMA -> không đuổi
            continue
        earned = avail = 0.0
        for k, w in p.weights.items():
            v = conds.get(k)
            if v is None:
                continue
            avail += w
            earned += w if v else 0.0
        if avail == 0:
            continue
        score = earned / avail
        if score < p.min_score:
            continue
        d = 1 if side == "long" else -1
        sl = row.close - d * p.atr_sl_mult * row.atr
        tp = row.close + d * p.rr * p.atr_sl_mult * row.atr
        sig = Signal(symbol, side, df.index[i], float(row.close), float(row.atr), float(sl), float(tp),
                     float(score), {k: v for k, v in conds.items()})
        if best is None or sig.score > best.score:
            best = sig
    return best

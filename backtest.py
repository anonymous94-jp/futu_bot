"""Backtest dùng CHÍNH logic tín hiệu + quản lý lệnh của bot live.

Ví dụ:
  python backtest.py --symbols BTC/USDT:USDT ETH/USDT:USDT SOL/USDT:USDT --days 180 --split 0.7

Giả định: vào lệnh ở giá MỞ của nến kế tiếp sau tín hiệu, có phí + slippage; SL/TP kiểm tra theo high/low nến
(cùng nến chạm cả hai thì tính SL trước). KHÔNG mô phỏng funding (có thể thêm sau); OI lịch sử dài thường không
có nên điều kiện thiếu dữ liệu bị bỏ khỏi mẫu số của điểm.
"""
import argparse
import time

import numpy as np
import pandas as pd

from config import Params, Settings, load_params
from signals import add_features, attach_extras, evaluate_row
from trade_logic import cost_in_r, new_pos_state, size_position, step_exit


def run_symbol(df1, df4, p: Params, s: Settings, symbol="", equity=1000.0, funding=None, oi=None, slip=None):
    """Chạy backtest 1 symbol, risk cố định theo equity ban đầu (không lãi kép) -> kết quả quy về R."""
    slip = s.slippage if slip is None else slip
    df = attach_extras(add_features(df1, p), df4, oi, funding)
    trades, pos = [], None
    n = len(df)
    for i in range(60, n - 1):
        nxt = df.iloc[i + 1]
        if pos is not None:
            px, reason, _ = step_exit(pos["st"], nxt.high, nxt.low, p)
            held = i + 1 - pos["i0"]
            if px is None and held >= s.max_hold_hours:
                px, reason = nxt.close, "timeout"
            if px is not None:
                d = 1 if pos["st"]["side"] == "long" else -1
                if reason in ("stoploss", "trailing", "timeout"):
                    px *= 1 - d * slip
                gross = d * (px - pos["st"]["entry"]) * pos["qty"]
                fees = (pos["st"]["entry"] + px) * pos["qty"] * s.fee_rate
                net = gross - fees
                trades.append(dict(symbol=symbol, side=pos["st"]["side"], entry_ts=pos["ts"], exit_ts=df.index[i + 1],
                                   pnl=net, r=net / pos["risk"], reason=reason, score=pos["score"], mfe=pos["st"]["mfe"],
                                   conds=pos["conds"]))
                pos = None
            continue
        sig = evaluate_row(df, i, p, symbol)
        if sig is None:
            continue
        d = 1 if sig.side == "long" else -1
        fill = nxt.open * (1 + d * slip)
        sl = fill - d * p.atr_sl_mult * sig.atr
        tp = fill + d * p.rr * p.atr_sl_mult * sig.atr
        if cost_in_r(fill, abs(fill - sl), s.fee_rate, slip) > s.max_cost_r:
            continue  # cùng bộ lọc chi phí với bot live
        qty, risk = size_position(equity, fill, sl, s.risk_per_trade, s.max_leverage)
        if qty <= 0:
            continue
        pos = dict(st=new_pos_state(sig.side, fill, sl, tp), qty=qty, risk=risk, i0=i + 1,
                   ts=df.index[i + 1], score=sig.score, conds=sig.conds)
        # nến vào lệnh cũng có thể chạm SL/TP ngay trong chính nó (bảo thủ: SL ưu tiên)
        px, reason, _ = step_exit(pos["st"], nxt.high, nxt.low, p)
        if px is not None:
            if reason in ("stoploss", "trailing"):
                px *= 1 - d * slip
            gross = d * (px - fill) * qty
            net = gross - (fill + px) * qty * s.fee_rate
            trades.append(dict(symbol=symbol, side=sig.side, entry_ts=df.index[i + 1], exit_ts=df.index[i + 1],
                               pnl=net, r=net / risk, reason=reason, score=sig.score, mfe=pos["st"]["mfe"],
                               conds=sig.conds))
            pos = None
    return trades


def summarize(trades, label=""):
    if not trades:
        return f"{label}: không có lệnh nào"
    r = np.array([t["r"] for t in trades])
    wins, losses = r[r > 0].sum(), -r[r <= 0].sum()
    eq = np.cumsum(r)
    dd = (np.maximum.accumulate(eq) - eq).max()
    return (f"{label}: {len(r)} lệnh | winrate {np.mean(r > 0)*100:.1f}% | PF {wins/losses if losses else float('inf'):.2f} | "
            f"expectancy {r.mean():+.2f}R | tổng {r.sum():+.1f}R | max DD {dd:.1f}R")


def main():
    from data_feed import fetch_ohlcv_range, make_exchange
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"])
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--slippage", type=float, default=None, help="slippage mỗi chiều (vd 0.0015 cho token nhóm L3)")
    ap.add_argument("--split", type=float, default=0.7, help="tỉ lệ in-sample (phần sau là out-of-sample)")
    a = ap.parse_args()
    s, p = Settings(), load_params()
    ex = make_exchange(s.exchange)
    since = int((time.time() - a.days * 86400) * 1000)
    all_trades = []
    for sym in a.symbols:
        print("Tải dữ liệu", sym)
        df1 = fetch_ohlcv_range(ex, sym, s.timeframe, since - 250 * 4 * 3_600_000)
        df4 = fetch_ohlcv_range(ex, sym, s.htf, since - 250 * 4 * 3_600_000)
        t = run_symbol(df1, df4, p, s, sym, slip=a.slippage)
        print(summarize(t, f"  {sym}"))
        all_trades += t
    print("\n" + summarize(all_trades, "TỔNG"))
    if all_trades:
        ts = sorted(t["entry_ts"] for t in all_trades)
        cut = ts[int(len(ts) * a.split)]
        print(summarize([t for t in all_trades if t["entry_ts"] < cut], "In-sample "))
        print(summarize([t for t in all_trades if t["entry_ts"] >= cut], "Out-of-sample"))
        print(f"\nVới rủi ro {s.risk_per_trade*100:.1f}%/lệnh: tổng ≈ {sum(t['r'] for t in all_trades)*s.risk_per_trade*100:+.1f}% vốn "
              f"(không lãi kép, chưa tính funding).")


if __name__ == "__main__":
    main()

"""Logic quản lý lệnh dùng chung cho paper trading và backtest (pure functions)."""


def new_pos_state(side, entry, sl, tp):
    return {"side": side, "entry": entry, "sl": sl, "init_sl": sl, "tp": tp,
            "init_r": abs(entry - sl), "be_moved": False, "best": entry, "mfe": 0.0, "mae": 0.0}


def size_position(equity, entry, sl, risk_per_trade, max_leverage, used_notional=0.0):
    """Khối lượng theo rủi ro cố định, có trần đòn bẩy toàn tài khoản. Trả về (qty, risk_amt)."""
    dist = abs(entry - sl)
    if dist <= 0 or equity <= 0:
        return 0.0, 0.0
    risk_amt = equity * risk_per_trade
    qty = risk_amt / dist
    room = max(0.0, equity * max_leverage - used_notional)
    qty = min(qty, room / entry)
    return qty, qty * dist


def step_exit(pos, high, low, p):
    """Xử lý một nến (high/low). Giả định bảo thủ: nếu cùng nến chạm cả SL và TP thì tính SL trước.
    Trả về (exit_price | None, reason | None, events: list[str]). Có thay đổi trực tiếp lên pos."""
    d = 1 if pos["side"] == "long" else -1
    R = pos["init_r"]
    events = []

    if (d == 1 and low <= pos["sl"]) or (d == -1 and high >= pos["sl"]):
        reason = "trailing" if pos["be_moved"] else "stoploss"
        return pos["sl"], reason, events
    if (d == 1 and high >= pos["tp"]) or (d == -1 and low <= pos["tp"]):
        return pos["tp"], "takeprofit", events

    fav, adv = (high, low) if d == 1 else (low, high)
    pos["mfe"] = max(pos["mfe"], d * (fav - pos["entry"]) / R)
    pos["mae"] = min(pos["mae"], d * (adv - pos["entry"]) / R)
    pos["best"] = max(pos["best"], fav) if d == 1 else min(pos["best"], fav)

    if not pos["be_moved"] and d * (fav - pos["entry"]) >= p.be_trigger_r * R:
        pos["be_moved"] = True
        pos["sl"] = pos["entry"] + d * p.be_buffer_r * R
        events.append("breakeven")
    if pos["be_moved"]:
        new_sl = pos["best"] - d * p.trail_r * R
        if (d == 1 and new_sl > pos["sl"]) or (d == -1 and new_sl < pos["sl"]):
            pos["sl"] = new_sl
            events.append("trail")
    return None, None, events


def cost_in_r(fill, init_r, fee_rate, slip):
    """Chi phí khứ hồi (phí + slippage hai chiều) tính theo đơn vị R. Token biến động thấp + slippage cao -> R lớn."""
    return 2 * (fee_rate + slip) * fill / init_r if init_r > 0 else float("inf")

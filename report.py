"""Báo cáo hằng ngày, trạng thái và review hằng tuần (chỉ ĐỀ XUẤT, không tự áp dụng)."""
import json
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

import numpy as np

from config import Params


def trade_stats(rows):
    n = len(rows)
    if n == 0:
        return dict(n=0, wins=0, losses=0, winrate=0, pf=0, pnl=0, avg_r=0, best=None, worst=None)
    pnl = [r["pnl"] for r in rows]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x <= 0]
    gl = -sum(losses)
    return dict(n=n, wins=len(wins), losses=len(losses), winrate=len(wins) / n * 100,
                pf=(sum(wins) / gl) if gl > 0 else float("inf") if wins else 0,
                pnl=sum(pnl), avg_r=float(np.mean([r["r_mult"] for r in rows])),
                best=max(rows, key=lambda r: r["pnl"]), worst=min(rows, key=lambda r: r["pnl"]))


def max_drawdown(broker):
    eq = [r["equity"] for r in broker.db.execute("SELECT equity FROM equity ORDER BY ts")]
    if not eq:
        return 0.0
    eq = np.array(eq)
    peak = np.maximum.accumulate(eq)
    return max(0.0, float(((peak - eq) / peak).max() * 100))


def _fmt_pf(pf):
    return "∞" if pf == float("inf") else f"{pf:.2f}"


def status_text(broker, prices=None):
    eq = broker.equity(prices)
    start = float(broker.kv("start_equity"))
    lines = [f"📟 <b>Trạng thái</b>{' ⏸ (đang tạm dừng)' if broker.paused else ''}",
             f"Vốn (equity): <b>{eq:.2f}</b> USDT ({(eq/start-1)*100:+.2f}% so với {start:.0f})",
             f"Số dư thực hiện: {broker.balance:.2f}"]
    ops = broker.open_positions()
    lines.append(f"Lệnh đang mở: {len(ops)}")
    for p in ops:
        px = (prices or {}).get(p["symbol"])
        d = 1 if p["side"] == "long" else -1
        u = f"{d*(px-p['entry'])*p['qty']:+.2f}" if px else "?"
        r = f"{d*(px-p['entry'])/p['init_r']:+.2f}R" if px else ""
        lines.append(f"• {escape(p['symbol'])} {p['side'].upper()} @ {p['entry']:.6g} | SL {p['sl']:.6g} | "
                     f"TP {p['tp']:.6g} | uPnL {u} ({r})")
    return "\n".join(lines)


def daily_report(broker, tz: str, prices=None):
    zone = ZoneInfo(tz)
    now_local = datetime.now(zone)
    day_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    since = int(day_start_local.astimezone(timezone.utc).timestamp() * 1000)
    since_24h = int((datetime.now(timezone.utc) - timedelta(hours=24)).timestamp() * 1000)

    day = trade_stats(broker.closed_positions(since_24h))
    allt = trade_stats(broker.closed_positions(0))
    eq = broker.equity(prices)
    start = float(broker.kv("start_equity"))
    day_start_eq = float(broker.kv("day_start_equity", eq))
    sigs = broker.db.execute("SELECT COUNT(*) n, SUM(taken) t FROM signals WHERE ts>=?", (since_24h,)).fetchone()

    L = [f"📊 <b>Báo cáo paper trading — {now_local:%d/%m/%Y}</b>",
         f"Vốn: <b>{eq:.2f}</b> USDT ({(eq/start-1)*100:+.2f}% tổng | {(eq/day_start_eq-1)*100:+.2f}% hôm nay)",
         f"Max drawdown (theo snapshot): {max_drawdown(broker):.2f}%",
         "",
         "<b>24 giờ qua</b>",
         f"Lệnh đóng: {day['n']} ({day['wins']} thắng / {day['losses']} thua) | PnL: {day['pnl']:+.2f}"]
    if day["n"]:
        L.append(f"Tốt nhất: {escape(day['best']['symbol'])} {day['best']['pnl']:+.2f} | "
                 f"Tệ nhất: {escape(day['worst']['symbol'])} {day['worst']['pnl']:+.2f}")
    L.append(f"Tín hiệu: {sigs['n']} (vào lệnh {int(sigs['t'] or 0)})")
    L += ["", "<b>Toàn bộ</b>",
          f"Số lệnh: {allt['n']} | Winrate: {allt['winrate']:.1f}% | PF: {_fmt_pf(allt['pf'])} | "
          f"Expectancy: {allt['avg_r']:+.2f}R/lệnh | PnL: {allt['pnl']:+.2f}"]
    if allt["n"] < 30:
        L.append("ℹ️ Chưa đủ 30 lệnh, số liệu chưa có ý nghĩa thống kê.")
    ops = broker.open_positions()
    L += ["", f"<b>Lệnh đang mở: {len(ops)}</b>"]
    for p in ops:
        px = (prices or {}).get(p["symbol"])
        d = 1 if p["side"] == "long" else -1
        r = f" ({d*(px-p['entry'])/p['init_r']:+.2f}R)" if px else ""
        L.append(f"• {escape(p['symbol'])} {p['side'].upper()} @ {p['entry']:.6g}{r}")
    if broker.paused:
        L.append("\n⏸ Bot đang TẠM DỪNG mở lệnh mới.")
    return "\n".join(L)


def weekly_review(broker, params: Params, days=28, min_trades=20):
    """Phân tích điều kiện nào hiệu quả, rồi ĐỀ XUẤT chỉnh tham số. Không tự áp dụng."""
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)
    rows = broker.closed_positions(since)
    L = [f"🔍 <b>Review {days} ngày</b> (params v{params.version})"]
    st = trade_stats(rows)
    L.append(f"Số lệnh: {st['n']} | Winrate {st['winrate']:.1f}% | PF {_fmt_pf(st['pf'])} | "
             f"Expectancy {st['avg_r']:+.2f}R")
    if st["n"] < min_trades:
        L.append(f"Chưa đủ mẫu (cần ≥ {min_trades} lệnh) để đề xuất thay đổi. Tiếp tục chạy.")
        return "\n".join(L)

    by_exit = {}
    for r in rows:
        by_exit.setdefault(r["exit_reason"], []).append(r["r_mult"])
    L.append("Theo cách thoát: " + ", ".join(f"{k} {len(v)} lệnh ({np.mean(v):+.2f}R)" for k, v in by_exit.items()))
    by_tier = {}
    for r in rows:
        by_tier.setdefault(r["tier"] or "n/a", []).append(r["r_mult"])
    L.append("Theo thanh khoản: " + ", ".join(f"{k} {len(v)} lệnh ({np.mean(v):+.2f}R)" for k, v in sorted(by_tier.items())))
    for side in ("long", "short"):
        sub = [r for r in rows if r["side"] == side]
        if sub:
            L.append(f"{side.upper()}: {len(sub)} lệnh, {np.mean([r['r_mult'] for r in sub]):+.2f}R/lệnh")

    sugg = []
    hi = [r for r in rows if r["score"] >= 0.8]
    lo = [r for r in rows if r["score"] < 0.8]
    if len(hi) >= 8 and len(lo) >= 8:
        a, b = np.mean([r["r_mult"] for r in hi]), np.mean([r["r_mult"] for r in lo])
        L.append(f"Điểm ≥0.8: {len(hi)} lệnh {a:+.2f}R | Điểm <0.8: {len(lo)} lệnh {b:+.2f}R")
        if a - b > 0.3:
            sugg.append(f"Tăng min_score {params.min_score:.2f} → {min(0.85, params.min_score + 0.05):.2f} "
                        f"(tín hiệu điểm cao tốt hơn rõ rệt).")

    L.append("<b>Hiệu quả từng điều kiện</b> (R trung bình khi có / không có):")
    for k in params.weights:
        w, wo = [], []
        for r in rows:
            c = json.loads(r["conds"] or "{}").get(k)
            if c is True:
                w.append(r["r_mult"])
            elif c is False:
                wo.append(r["r_mult"])
        if len(w) >= 8 and len(wo) >= 8:
            a, b = np.mean(w), np.mean(wo)
            L.append(f"• {k}: {a:+.2f}R (n={len(w)}) vs {b:+.2f}R (n={len(wo)})")
            if a - b < -0.3:
                sugg.append(f"Điều kiện '{k}' đang không giúp ích (hoặc phản tác dụng): cân nhắc giảm trọng số "
                            f"{params.weights[k]} → {max(0.0, params.weights[k] - 0.5)}.")
            elif a - b > 0.5:
                sugg.append(f"Điều kiện '{k}' rất hữu ích: cân nhắc tăng trọng số {params.weights[k]} → "
                            f"{params.weights[k] + 0.5}.")
    l3 = by_tier.get("L3", [])
    if len(l3) >= 8 and np.mean(l3) < 0:
        sugg.append(f"Nhóm L3 (10-30M) đang lỗ ({np.mean(l3):+.2f}R, n={len(l3)}): cân nhắc nâng MIN_QUOTE_VOLUME "
                    f"lên 30000000 trong .env.")
    stops = by_exit.get("stoploss", [])
    if len(stops) / st["n"] > 0.6:
        sugg.append(f">60% lệnh dính SL: thử atr_sl_mult {params.atr_sl_mult} → {params.atr_sl_mult + 0.5} "
                    f"hoặc nâng min_score.")
    if sugg:
        L.append("\n<b>Đề xuất</b> (hãy kiểm chứng bằng backtest trước khi sửa params.json, tăng version):")
        L += [f"{i+1}. {s}" for i, s in enumerate(sugg)]
    else:
        L.append("\nKhông có đề xuất thay đổi rõ ràng. Giữ nguyên tham số.")
    L.append("⚠️ Vài chục lệnh vẫn là mẫu nhỏ: đừng tối ưu theo nhiễu.")
    return "\n".join(L)

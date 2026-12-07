"""Paper trading: broker giả lập lưu trong SQLite, mô phỏng phí, slippage, funding, SL/TP/trailing."""
import json
import sqlite3
import time
from datetime import datetime, timezone
from html import escape

import pandas as pd

from config import Params, Settings
from data_feed import fetch_funding_rate_now
from trade_logic import cost_in_r, new_pos_state, size_position, step_exit

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT, status TEXT DEFAULT 'open',
  entry REAL, qty REAL, sl REAL, tp REAL, init_sl REAL, init_r REAL, risk_amt REAL, leverage REAL,
  opened_ts INTEGER, closed_ts INTEGER, exit_price REAL, exit_reason TEXT,
  fee_paid REAL DEFAULT 0, funding_paid REAL DEFAULT 0, pnl REAL, r_mult REAL,
  mfe_r REAL DEFAULT 0, mae_r REAL DEFAULT 0, best REAL, be_moved INTEGER DEFAULT 0,
  score REAL, conds TEXT, params_version INTEGER, last_check_ts INTEGER, last_funding_ts INTEGER,
  tier TEXT, slip REAL, qv REAL);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, symbol TEXT, side TEXT, score REAL,
  conds TEXT, taken INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS equity(ts INTEGER, equity REAL, balance REAL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""

FUNDING_HOURS = (0, 8, 16)


def now_ms():
    return int(time.time() * 1000)


class PaperBroker:
    def __init__(self, db_path, settings: Settings, notifier):
        self.s, self.n = settings, notifier
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for col, typ in (("tier", "TEXT"), ("slip", "REAL"), ("qv", "REAL")):  # migration cho DB cũ
            try:
                self.db.execute(f"ALTER TABLE positions ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass
        if self.kv("balance") is None:
            self.kv_set("balance", settings.start_equity)
            self.kv_set("peak_equity", settings.start_equity)
            self.kv_set("start_equity", settings.start_equity)
        self.db.commit()

    # ---------- key-value ----------
    def kv(self, k, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r["v"]) if r else default

    def kv_set(self, k, v):
        self.db.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))
        self.db.commit()

    @property
    def balance(self):
        return float(self.kv("balance"))

    @property
    def paused(self):
        return bool(self.kv("paused", False))

    # ---------- truy vấn ----------
    def open_positions(self):
        return self.db.execute("SELECT * FROM positions WHERE status='open'").fetchall()

    def closed_positions(self, since_ms=0):
        return self.db.execute("SELECT * FROM positions WHERE status='closed' AND closed_ts>=? ORDER BY closed_ts",
                               (since_ms,)).fetchall()

    def unrealized(self, prices: dict):
        tot = 0.0
        for p in self.open_positions():
            px = prices.get(p["symbol"])
            if px:
                d = 1 if p["side"] == "long" else -1
                tot += d * (px - p["entry"]) * p["qty"]
        return tot

    def equity(self, prices: dict = None):
        return self.balance + self.unrealized(prices or {})

    def log_signal(self, sig, taken, reason=""):
        self.db.execute("INSERT INTO signals(ts,symbol,side,score,conds,taken,reason) VALUES(?,?,?,?,?,?,?)",
                        (now_ms(), sig.symbol, sig.side, sig.score, json.dumps(sig.conds), int(taken), reason))
        self.db.commit()

    # ---------- kiểm tra điều kiện được phép vào lệnh ----------
    def can_open(self, symbol, equity):
        if self.paused:
            return False, "bot đang tạm dừng (kill switch/thủ công)"
        today = datetime.now(timezone.utc).date().isoformat()
        if self.kv("day_block") == today:
            return False, "đã chạm giới hạn lỗ trong ngày"
        ops = self.open_positions()
        if len(ops) >= self.s.max_open:
            return False, "đã đủ số lệnh mở tối đa"
        if any(p["symbol"] == symbol for p in ops):
            return False, "đã có lệnh ở symbol này"
        last = self.db.execute("SELECT MAX(closed_ts) m FROM positions WHERE symbol=? AND status='closed'",
                               (symbol,)).fetchone()["m"]
        if last and now_ms() - last < self.s.cooldown_hours * 3_600_000:
            return False, "đang trong thời gian cooldown"
        return True, ""

    # ---------- mở lệnh ----------
    def open_position(self, sig, params: Params, equity):
        ok, why = self.can_open(sig.symbol, equity)
        if not ok:
            self.log_signal(sig, False, why)
            return None
        d = 1 if sig.side == "long" else -1
        slip = sig.slip if sig.slip is not None else self.s.slippage
        fill = sig.price * (1 + d * slip)
        # giữ nguyên khoảng cách SL/TP theo ATR tính từ giá khớp
        sl = fill - d * params.atr_sl_mult * sig.atr
        tp = fill + d * params.rr * params.atr_sl_mult * sig.atr
        init_r = abs(fill - sl)
        cost_r = cost_in_r(fill, init_r, self.s.fee_rate, slip)
        if cost_r > self.s.max_cost_r:
            self.log_signal(sig, False, f"chi phí {cost_r:.2f}R > {self.s.max_cost_r:.2f}R (biến động thấp so với phí/slippage)")
            return None
        used = sum(p["qty"] * p["entry"] for p in self.open_positions())
        qty, risk_amt = size_position(equity, fill, sl, self.s.risk_per_trade, self.s.max_leverage, used)
        if sig.qv > 0:  # giới hạn kích thước theo thanh khoản của token
            cap_qty = self.s.max_vol_pct * sig.qv / fill
            if qty > cap_qty:
                qty, risk_amt = cap_qty, cap_qty * init_r
        if qty <= 0 or qty * fill < 5:
            self.log_signal(sig, False, "khối lượng quá nhỏ / hết room đòn bẩy")
            return None
        fee = qty * fill * self.s.fee_rate
        self.kv_set("balance", self.balance - fee)
        ts = now_ms()
        next_min = (ts // 60_000 + 1) * 60_000
        st = new_pos_state(sig.side, fill, sl, tp)
        self.db.execute(
            """INSERT INTO positions(symbol,side,entry,qty,sl,tp,init_sl,init_r,risk_amt,leverage,opened_ts,fee_paid,
               best,score,conds,params_version,last_check_ts,last_funding_ts,tier,slip,qv) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sig.symbol, sig.side, fill, qty, sl, tp, sl, st["init_r"], risk_amt, qty * fill / equity, ts, fee,
             fill, sig.score, json.dumps(sig.conds), params.version, next_min, ts, sig.tier or None, slip, sig.qv or None))
        self.db.commit()
        self.log_signal(sig, True)
        on = [k for k, v in sig.conds.items() if v]
        off = [k for k, v in sig.conds.items() if v is False]
        icon = "🟢 LONG" if sig.side == "long" else "🔴 SHORT"
        self.n.send(
            f"{icon} <b>{escape(sig.symbol)}</b> (paper)\n"
            f"Vào: <code>{fill:.6g}</code> | SL: <code>{sl:.6g}</code> | TP: <code>{tp:.6g}</code>\n"
            f"Điểm: <b>{sig.score:.2f}</b> | Rủi ro: {risk_amt:.2f} USDT ({risk_amt/equity*100:.2f}%) | "
            f"Đòn bẩy thực: {qty*fill/equity:.2f}x\n"
            f"Thanh khoản: {sig.tier or '-'} (KL 24h {sig.qv/1e6:.0f}M) | Slippage {slip*100:.2f}% | Chi phí {cost_r:.2f}R\n"
            f"✅ {', '.join(on) or '-'}\n❌ {', '.join(off) or '-'}")
        return True

    # ---------- đóng lệnh ----------
    def _close(self, row, pos_state, price, reason, ts):
        d = 1 if row["side"] == "long" else -1
        if reason in ("stoploss", "trailing", "timeout"):
            slip = row["slip"] if row["slip"] is not None else self.s.slippage
            price = price * (1 - d * slip)  # lệnh stop/market bị trượt giá bất lợi (theo bậc thanh khoản)
        gross = d * (price - row["entry"]) * row["qty"]
        exit_fee = row["qty"] * price * self.s.fee_rate
        fee_total = row["fee_paid"] + exit_fee
        net = gross - fee_total - row["funding_paid"]
        r_mult = net / row["risk_amt"] if row["risk_amt"] else 0.0
        self.kv_set("balance", self.balance + gross - exit_fee)
        self.db.execute(
            """UPDATE positions SET status='closed',closed_ts=?,exit_price=?,exit_reason=?,fee_paid=?,pnl=?,r_mult=?,
               mfe_r=?,mae_r=?,sl=?,be_moved=? WHERE id=?""",
            (ts, price, reason, fee_total, net, r_mult, pos_state["mfe"], pos_state["mae"],
             pos_state["sl"], int(pos_state["be_moved"]), row["id"]))
        self.db.commit()
        names = {"takeprofit": "🎯 Chốt lời (TP)", "stoploss": "🛑 Cắt lỗ (SL)", "trailing": "🔒 Trailing stop",
                 "timeout": "⏱ Hết thời gian giữ lệnh"}
        hold_h = (ts - row["opened_ts"]) / 3_600_000
        self.n.send(
            f"{names.get(reason, reason)} <b>{escape(row['symbol'])}</b> {row['side'].upper()}\n"
            f"Vào <code>{row['entry']:.6g}</code> → Ra <code>{price:.6g}</code>\n"
            f"PnL ròng: <b>{net:+.2f} USDT</b> ({r_mult:+.2f}R) | Phí: {fee_total:.2f} | Funding: {row['funding_paid']:+.2f}\n"
            f"MFE {pos_state['mfe']:.2f}R / MAE {pos_state['mae']:.2f}R | Giữ {hold_h:.1f}h\n"
            f"Vốn: {self.balance:.2f} USDT")
        self.check_kill_switch()

    # ---------- quản lý lệnh đang mở ----------
    def manage(self, ex, params: Params):
        prices = {}
        for row in self.open_positions():
            sym = row["symbol"]
            try:
                candles = ex.fetch_ohlcv(sym, "1m", since=row["last_check_ts"], limit=1000)
            except Exception as e:
                print("manage: lỗi lấy nến", sym, e)
                continue
            st = new_pos_state(row["side"], row["entry"], row["init_sl"], row["tp"])
            st.update(sl=row["sl"], best=row["best"], be_moved=bool(row["be_moved"]),
                      mfe=row["mfe_r"], mae=row["mae_r"], init_r=row["init_r"])
            closed = False
            next_check = row["last_check_ts"]
            now = now_ms()
            if candles:
                prices[sym] = candles[-1][4]
            for ts, o, h, l, c, v in candles:
                if ts < row["last_check_ts"] or ts + 60_000 > now:
                    continue  # bỏ nến trước khi vào lệnh và nến đang chạy
                next_check = ts + 60_000
                px, reason, events = step_exit(st, h, l, params)
                for ev in events:
                    if ev == "breakeven":
                        self.n.send(f"🔧 <b>{escape(sym)}</b> đạt +{params.be_trigger_r:g}R → dời SL về hòa vốn "
                                    f"(<code>{st['sl']:.6g}</code>), bắt đầu trailing.")
                if px is not None:
                    self._close(row, st, px, reason, ts)
                    closed = True
                    break
            if closed:
                continue
            if candles and now - row["opened_ts"] > self.s.max_hold_hours * 3_600_000:
                self._close(row, st, candles[-1][4], "timeout", now)
                continue
            self.db.execute("UPDATE positions SET sl=?,best=?,be_moved=?,mfe_r=?,mae_r=?,last_check_ts=? WHERE id=?",
                            (st["sl"], st["best"], int(st["be_moved"]), st["mfe"], st["mae"], next_check, row["id"]))
            self.db.commit()
            self._apply_funding(ex, row)
        return prices

    def _apply_funding(self, ex, row):
        """Trả/nhận funding mỗi mốc 00/08/16 UTC (xấp xỉ bằng funding rate hiện tại)."""
        last = pd.Timestamp(row["last_funding_ts"], unit="ms")
        now = pd.Timestamp(now_ms(), unit="ms")
        marks = [t for t in pd.date_range(last.floor("h"), now, freq="h")
                 if t.hour in FUNDING_HOURS and t.minute == 0 and last < t <= now]
        if not marks:
            return
        rate = fetch_funding_rate_now(ex, row["symbol"])
        d = 1 if row["side"] == "long" else -1
        pay = d * rate * row["qty"] * row["entry"] * len(marks)  # >0: mất tiền
        self.kv_set("balance", self.balance - pay)
        self.db.execute("UPDATE positions SET funding_paid=funding_paid+?, last_funding_ts=? WHERE id=?",
                        (pay, now_ms(), row["id"]))
        self.db.commit()

    # ---------- công tắc ngắt ----------
    def snapshot(self, prices):
        eq = self.equity(prices)
        self.db.execute("INSERT INTO equity VALUES(?,?,?)", (now_ms(), eq, self.balance))
        self.db.commit()
        return eq

    def check_kill_switch(self, prices=None):
        eq = self.equity(prices)
        peak = max(float(self.kv("peak_equity")), eq)
        self.kv_set("peak_equity", peak)
        dd = 1 - eq / peak
        if dd >= self.s.max_drawdown and not self.paused:
            self.kv_set("paused", True)
            self.n.send(f"🚨 <b>KILL SWITCH</b>: drawdown {dd*100:.1f}% ≥ {self.s.max_drawdown*100:.0f}%. "
                        f"Bot ngừng mở lệnh mới. Dùng /resume sau khi bạn xem xét lại.")
        today = datetime.now(timezone.utc).date().isoformat()
        if self.kv("day_date") != today:
            self.kv_set("day_date", today)
            self.kv_set("day_start_equity", eq)
        day_start = float(self.kv("day_start_equity", eq))
        if day_start > 0 and 1 - eq / day_start >= self.s.daily_loss_limit and self.kv("day_block") != today:
            self.kv_set("day_block", today)
            self.n.send(f"⛔ Lỗ trong ngày {100*(1-eq/day_start):.1f}% ≥ {self.s.daily_loss_limit*100:.0f}%. "
                        f"Không mở lệnh mới đến hết ngày UTC.")

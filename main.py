"""Bot tín hiệu futures + paper trading + Telegram.

Chạy:  python main.py            # chạy liên tục
       python main.py --once     # quét 1 lần rồi thoát (để thử)
"""
import argparse
import time
import traceback
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from config import DB_PATH, Settings, load_params
from data_feed import (TF_MS, UniverseBuilder, fetch_funding_df, fetch_oi_df, fetch_ohlcv_df, make_exchange)
from paper import PaperBroker, now_ms
from report import daily_report, status_text, weekly_review
from signals import add_features, attach_extras, evaluate_row
from telegram_notify import Notifier

HELP = ("<b>Lệnh điều khiển</b>\n/status – trạng thái & lệnh đang mở\n/report – báo cáo ngay\n"
        "/review – phân tích điều kiện hiệu quả\n/signals – tín hiệu gần nhất\n/universe – danh sách token nóng đang quét\n/params – tham số hiện tại\n"
        "/pause – ngừng mở lệnh mới\n/resume – cho phép mở lệnh mới (và reset kill switch)")


class Bot:
    def __init__(self, ex=None, notifier=None, db_path=DB_PATH, settings=None):
        self.s = settings or Settings()
        self.p = load_params()
        self.n = notifier or Notifier(self.s.tg_token, self.s.tg_chat_id)
        self.ex = ex or make_exchange(self.s.exchange)
        self.broker = PaperBroker(db_path, self.s, self.n)
        self.uni = UniverseBuilder(self.ex, self.s)
        self.symbols, self.meta = [], {}
        self.prices = {}
        self.last_scan_key = None
        self.last_snapshot = 0
        self.err_ts = {}
        self._register_commands()

    # ---------- Telegram commands ----------
    def _register_commands(self):
        n, b = self.n, self.broker
        n.on_command("start", lambda a: HELP)
        n.on_command("help", lambda a: HELP)
        n.on_command("status", lambda a: status_text(b, self.prices))
        n.on_command("report", lambda a: daily_report(b, self.s.timezone, self.prices))
        n.on_command("review", lambda a: weekly_review(b, self.p))

        def pause(a):
            b.kv_set("paused", True)
            return "⏸ Đã tạm dừng mở lệnh mới. Lệnh đang mở vẫn được quản lý (SL/TP)."

        def resume(a):
            b.kv_set("paused", False)
            b.kv_set("peak_equity", b.equity(self.prices))  # reset đỉnh để kill switch tính lại từ bây giờ
            return "▶️ Đã cho phép mở lệnh mới (đã reset mốc drawdown)."

        def sigs(a):
            rows = b.db.execute("SELECT * FROM signals ORDER BY id DESC LIMIT 8").fetchall()
            if not rows:
                return "Chưa có tín hiệu nào."
            return "<b>Tín hiệu gần nhất</b>\n" + "\n".join(
                f"• {datetime.fromtimestamp(r['ts']/1000, ZoneInfo(self.s.timezone)):%d/%m %H:%M} "
                f"{escape(r['symbol'])} {r['side']} điểm {r['score']:.2f} → "
                f"{'VÀO LỆNH' if r['taken'] else 'bỏ qua: ' + escape(r['reason'] or '')}" for r in rows)

        n.on_command("signals", sigs)

        def universe(a):
            if not self.uni.last:
                return "Chưa quét lần nào."
            L = [f"<b>Top token nóng</b> (tầng 1: {getattr(self.uni, 'candidates', '?')} token qua ngưỡng "
                 f"{self.s.min_quote_volume/1e6:.0f}M USDT)"]
            for r in self.uni.last[:15]:
                L.append(f"• {escape(r['symbol'].split('/')[0])}: nhiệt {r['heat']:.1f} | KL {r['rel_vol']:.1f}× TB7d | "
                         f"biên độ {r['move_ratio']:.1f}× | {r['tier']} ({r['qv']/1e6:.0f}M)")
            return "\n".join(L)

        n.on_command("universe", universe)
        n.on_command("pause", pause)
        n.on_command("resume", resume)
        n.on_command("params", lambda a: "<pre>" + escape(
            "\n".join(f"{k}: {v}" for k, v in vars(self.p).items())) + "</pre>")

    # ---------- quét tín hiệu ----------
    def refresh_universe(self):
        """Tầng 1: lọc toàn thị trường theo độ nóng; danh sách đổi mỗi lần quét."""
        rows = self.uni.build(self.s.universe_size)
        self.symbols = [r["symbol"] for r in rows]
        self.meta = {r["symbol"]: r for r in rows}
        top = ", ".join(f"{r['symbol'].split('/')[0]}({r['heat']:.1f})" for r in rows[:8])
        print(f"Tầng 1: {self.uni.candidates} token ≥{self.s.min_quote_volume/1e6:.0f}M → chọn {len(rows)} nóng nhất: {top}")

    def analyze(self, symbol):
        s, p = self.s, self.p
        df1 = fetch_ohlcv_df(self.ex, symbol, s.timeframe, 300)
        df4 = fetch_ohlcv_df(self.ex, symbol, s.htf, 400)
        if df1 is None or df4 is None or len(df1) < 100:
            return None
        oi = fetch_oi_df(self.ex, symbol, "1h", 100)
        fu = fetch_funding_df(self.ex, symbol, 40)
        df = attach_extras(add_features(df1, p), df4, oi, fu, TF_MS[s.htf])
        sig = evaluate_row(df, len(df) - 1, p, symbol)
        if sig:
            meta = self.meta.get(symbol, {})
            sig.qv, sig.tier, sig.slip = meta.get("qv", 0.0), meta.get("tier", ""), meta.get("slip")
        return sig

    def scan(self):
        self.refresh_universe()
        found, errors = [], 0
        for sym in self.symbols:
            try:
                sig = self.analyze(sym)
                if sig:
                    found.append(sig)
            except Exception as e:
                errors += 1
                print("analyze lỗi", sym, e)
        found.sort(key=lambda x: -x.score)
        print(f"[{datetime.now():%H:%M:%S}] quét {len(self.symbols)} symbol, {len(found)} tín hiệu, {errors} lỗi")
        eq = self.broker.equity(self.prices)
        opened = 0
        for sig in found:
            if self.broker.open_position(sig, self.p, self.broker.equity(self.prices)):
                opened += 1
        if found and not opened:
            top = ", ".join(f"{escape(x.symbol)} {x.side} ({x.score:.2f})" for x in found[:5])
            self.n.send(f"ℹ️ Có {len(found)} tín hiệu nhưng không vào lệnh (giới hạn/cooldown/tạm dừng): {top}")
        return found

    # ---------- vòng lặp ----------
    def _notify_error(self, key, text):
        if time.time() - self.err_ts.get(key, 0) > 600:  # chống spam: tối đa 1 lần/10 phút
            self.err_ts[key] = time.time()
            self.n.send(f"⚠️ {escape(text)[:1500]}")

    def tick(self):
        s = self.s
        # 1) quản lý lệnh đang mở
        try:
            self.prices.update(self.broker.manage(self.ex, self.p))
            self.broker.check_kill_switch(self.prices)
            if time.time() - self.last_snapshot > 900:
                self.broker.snapshot(self.prices)
                self.last_snapshot = time.time()
        except Exception:
            traceback.print_exc()
            self._notify_error("manage", "Lỗi khi quản lý lệnh:\n" + traceback.format_exc(limit=2))
        # 2) quét khi nến mới đóng
        tf_ms = TF_MS[s.timeframe]
        key = (now_ms() // tf_ms) * tf_ms
        if key != self.last_scan_key and now_ms() - key >= 20_000:
            self.last_scan_key = key
            try:
                self.scan()
            except Exception:
                traceback.print_exc()
                self._notify_error("scan", "Lỗi khi quét tín hiệu:\n" + traceback.format_exc(limit=2))
        # 3) báo cáo hằng ngày / review hằng tuần
        try:
            now = datetime.now(ZoneInfo(s.timezone))
            today = now.date().isoformat()
            if now.hour >= s.report_hour and self.broker.kv("last_report") != today:
                self.broker.kv_set("last_report", today)
                self.broker.snapshot(self.prices)
                self.n.send(daily_report(self.broker, s.timezone, self.prices))
                wk = now.strftime("%G-W%V")
                if now.weekday() == 6 and self.broker.kv("last_review") != wk:
                    self.broker.kv_set("last_review", wk)
                    self.n.send(weekly_review(self.broker, self.p))
        except Exception:
            traceback.print_exc()
            self._notify_error("report", "Lỗi khi gửi báo cáo:\n" + traceback.format_exc(limit=2))

    def run(self, once=False):
        s = self.s
        self.n.start_polling()
        self.n.send(f"🤖 <b>Bot khởi động</b> (PAPER TRADING)\nSàn: {s.exchange} | Khung: {s.timeframe}/{s.htf} | "
                    f"Quét top {s.universe_size} token nóng (≥{s.min_quote_volume/1e6:.0f}M USDT/24h)\nVốn: {self.broker.equity():.2f} USDT | Rủi ro/lệnh: {s.risk_per_trade*100:.1f}% | "
                    f"Max lệnh: {s.max_open} | Đòn bẩy tối đa: {s.max_leverage:g}x\n"
                    f"Params v{self.p.version}, min_score {self.p.min_score}\n"
                    f"Báo cáo hằng ngày lúc {s.report_hour}:00 ({s.timezone}). Gõ /help để xem lệnh.")
        if once:
            self.scan()
            return
        try:
            while True:
                self.tick()
                time.sleep(30)
        except KeyboardInterrupt:
            pass
        finally:
            self.n.send("🛑 Bot đã dừng.")
            self.n.stop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    Bot().run(once=ap.parse_args().once)

"""Lấy dữ liệu từ sàn qua CCXT (OHLCV, Open Interest, Funding)."""
import time

import pandas as pd

TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def make_exchange(name: str):
    import ccxt  # import muộn để module khác test được khi chưa cài ccxt
    return getattr(ccxt, name)({"enableRateLimit": True, "options": {"defaultType": "swap"}})


def _to_df(rows):
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms")
    return df.drop_duplicates("ts").set_index("ts").sort_index()


def fetch_ohlcv_df(ex, symbol, tf, limit=300, since=None, closed_only=True):
    rows = ex.fetch_ohlcv(symbol, tf, since=since, limit=limit)
    if not rows:
        return None
    df = _to_df(rows)
    if closed_only:  # bỏ nến đang chạy -> tránh look-ahead
        now = pd.Timestamp.now("UTC").tz_localize(None)
        df = df[df.index + pd.Timedelta(milliseconds=TF_MS[tf]) <= now]
    return df


def fetch_ohlcv_range(ex, symbol, tf, since_ms, until_ms=None):
    """Phân trang để lấy dải dữ liệu dài (dùng cho backtest)."""
    until_ms = until_ms or int(time.time() * 1000)
    out, cursor = [], since_ms
    while cursor < until_ms:
        rows = ex.fetch_ohlcv(symbol, tf, since=cursor, limit=1000)
        if not rows:
            break
        out += rows
        nxt = rows[-1][0] + TF_MS[tf]
        if nxt <= cursor:
            break
        cursor = nxt
    return _to_df(out) if out else None


def fetch_oi_df(ex, symbol, tf="1h", limit=100):
    try:
        rows = ex.fetch_open_interest_history(symbol, tf, limit=limit)
        data = [(r["timestamp"], r.get("openInterestValue") or r.get("openInterestAmount")) for r in rows]
        data = [d for d in data if d[1] is not None]
        if not data:
            return None
        df = pd.DataFrame(data, columns=["ts", "oi"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms")
        return df.drop_duplicates("ts").set_index("ts").sort_index()
    except Exception:
        return None


def fetch_funding_df(ex, symbol, limit=40, since=None):
    try:
        rows = ex.fetch_funding_rate_history(symbol, since=since, limit=limit)
        data = [(r["timestamp"], r["fundingRate"]) for r in rows if r.get("fundingRate") is not None]
        if not data:
            return None
        df = pd.DataFrame(data, columns=["ts", "funding"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms")
        return df.drop_duplicates("ts").set_index("ts").sort_index()
    except Exception:
        return None


class UniverseBuilder:
    """Tầng 1: lọc rộng toàn bộ perp USDT bằng 1 lần fetch_tickers, xếp hạng theo ĐỘ NÓNG (bất thường so với
    chính token đó) thay vì khối lượng tuyệt đối.

        rel_vol    = khối lượng 24h / trung bình khối lượng 7 ngày đã đóng của chính token
        move_ratio = |% thay đổi giá 24h| / biên độ ngày trung bình 7 ngày của token
        heat       = min(rel_vol, 6) + 0.5 * min(move_ratio, 4)

    Thống kê 7 ngày lấy từ nến 1d, cache theo ngày UTC (mỗi token chỉ tốn 1 lệnh gọi/ngày).
    """

    def __init__(self, ex, settings):
        self.ex, self.s = ex, settings
        self.cache = {}      # symbol -> (day_key, stats | None)
        self.last = []       # kết quả lần build gần nhất

    def _daily_stats(self, sym, day_key):
        c = self.cache.get(sym)
        if c and c[0] == day_key:
            return c[1]
        stats = None
        try:
            rows = self.ex.fetch_ohlcv(sym, "1d", limit=10)
            now = int(time.time() * 1000)
            rows = [r for r in rows if r[0] + TF_MS["1d"] <= now][-7:]   # chỉ nến ngày đã đóng
            if len(rows) >= 5:  # token mới niêm yết chưa đủ lịch sử -> bỏ qua
                qv = [r[5] * r[4] for r in rows]
                rng = [(r[2] - r[3]) / r[4] for r in rows if r[4] > 0]
                stats = dict(avg_qv=sum(qv) / len(qv), avg_range=sum(rng) / len(rng))
        except Exception:
            pass
        self.cache[sym] = (day_key, stats)
        return stats

    def build(self, n):
        ex, s = self.ex, self.s
        ex.load_markets()
        tickers = ex.fetch_tickers()
        day_key = time.strftime("%Y-%m-%d", time.gmtime())
        rows = []
        for sym, t in tickers.items():
            m = ex.markets.get(sym)
            if not m or not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT" and m.get("active", True)):
                continue
            if m.get("base") in s.exclude_bases:
                continue
            qv = t.get("quoteVolume") or 0
            if qv < s.min_quote_volume:
                continue
            st = self._daily_stats(sym, day_key)
            if not st or st["avg_qv"] <= 0 or st["avg_range"] <= 0:
                continue
            rel_vol = qv / st["avg_qv"]
            move = abs(t.get("percentage") or 0) / 100 / st["avg_range"]
            heat = min(rel_vol, 6) + 0.5 * min(move, 4)
            tier, slip = s.tier_for(qv)
            rows.append(dict(symbol=sym, qv=qv, rel_vol=rel_vol, move_ratio=move, heat=heat, tier=tier, slip=slip))
        rows.sort(key=lambda r: -r["heat"])
        self.last = rows[:n]
        self.candidates = len(rows)
        return self.last


def fetch_funding_rate_now(ex, symbol):
    try:
        return float(ex.fetch_funding_rate(symbol).get("fundingRate") or 0.0)
    except Exception:
        return 0.0

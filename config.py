"""Cấu hình: Settings (từ .env) + Params (tham số chiến lược, lưu trong params.json có version)."""
import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE = Path(__file__).parent
DATA_DIR = BASE / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "bot.db"
PARAMS_PATH = BASE / "params.json"


def _f(name, default):
    return float(os.getenv(name, default))


def _i(name, default):
    return int(os.getenv(name, default))


@dataclass
class Settings:
    tg_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    tg_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "")
    exchange: str = os.getenv("EXCHANGE", "binanceusdm")
    universe_size: int = _i("UNIVERSE_SIZE", 50)   # số token "nóng" nhất qua tầng 2
    timeframe: str = os.getenv("TIMEFRAME", "1h")
    htf: str = os.getenv("HTF", "4h")
    start_equity: float = _f("START_EQUITY", 1000)
    risk_per_trade: float = _f("RISK_PER_TRADE", 0.01)
    max_leverage: float = _f("MAX_LEVERAGE", 5)
    max_open: int = _i("MAX_OPEN", 5)
    fee_rate: float = _f("FEE_RATE", 0.0005)
    slippage: float = _f("SLIPPAGE", 0.0003)
    cooldown_hours: float = _f("COOLDOWN_HOURS", 6)
    max_hold_hours: float = _f("MAX_HOLD_HOURS", 72)
    max_drawdown: float = _f("MAX_DRAWDOWN", 0.10)
    daily_loss_limit: float = _f("DAILY_LOSS_LIMIT", 0.03)
    timezone: str = os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh")
    report_hour: int = _i("REPORT_HOUR", 21)
    min_quote_volume: float = _f("MIN_QUOTE_VOLUME", 10_000_000)  # sàn thanh khoản tối thiểu (USDT/24h) cho tầng 1
    max_cost_r: float = _f("MAX_COST_R", 0.25)        # bỏ lệnh nếu phí+slippage khứ hồi > 25% của 1R
    max_vol_pct: float = _f("MAX_VOL_PCT", 0.0005)    # notional tối đa = 0.05% khối lượng 24h của token
    # bậc thanh khoản: (khối lượng 24h tối thiểu, tên, slippage mỗi chiều)
    liq_tiers: tuple = ((100e6, "L1", 0.0003), (30e6, "L2", 0.0007), (0.0, "L3", 0.0015))

    def tier_for(self, qv: float):
        for lo, name, slip in self.liq_tiers:
            if qv >= lo:
                return name, slip
        return self.liq_tiers[-1][1], self.liq_tiers[-1][2]
    exclude_bases: tuple = ("USDC", "FDUSD", "TUSD", "BUSD", "USDP", "DAI", "EUR")


@dataclass
class Params:
    """Tham số chiến lược. Có thể chỉnh trong params.json (mỗi lần chỉnh tăng `version`)."""
    version: int = 1
    ema_fast: int = 20
    ema_slow: int = 50
    donchian: int = 20
    rsi_period: int = 14
    rsi_long_max: float = 75     # không mua đuổi khi RSI quá cao
    rsi_short_min: float = 25
    adx_min: float = 20
    vol_mult: float = 1.5
    oi_change_min: float = 0.01  # OI tăng >= 1% trong 4 nến
    funding_max: float = 0.0005  # |funding| tối đa cho phép theo hướng đông người
    atr_min_pct: float = 0.002
    atr_max_pct: float = 0.08
    # điểm (weights) của các điều kiện
    weights: dict = field(default_factory=lambda: {
        "ema_align": 1.0, "breakout": 1.5, "momentum": 1.0,
        "adx": 1.0, "volume": 1.0, "oi": 1.5, "funding": 1.0,
    })
    min_score: float = 0.65      # điểm chuẩn hóa 0..1 để vào lệnh
    # quản lý lệnh
    atr_sl_mult: float = 2.0
    rr: float = 3.0              # take profit = rr * R
    be_trigger_r: float = 1.0    # đạt +1R thì dời SL về hòa vốn
    trail_r: float = 1.5         # sau đó trailing cách đỉnh 1.5R
    be_buffer_r: float = 0.1
    ext_max_atr: float = 3.0     # không vào nếu giá đã cách EMA nhanh > 3 ATR theo hướng lệnh (đã chạy xa)


def load_params() -> Params:
    p = Params()
    if PARAMS_PATH.exists():
        raw = json.loads(PARAMS_PATH.read_text())
        names = {f.name for f in fields(Params)}
        for k, v in raw.items():
            if k in names:
                setattr(p, k, v)
    return p


def save_params(p: Params):
    PARAMS_PATH.write_text(json.dumps(asdict(p), indent=2))

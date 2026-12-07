# Futures Signal Bot (paper trading + Telegram)

Bot quét các token futures USDT-M đang "nóng" nhất, sinh tín hiệu đa điều kiện, **giao dịch giả (paper)**, báo cáo mỗi ngày
và thông báo mọi hành động qua Telegram. **Không có code đặt lệnh thật** — chủ ý để an toàn.

## 1. Cài đặt
```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                  # rồi điền token Telegram
```
**Tạo bot Telegram:** nhắn `@BotFather` → `/newbot` → lấy `TELEGRAM_BOT_TOKEN`.
Nhắn một tin bất kỳ cho bot của bạn, rồi mở `https://api.telegram.org/bot<TOKEN>/getUpdates`
để lấy `chat.id` → `TELEGRAM_CHAT_ID`. Bot chỉ nghe lệnh từ đúng chat_id này.

> Nếu sàn chặn IP khu vực của bạn (Binance chặn một số quốc gia), đổi `EXCHANGE=bybit` hoặc `okx`.

## 2. Chạy
```bash
python backtest.py --symbols BTC/USDT:USDT ETH/USDT:USDT SOL/USDT:USDT --days 180   # backtest trước
python main.py --once      # quét thử 1 lần
python main.py             # chạy liên tục (nên chạy bằng tmux / systemd / docker trên VPS)
```

## 3a. Chọn token để quét (hai tầng — data_feed.UniverseBuilder)
**Tầng 1 (1 lệnh gọi `fetch_tickers`, toàn bộ ~400+ perp):** loại token < 10M USDT/24h và stablecoin, rồi xếp hạng theo
**độ nóng so với chính token đó**, không theo quy mô:
`heat = min(rel_vol, 6) + 0.5 × min(move_ratio, 4)`, với `rel_vol` = KL 24h / TB 7 ngày, `move_ratio` = |%giá 24h| / biên độ ngày TB 7 ngày.
Thống kê 7 ngày cache theo ngày UTC (lần chạy đầu tiên tốn ~1–2 phút để nạp). **Không có nhóm token cố định.**
**Tầng 2:** top `UNIVERSE_SIZE` (50) token nóng nhất mới qua phân tích đầy đủ (nến 1h/4h, OI, funding, chấm điểm). Danh sách đổi mỗi giờ.
Xem bằng lệnh `/universe`.

**Slippage và giới hạn theo bậc thanh khoản** (sửa trong `config.Settings.liq_tiers`):
| Bậc | KL 24h | Slippage/chiều |
|---|---|---|
| L1 | ≥ 100M | 0.03% |
| L2 | 30–100M | 0.07% |
| L3 | 10–30M | 0.15% |

Thêm hai chốt chặn: bỏ lệnh nếu phí+slippage khứ hồi > 25% của 1R (token biến động thấp mà phí cao), và notional mỗi lệnh ≤ 0.05% KL 24h của token.
Bộ lọc **độ giãn**: không vào nếu giá đã cách EMA20 quá 3 ATR theo hướng lệnh (tránh mua đuổi). Review tuần có thống kê R theo từng bậc.
Slippage dưới mức thực tế là sai số lớn nhất của paper trading với token nhỏ: hãy so sánh kết quả L1/L2/L3 trước khi tin.

## 3. Logic tín hiệu (signals.py)
**Bộ lọc bắt buộc** (thiếu một là bỏ): xu hướng khung 4h (EMA50/EMA200 + giá) cùng chiều; có trigger
(phá Donchian 20 hoặc EMA20/50 vừa cắt trong 3 nến); EMA 1h đồng thuận; RSI không quá đà (<75 long, >25 short);
ATR% trong khoảng hợp lý.
**Điểm xác nhận** (trọng số trong `config.Params.weights`): breakout 1.5, OI tăng ≥1%/4 nến 1.5, ema_align 1,
momentum (RSI+MACD) 1, ADX≥20 1, volume ≥1.5× 1, funding không quá đông cùng chiều 1.
Điểm chuẩn hóa 0..1, vào lệnh khi ≥ `min_score` (0.65). Điều kiện thiếu dữ liệu (OI) bị bỏ khỏi mẫu số.
Chỉ dùng **nến đã đóng**; HTF/OI/funding ghép bằng `merge_asof` chỉ nhìn về quá khứ.

## 4. Quản lý lệnh (trade_logic.py — dùng chung cho backtest và paper)
Rủi ro cố định 1%/lệnh, SL = 2×ATR, TP = 3R (6×ATR). Đạt +1R → dời SL về hòa vốn, rồi trailing cách đỉnh 1.5R.
Trần đòn bẩy 5x toàn tài khoản, tối đa 5 lệnh, cooldown 6h/symbol, thoát sau 72h. Có phí, slippage, funding.
**Công tắc ngắt:** drawdown ≥10% → bot dừng mở lệnh mới; lỗ ngày ≥3% → nghỉ đến hết ngày UTC.

## 5. Telegram
Tự động gửi: khởi động/dừng, mở lệnh (kèm điều kiện đạt/không đạt), dời SL, đóng lệnh (PnL, R, MFE/MAE),
kill switch, lỗi (chống spam), **báo cáo hằng ngày** lúc `REPORT_HOUR`, **review hằng tuần** vào Chủ nhật.
Lệnh: `/status /report /review /signals /universe /params /pause /resume /help`.

## 6. "Tự nâng cấp" hoạt động thế nào
Mọi tín hiệu và lệnh được lưu trong SQLite (`data/bot.db`, kèm điều kiện, MFE/MAE, version tham số).
Mỗi tuần `weekly_review` thống kê hiệu quả từng điều kiện / vùng điểm / cách thoát và **đề xuất** chỉnh tham số
(chỉ khi ≥20 lệnh). Bot **không tự áp dụng**. Quy trình: xem đề xuất → sửa `params.json` (tăng `version`) →
chạy `backtest.py` (thêm `--slippage 0.0015` để thử kịch bản token nhỏ) kiểm tra out-of-sample → restart bot. Cách này tránh overfit theo nhiễu ngắn hạn.

## 7. Giới hạn cần biết
- Paper trading giả định khớp ở giá nến 1m + slippage cố định; thực tế có thể tệ hơn (thanh khoản mỏng, trễ).
- Funding trong paper dùng funding rate **hiện tại** làm xấp xỉ; backtest **chưa** tính funding.
- OI lịch sử trên API thường chỉ vài tuần: backtest dài chủ yếu chạy với điều kiện giá/volume/funding.
- Giả định bảo thủ: nến chạm cả SL và TP thì tính SL trước.
- Cần ≥30–100 lệnh paper mới có ý nghĩa thống kê. Kết quả quá khứ không đảm bảo tương lai; đây không phải lời khuyên đầu tư.
- Test trong `tests/` chạy offline bằng exchange giả (`python tests/test_bot.py`); chưa được chạy với API sàn thật.

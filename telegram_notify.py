"""Gửi thông báo và nhận lệnh điều khiển qua Telegram (chỉ dùng requests)."""
import threading
import time

import requests


class Notifier:
    def __init__(self, token: str, chat_id: str):
        self.token, self.chat_id = token, str(chat_id)
        self.enabled = bool(token and chat_id)
        self._handlers = {}
        self._stop = threading.Event()

    # ---------- gửi ----------
    def send(self, text: str):
        if not self.enabled:
            print(f"[TELEGRAM-OFF] {text}\n")
            return
        for i in range(0, len(text), 4000):
            chunk = text[i:i + 4000]
            for attempt in range(3):
                try:
                    r = requests.post(
                        f"https://api.telegram.org/bot{self.token}/sendMessage",
                        json={"chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                              "disable_web_page_preview": True}, timeout=15)
                    if r.ok:
                        break
                    if r.status_code == 429:
                        time.sleep(r.json().get("parameters", {}).get("retry_after", 3))
                    else:
                        print("Telegram lỗi:", r.status_code, r.text[:200])
                        break
                except Exception as e:  # không để lỗi mạng làm sập bot
                    print("Telegram exception:", e)
                    time.sleep(2)

    # ---------- nhận lệnh ----------
    def on_command(self, name: str, fn):
        self._handlers[name.lstrip("/")] = fn

    def start_polling(self):
        if not self.enabled:
            return
        threading.Thread(target=self._poll, daemon=True).start()

    def stop(self):
        self._stop.set()

    def _poll(self):
        offset = None
        while not self._stop.is_set():
            try:
                r = requests.get(f"https://api.telegram.org/bot{self.token}/getUpdates",
                                 params={"timeout": 25, "offset": offset}, timeout=35)
                for u in r.json().get("result", []):
                    offset = u["update_id"] + 1
                    msg = u.get("message") or {}
                    if str(msg.get("chat", {}).get("id")) != self.chat_id:
                        continue  # bỏ qua người lạ
                    parts = (msg.get("text") or "").strip().split()
                    if not parts or not parts[0].startswith("/"):
                        continue
                    cmd = parts[0][1:].split("@")[0].lower()
                    fn = self._handlers.get(cmd)
                    if fn:
                        try:
                            reply = fn(parts[1:])
                            if reply:
                                self.send(reply)
                        except Exception as e:
                            self.send(f"⚠️ Lỗi lệnh /{cmd}: {e}")
            except Exception:
                time.sleep(5)

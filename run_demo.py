"""
Локальный демо-запуск веб-панели для проверки бота на Bybit demo trading.

Почему отдельный файл, а не app.py:
  * MongoDB на этой машине не запущена, поэтому слой БД подменяется
    in-memory заглушкой (та же, что использует бэктест) — панель и поток
    бота работают в одном процессе и видят общие данные;
  * системные часы уходят вперёд относительно Bybit (~6 c), из-за чего
    подписанные запросы отклоняются с ErrCode 10002. Здесь время запроса
    корректируется по публичному серверному времени Bybit.

Для боевого запуска с реальной MongoDB используйте app.py как обычно.
"""
import json
import logging
import sys
import time
import urllib.request

# Логи бота в консоль в UTF-8 (в app.py basicConfig не вызывается, и INFO-строки
# ядра не были бы видны; без reconfigure русские логи уходят в cp1251).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s - %(levelname)s - %(message)s")

# --- 1. Коррекция расхождения часов (иначе Bybit ругается ErrCode 10002) ---
import pybit._helpers as _helpers

_orig_generate_timestamp = _helpers.generate_timestamp
_skew_ms = 0
try:
    with urllib.request.urlopen("https://api.bybit.com/v5/market/time", timeout=10) as resp:
        data = json.load(resp)
    server_ms = int(int(data["result"]["timeNano"]) / 1_000_000)
    _skew_ms = int(time.time() * 1000) - server_ms
except Exception as exc:
    print("Не удалось измерить расхождение часов:", exc)

_helpers.generate_timestamp = lambda: _orig_generate_timestamp() - _skew_ms
print(f"Коррекция часов: {_skew_ms} мс (часы машины впереди сервера Bybit)")

# --- 2. In-memory БД вместо MongoDB (панель запускается без установки Mongo) ---
from backtest_engine import install_in_memory_database

install_in_memory_database()

# --- 3. Запуск Flask-панели (порт 5000, без reloader) ---
import app

if __name__ == "__main__":
    app.app.run(host="127.0.0.1", port=5000, use_reloader=False)

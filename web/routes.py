import logging
import threading
import time
from flask import Blueprint, render_template, request, jsonify
from pybit.unified_trading import HTTP
import database
from .background import run_bot_in_background

logger = logging.getLogger("MartingaleWSBot")

web_blueprint = Blueprint('web', __name__)

STATE = {
    "instance": None,
    "thread": None,
    "status": "Остановлен 🛑",
    "selected_symbol": "BTCUSDT",
    "gui_user_capital": 10000.0,
    "clean_profit": 0.0,
    "stop_requested": False,
    # False — боевой счёт Bybit (api.bybit.com), True — демо-контур
    # (api-demo.bybit.com, нужны отдельные демо-ключи). Меняется чекбоксом на панели.
    "demo_mode": False
}

def get_all_bybit_spot_symbols():
    try:
        session = HTTP(testnet=False)
        res = session.get_instruments_info(category="spot")
        symbols_list = res.get("result", {}).get("list", [])
        return sorted([item["symbol"] for item in symbols_list if item["symbol"].endswith("USDT")])
    except Exception:
        return ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BIRBUSDT"]

# --- График цены для веб-панели ---------------------------------------------

# Разрешённые интервалы свечей Bybit (спот). Белый список нужен, чтобы в публичный
# API не улетали произвольные значения из query-строки.
ALLOWED_INTERVALS = {"1", "3", "5", "15", "30", "60", "120", "240", "360", "720", "D", "W", "M"}

# Кэш свечей в памяти: "SYMBOL|INTERVAL|LIMIT" -> (время записи, готовый ответ).
# Нужен, чтобы частый опрос панели не упирался в rate-limit публичного API Bybit.
_kline_cache = {}
KLINE_CACHE_TTL = 3.0

# Публичная HTTP-сессия Bybit без ключей: только рыночные данные для графика.
_public_session = None


def get_public_session():
    """Ленивая публичная сессия Bybit (market data, без API-ключей)."""
    global _public_session
    if _public_session is None:
        _public_session = HTTP(testnet=False)
    return _public_session


def get_chart_klines(symbol, interval, limit):
    """
    Свечи + тикер с публичного API Bybit для графика веб-панели.

    Bybit отдаёт свечи от новых к старым - разворачиваем их, а время переводим
    из миллисекунд в секунды UTC (этого требует библиотека графиков).
    """
    cache_key = f"{symbol}|{interval}|{limit}"
    cached = _kline_cache.get(cache_key)
    if cached and (time.time() - cached[0]) < KLINE_CACHE_TTL:
        return cached[1]

    session = get_public_session()
    rows = session.get_kline(category="spot", symbol=symbol, interval=interval, limit=limit).get("result", {}).get("list", [])

    candles = []
    for row in reversed(rows):
        candles.append({
            "time": int(int(row[0]) / 1000),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4])
        })

    ticker = session.get_tickers(category="spot", symbol=symbol).get("result", {}).get("list", [])
    last_price = float(ticker[0]["lastPrice"]) if ticker else 0.0
    change_pct = float(ticker[0].get("price24hPcnt", 0.0)) * 100 if ticker else 0.0

    payload = {
        "symbol": symbol,
        "interval": interval,
        "candles": candles,
        "last_price": last_price,
        "change_24h_pct": round(change_pct, 2),
        "high_24h": float(ticker[0]["highPrice24h"]) if ticker else 0.0,
        "low_24h": float(ticker[0]["lowPrice24h"]) if ticker else 0.0
    }
    _kline_cache[cache_key] = (time.time(), payload)
    return payload

@web_blueprint.route('/')
def index():
    bot_status, current_balance, symbol = database.get_system_status()
    clean_profit = database.get_total_profit(symbol)
    return render_template('index.html', status=bot_status, symbol=symbol, 
                           balance=current_balance if current_balance > 0 else STATE["gui_user_capital"], 
                           profit=clean_profit, symbols=get_all_bybit_spot_symbols())

@web_blueprint.route('/start', methods=['POST'])
def start_bot():
    bot_status, _, _ = database.get_system_status()
    if "Работает" in bot_status:
        return jsonify({"message": "Бот уже запущен в системе!"}), 400
        
    api_key = request.form.get('api_key')
    api_secret = request.form.get('api_secret')
    STATE["selected_symbol"] = request.form.get('symbol', 'BTCUSDT')
    STATE["gui_user_capital"] = float(request.form.get('total_balance', 10000.0))
    # Чекбокс демо-режима: включён -> ключи и ордера идут в демо-контур Bybit.
    STATE["demo_mode"] = str(request.form.get('demo_mode', '')).lower() in ('1', 'on', 'true', 'yes')
    # Сбрасываем флаг остановки, чтобы новый запуск не был убит остатком старого сигнала.
    STATE["stop_requested"] = False

    mode_label = "демо" if STATE["demo_mode"] else "реальный счёт"
    database.save_system_status(f"Запуск на паре {STATE['selected_symbol']} ({mode_label})...",
                                0.0, STATE["selected_symbol"])

    STATE["thread"] = threading.Thread(
        target=run_bot_in_background, 
        args=(api_key, api_secret, STATE["selected_symbol"], STATE), 
        daemon=True
    )
    STATE["thread"].start()
    return jsonify({"message": "Сигнал на запуск отправлен!"})

@web_blueprint.route('/stop', methods=['POST'])
def stop_bot():
    bot_status, _, symbol = database.get_system_status()
    database.save_system_status("Остановлен 🛑", 0.0, symbol)
    # Помечаем остановку и на самом экземпляре бота: фоновый поток завершится
    # и НЕ станет перезапускать торговый цикл.
    STATE["stop_requested"] = True
    if STATE["instance"]:
        STATE["instance"].stop_requested = True
        STATE["instance"].is_cycle_active = False
    return jsonify({"message": "Сигнал на остановку зафиксирован!"})

@web_blueprint.route('/klines')
def get_klines():
    """Публичные свечи и тикер для графика цены. Сетевые сбои не роняют панель."""
    symbol = str(request.args.get('symbol', STATE["selected_symbol"])).upper()
    interval = str(request.args.get('interval', '1'))
    if interval not in ALLOWED_INTERVALS:
        interval = '1'
    try:
        limit = int(request.args.get('limit', 300))
    except (TypeError, ValueError):
        limit = 300
    limit = max(10, min(limit, 1000))

    try:
        return jsonify(get_chart_klines(symbol, interval, limit))
    except Exception as e:
        # Рынок/сеть недоступны - отдаём пустой набор, панель продолжает работать.
        logger.error(f"❌ Ошибка загрузки свечей {symbol} ({interval}): {e}")
        return jsonify({
            "symbol": symbol, "interval": interval, "candles": [],
            "last_price": 0.0, "change_24h_pct": 0.0, "error": str(e)
        })

@web_blueprint.route('/status')
def get_status():
    # 1. Достаем статус, баланс и АКТУАЛЬНУЮ ТОРГУЕМУЮ ПАРУ напрямую из MongoDB!
    bot_status, current_balance, symbol = database.get_system_status()
    
    # Если бот остановлен и в базе нет монеты, берем ту, что выбрана в интерфейсе
    if "Остановлен" in bot_status:
        symbol = STATE["selected_symbol"]
        current_balance = STATE["gui_user_capital"]

    # 2. Вытаскиваем все данные из Mongo строго по той монете, которую крутит бот
    clean_profit = database.get_total_profit(symbol)
    trades_history = database.get_recent_trades(symbol, limit=10)
    active_orders = database.get_active_grid_clean(symbol)
            
    return jsonify({
        "status": bot_status, 
        "balance": current_balance, 
        "profit": round(clean_profit, 4),
        "trades": trades_history,
        "active_orders": active_orders
    })
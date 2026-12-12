import logging
import threading
import time
from flask import Blueprint, render_template, request, jsonify
from pybit.unified_trading import HTTP
import database
import notifications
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
    # True — капитал цикла берётся с кошелька Bybit (по умолчанию), False —
    # из поля «Капитал торговли» на панели (ручной режим).
    "use_wallet_balance": True,
    # Последний прочитанный свободный USDT-баланс кошелька (для панели, когда бот остановлен).
    "last_wallet_balance": 0.0,
    # False — боевой счёт Bybit (api.bybit.com), True — демо-контур
    # (api-demo.bybit.com, нужны отдельные демо-ключи). Меняется чекбоксом на панели.
    "demo_mode": False,
    # Реквизиты Telegram для уведомлений (поля панели). Пустые -> fallback на
    # переменные окружения TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID.
    "telegram_token": "",
    "telegram_chat_id": ""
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
    display_balance = current_balance if current_balance > 0 else (
        STATE["last_wallet_balance"] or STATE["gui_user_capital"])
    return render_template('index.html', status=bot_status, symbol=symbol, 
                           balance=display_balance, 
                           profit=clean_profit, symbols=get_all_bybit_spot_symbols())

@web_blueprint.route('/start', methods=['POST'])
def start_bot():
    # Блокируем повторный запуск, только если поток бота РЕАЛЬНО жив.
    # Статус в Mongo может остаться «Работает» после перезапуска контейнера,
    # когда поток уже мёртв - тогда Start должен работать, а не блокироваться.
    if STATE["thread"] and STATE["thread"].is_alive():
        return jsonify({"message": "Бот уже запущен в системе!"}), 400
        
    api_key = request.form.get('api_key')
    api_secret = request.form.get('api_secret')
    STATE["selected_symbol"] = request.form.get('symbol', 'BTCUSDT')
    try:
        STATE["gui_user_capital"] = float(request.form.get('total_balance', 0) or 0)
    except (TypeError, ValueError):
        STATE["gui_user_capital"] = 0.0

    # Флаг «брать баланс с кошелька»: в форме hidden 0 + чекбокс 1.
    # Если поля нет вовсе (старый клиент) — по умолчанию берём кошелёк.
    wallet_flags = [str(v).lower() for v in request.form.getlist('use_wallet_balance')]
    STATE["use_wallet_balance"] = ('1' in wallet_flags or 'on' in wallet_flags
                                   or 'true' in wallet_flags) if wallet_flags else True
    # Чекбокс демо-режима: включён -> ключи и ордера идут в демо-контур Bybit.
    STATE["demo_mode"] = str(request.form.get('demo_mode', '')).lower() in ('1', 'on', 'true', 'yes')
    # Реквизиты Telegram: заполненные поля панели включают уведомления в этом
    # процессе (поток бота и Flask делят память). Пустые -> fallback на env.
    STATE["telegram_token"] = str(request.form.get('telegram_token', '') or '').strip()
    STATE["telegram_chat_id"] = str(request.form.get('telegram_chat_id', '') or '').strip()
    notifications.configure(STATE["telegram_token"], STATE["telegram_chat_id"])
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

@web_blueprint.route('/balance', methods=['POST'])
def get_wallet_balance():
    """
    USDT-баланс кошелька Bybit по введённым ключам — для кнопки «Узнать баланс».
    Возвращает баланс, замороженную под ордера сумму и свободный остаток.
    """
    api_key = request.form.get('api_key', '')
    api_secret = request.form.get('api_secret', '')
    if not api_key or not api_secret:
        return jsonify({"balance": 0.0, "free": 0.0, "locked": 0.0,
                        "error": "Не заданы API-ключи Bybit"}), 400
    demo_mode = str(request.form.get('demo_mode', '')).lower() in ('1', 'on', 'true', 'yes')
    try:
        session = HTTP(testnet=False, api_key=api_key, api_secret=api_secret,
                       recv_window=60000, demo=demo_mode)
        res = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
        list_info = res.get("result", {}).get("list", [])
        wallet = locked = 0.0
        if list_info:
            for c in list_info[0].get("coin", []):
                if c.get("coin") == "USDT":
                    wallet = float(c.get("walletBalance", 0.0) or 0.0)
                    locked = float(c.get("locked", 0.0) or 0.0)
                    break
        free = max(wallet - locked, 0.0)
        return jsonify({"balance": round(wallet, 2), "free": round(free, 2),
                        "locked": round(locked, 2), "error": ""})
    except Exception as e:
        logger.error(f"❌ Не удалось получить баланс кошелька: {e}")
        return jsonify({"balance": 0.0, "free": 0.0, "locked": 0.0,
                        "error": str(e)}), 502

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
        current_balance = STATE["last_wallet_balance"] or STATE["gui_user_capital"]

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
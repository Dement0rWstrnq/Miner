import threading
from flask import Blueprint, render_template, request, jsonify
from pybit.unified_trading import HTTP
import database
from .background import run_bot_in_background

web_blueprint = Blueprint('web', __name__)

STATE = {
    "instance": None,
    "thread": None,
    "status": "Остановлен 🛑",
    "selected_symbol": "BTCUSDT",
    "gui_user_capital": 10000.0,
    "clean_profit": 0.0,
    "stop_requested": False
}

def get_all_bybit_spot_symbols():
    try:
        session = HTTP(testnet=False)
        res = session.get_instruments_info(category="spot")
        symbols_list = res.get("result", {}).get("list", [])
        return sorted([item["symbol"] for item in symbols_list if item["symbol"].endswith("USDT")])
    except Exception:
        return ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BIRBUSDT"]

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
    # Сбрасываем флаг остановки, чтобы новый запуск не был убит остатком старого сигнала.
    STATE["stop_requested"] = False
    
    database.save_system_status(f"Запуск на паре {STATE['selected_symbol']}...", 0.0, STATE["selected_symbol"])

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
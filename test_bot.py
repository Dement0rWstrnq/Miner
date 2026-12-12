import logging
import time
import uuid
from backtest_engine import install_in_memory_database

# Smoke-тест должен идти без сети и без MongoDB: подменяем слой БД
# in-memory заглушкой (она же используется офлайн-бэктестом).
install_in_memory_database()
import database
import bot.core as bot_core
from bot import MartingaleGridBot  # Импортируем из нового пакета

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - [КОМПЛЕКСНЫЙ-ТЕСТ] - %(levelname)s - %(message)s'
)
logger = logging.getLogger("FullSuite")

mock_order_book = {}
virtual_market_balance = 10000.0

def create_mock_order_id():
    return f"ord_demo_{uuid.uuid4().hex[:12]}"

def run_ultimate_simulation():
    global virtual_market_balance
    print("\n" + "="*80 + "\n ЗАПУСК МОДУЛЬНОГО ТЕСТОВОГО КОМПЛЕКСА (БД + МАРТИНГЕЙЛ) \n" + "="*80)

    # Спецификации пары не запрашиваем у биржи: с фейковыми ключами pybit
    # подписывает публичный запрос и уходит в ретраи ErrCode 10002. Лимиты
    # рынка зададим вручную ниже (как в боевой конфигурации BTCUSDT).
    bot_core.BotCore._load_symbol_rules = lambda self: None

    bot = MartingaleGridBot(
        api_key="sim_key_modular", 
        api_secret="sim_secret_modular", 
        symbol="BTCUSDT", 
        testnet=False
    )
    
    # Подменяем методы на виртуальные заглушки
    bot.get_market_price = lambda: 80000.0
    bot.cancel_all_orders = lambda: logger.info("Заглушка API: Старые ордера очищены.")
    bot.get_wallet_balance_usdt = lambda: virtual_market_balance
    # start_new_cycle() без аргумента читает снимок кошелька — тоже заглушка.
    bot.get_usdt_wallet_snapshot = lambda: (virtual_market_balance, 0.0)
    
    def mock_place_order(side, qty, price=None, order_type="Limit", market_unit=None):
        o_id = create_mock_order_id()
        mock_order_book[o_id] = {
            "orderId": o_id,
            "symbol": bot.symbol,
            "side": side,
            "qty": str(qty),
            "price": str(price) if price else str(bot.get_market_price()),
            "orderStatus": "Filled"
        }
        return o_id

    bot.place_order_safe = mock_place_order

    def mock_get_order_history(category=None, symbol=None, orderId=None, **kwargs):
        """История ордера из mock-стакана: цена и объём исполнения без сети."""
        order = mock_order_book.get(str(orderId))
        if not order:
            return {"result": {"list": []}}
        price = float(order["price"])
        amount = float(order["qty"])   # для Market BUY qty передан в USDT
        return {"result": {"list": [{"avgPrice": str(price),
                                     "cumExecQty": str(amount / price)}]}}

    bot.session.get_order_history = mock_get_order_history

    bot.price_scale = 1
    bot.qty_scale = 6
    bot.min_qty = 0.000001
    bot.min_notional = 1.0

    # Запускаем Цикл №1
    bot.start_new_cycle()
    
    # Эмулируем падение и исполнение мартингейл-шага
    active_buy_id = bot.next_buy_order_id
    if active_buy_id and active_buy_id in mock_order_book:
        target_buy = mock_order_book[active_buy_id]
        ws_msg_buy = {"data": [target_buy]}
        logger.info("Тест WS: Исполняем страховочный ордер закупки...")
        bot.handle_ws_message(ws_msg_buy)
        
    print("\n" + "="*80 + "\n РЕЗУЛЬТАТЫ МОДУЛЬНОГО ТЕСТА \n" + "="*80)
    if bot.is_cycle_active and len(bot.active_sell_orders) > 0:
        print(" Модульная архитектура ядра и интеграция базы данных УСПЕШНО ПРОТЕСТИРОВАНЫ!")
    else:
        print(" Ошибка: Сетка ордеров не сформировалась в процессе теста.")

    check_resolve_cycle_capital()


def check_resolve_cycle_capital():
    """Проверяет выбор капитала: кошелёк / панель / ошибка чтения / честный ноль."""
    from types import SimpleNamespace
    from web.background import resolve_cycle_capital

    fake_wallet = SimpleNamespace(symbol="ETHUSDT",
                                  get_usdt_wallet_snapshot=lambda: (130.0, 5.0))
    state = {"use_wallet_balance": True, "gui_user_capital": 100.0, "clean_profit": 0.0}
    capital, _ = resolve_cycle_capital(fake_wallet, state)
    assert abs(capital - 125.0) < 1e-9, f"кошелёк: ожидали 125, получили {capital}"
    assert abs(state["last_wallet_balance"] - 125.0) < 1e-9

    state_manual = {"use_wallet_balance": False, "gui_user_capital": 100.0, "clean_profit": 0.0}
    capital_manual, _ = resolve_cycle_capital(fake_wallet, state_manual)
    assert abs(capital_manual - 100.0) < 1e-9, f"панель: ожидали 100, получили {capital_manual}"

    fake_error = SimpleNamespace(symbol="ETHUSDT", get_usdt_wallet_snapshot=lambda: None)
    state_error = {"use_wallet_balance": True, "gui_user_capital": 100.0, "clean_profit": 0.0}
    capital_error, _ = resolve_cycle_capital(fake_error, state_error)
    assert abs(capital_error - 100.0) < 1e-9, f"ошибка API: ожидали fallback 100, получили {capital_error}"

    fake_zero = SimpleNamespace(symbol="ETHUSDT", get_usdt_wallet_snapshot=lambda: (0.0, 0.0))
    state_zero = {"use_wallet_balance": True, "gui_user_capital": 100.0, "clean_profit": 0.0}
    capital_zero, _ = resolve_cycle_capital(fake_zero, state_zero)
    assert capital_zero == 0.0, f"честный ноль: ожидали 0 (без fallback), получили {capital_zero}"

    print(" Проверка выбора капитала (кошелёк/панель/ошибка/ноль) ПРОЙДЕНА!")

if __name__ == "__main__":
    run_ultimate_simulation()
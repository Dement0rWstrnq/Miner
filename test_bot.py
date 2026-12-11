import logging
import time
import uuid
import database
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
    
    bot = MartingaleGridBot(
        api_key="sim_key_modular", 
        api_secret="sim_secret_modular", 
        symbol="BTCUSDT", 
        testnet=False
    )
    
    # Подменяем методы на виртуальные заглушки
    bot._load_symbol_rules = lambda: None
    bot.get_market_price = lambda: 80000.0
    bot.cancel_all_orders = lambda: logger.info("Заглушка API: Старые ордера очищены.")
    bot.get_wallet_balance_usdt = lambda: virtual_market_balance
    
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

if __name__ == "__main__":
    run_ultimate_simulation()
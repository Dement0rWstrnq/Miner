import os
import time
import logging
from pybit.unified_trading import WebSocket
from bot import MartingaleGridBot  # Импортируем наш новый склеенный класс

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("MartingaleWSBot")

def main():
    # Ключи читаем из переменных окружения, чтобы не хранить секреты в коде.
    API_KEY = os.environ.get("BYBIT_API_KEY", "")
    API_SECRET = os.environ.get("BYBIT_API_SECRET", "")
    SYMBOL = os.environ.get("BYBIT_SYMBOL", "BTCUSDT")

    if not API_KEY or not API_SECRET:
        logger.error("❌ Не заданы переменные окружения BYBIT_API_KEY / BYBIT_API_SECRET.")
        logger.error("   Задайте их перед запуском, например:")
        logger.error("   $env:BYBIT_API_KEY='...'; $env:BYBIT_API_SECRET='...'")
        return

    # Инициализируем бота (теперь вся логика core, orders, cycles под капотом)
    bot = MartingaleGridBot(
        api_key=API_KEY,
        api_secret=API_SECRET,
        symbol=SYMBOL,
        testnet=False
    )

    # Пробуем восстановить старую сетку через инструмент подсейва
    has_saved_state = bot.recover_state_from_exchange()

    if not has_saved_state:
        wallet_balance = bot.get_wallet_balance_usdt()
        bot.start_new_cycle(wallet_balance if wallet_balance > 0 else 10000.0)
    else:
        logger.info("Бот успешно подцепил старую сетку ордеров из биржи/БД и продолжает слежение.")

    # Подключаем приватный WebSocket-стрим для отслеживания исполнения ордеров
    ws_private = WebSocket(
        testnet=bot.testnet,
        channel_type="private",
        api_key=API_KEY,
        api_secret=API_SECRET,
        demo=True
    )

    ws_private.order_stream(callback=bot.handle_ws_message)
    logger.info("WebSocket успешно подключен к новой модульной структуре. Ожидание событий...")

    try:
        while True:
            if not bot.is_cycle_active:
                wallet_balance = bot.get_wallet_balance_usdt()
                bot.start_new_cycle(wallet_balance if wallet_balance > 0 else 10000.0)
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем.")

if __name__ == "__main__":
    main()
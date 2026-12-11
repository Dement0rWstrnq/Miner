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
    # BYBIT_DEMO=1 — торговля в демо-контуре Bybit (api-demo.bybit.com).
    # Для него нужны ОТДЕЛЬНЫЕ ключи из демо-аккаунта, боевые там не подходят.
    DEMO = os.environ.get("BYBIT_DEMO", "0").strip().lower() in ("1", "true", "yes", "on")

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
        testnet=False,
        demo=DEMO
    )

    # Проверяем доступ к API до торговли: при неверном контуре (боевые ключи в
    # демо или демо-ключи на бою) биржа отвечает ErrCode 10003 и ордеров не будет.
    api_ok, api_error = bot.verify_api_credentials()
    if not api_ok:
        logger.error(f"❌ Нет доступа к API Bybit ({bot.environment_label}): {api_error}")
        logger.error("   Проверьте контур: BYBIT_DEMO=1 требует ключи демо-аккаунта.")
        return

    # Пробуем восстановить старую сетку через инструмент подсейва
    has_saved_state = bot.recover_state_from_exchange()

    if not has_saved_state:
        wallet_balance = bot.get_wallet_balance_usdt()
        if not bot.start_new_cycle(wallet_balance if wallet_balance > 0 else 10000.0):
            logger.error("❌ Стартовый ордер не выставлен. Повторная попытка через 10 секунд...")
    else:
        logger.info("Бот успешно подцепил старую сетку ордеров из биржи/БД и продолжает слежение.")

    # Подключаем приватный WebSocket-стрим для отслеживания исполнения ордеров
    # (контур WS обязан совпадать с контуром REST-сессии).
    ws_private = WebSocket(
        testnet=bot.testnet,
        channel_type="private",
        api_key=API_KEY,
        api_secret=API_SECRET,
        demo=DEMO
    )

    ws_private.order_stream(callback=bot.handle_ws_message)
    logger.info("WebSocket успешно подключен к новой модульной структуре. Ожидание событий...")

    try:
        while True:
            if not bot.is_cycle_active:
                wallet_balance = bot.get_wallet_balance_usdt()
                if not bot.start_new_cycle(wallet_balance if wallet_balance > 0 else 10000.0):
                    # Стартовый ордер не встал — не крутим цикл вхолостую, даём паузу.
                    logger.error("❌ Цикл не начат. Повторная попытка через 10 секунд...")
                    time.sleep(10)
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем.")

if __name__ == "__main__":
    main()
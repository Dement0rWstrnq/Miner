import time
import logging
import database
import notifications

logger = logging.getLogger("MartingaleWSBot")

# Интервал (сек) между повторными попытками восстановить отсутствующий страховочный BUY.
INSURANCE_RETRY_INTERVAL = 5.0

# Грейс-период (сек) после старта цикла: аудит не трогает сетку, пока ордера встают на бирже.
AUDIT_GRACE_PERIOD = 5.0

# Пауза (сек) перед повторной попыткой старта цикла, если стартовый ордер не выставился.
START_RETRY_DELAY = 10.0

# Минимальный капитал цикла: 4 продажи по ~5% капитала должны проходить
# минимальный ордер биржи (minOrderAmt). Иначе round_qty «дотянет» продажи до
# минимума и сетка станет несбалансированной. Для ETHUSDT это ~100 USDT.
MIN_CYCLE_NOTIONAL_FACTOR = 20


def resolve_cycle_capital(bot, shared_state):
    """
    Капитал нового цикла: по умолчанию — свободный USDT с кошелька Bybit.
    Если галочка «брать с кошелька» снята — капитал из настроек панели + профит.

    Возвращает (капитал, человекочитаемый источник). При ошибке чтения
    кошелька используется запасной вариант (панель), о чём пишется warning.
    """
    shared_state["clean_profit"] = database.get_total_profit(bot.symbol)

    if shared_state.get("use_wallet_balance", True):
        snapshot = bot.get_usdt_wallet_snapshot()
        if snapshot is not None:
            wallet, locked = snapshot
            free = max(wallet - locked, 0.0)
            shared_state["last_wallet_balance"] = free
            logger.info(f"💰 USDT на кошельке: {wallet:.2f} (в ордерах {locked:.2f}, "
                        f"свободно {free:.2f})")
            return free, "кошелёк Bybit"
        logger.warning("⚠️ Не удалось прочитать USDT-баланс кошелька — "
                       "берём капитал из настроек панели.")

    try:
        panel_capital = float(shared_state.get("gui_user_capital", 0.0) or 0.0)
    except (TypeError, ValueError):
        panel_capital = 0.0
    capital = panel_capital + shared_state["clean_profit"]
    return capital, "настройки панели + профит"


def run_single_audit(bot):
    """
    Один проход резервного аудита БЕЗ блокировок и БЕЗ задержек: вызывающий код
    сам управляет bot.lock и паузой между тиками.

    Функция вынесена из цикла, чтобы логика аудита (Правило B, сторож, сверка
    Mongo <-> биржа) существовала ровно в одном месте и переиспользовалась как
    фоновым потоком (run_bot_in_background), так и офлайн-бэктестом
    (backtest_engine.py). Так бэктест проверяет НАСТОЯЩИЙ код, а не его копию.

    Возвращает строковый код результата:
      "grace"    - идёт грейс-период после старта цикла (правила пропущены);
      "finished" - все продажи закрыты, цикл нужно перезапустить;
      "ok"       - обычный проход (правила A/B и сторож отработали).
    """
    # 1. Запрашиваем реальные открытые ордера с биржи Bybit
    res = bot.session.get_open_orders(category="spot", symbol=bot.symbol)
    open_orders = res.get("result", {}).get("list", [])

    exchange_order_ids = [str(o.get("orderId")) for o in open_orders]
    current_exchange_sells = [o for o in open_orders if o.get("side") == "Sell"]
    insurance_buy_order = next((o for o in open_orders if o.get("side") == "Buy"), None)

    # 2. СВЕРКА С БАЗОЙ ДАННЫХ MONGODB (Резерв для упавшего WebSocket)
    mongo_grid = database.get_active_grid_clean(bot.symbol)
    sell_executed = False  # Флаг исполнения продажи в текущем тике (для Правила B)

    for mongo_order in mongo_grid:
        m_id = str(mongo_order["order_id"])

        # Если ордер есть в Mongo, но исчез с биржи Bybit - ОН ИСПОЛНИЛСЯ!
        if m_id not in exchange_order_ids:
            # Цена ордера (лимит) берётся из Mongo (поле price/order_price), а цена
            # закупки - из purchase_price. Так профит считается корректно и
            # не зависит от задержки истории ордера на бирже.
            exec_price = float(mongo_order["price"])
            buy_price = None
            if mongo_order["side"] == "Sell":
                buy_price = mongo_order.get("purchase_price") or bot.order_purchase_prices.get(m_id, exec_price / 1.011)

            # Фиксируем сделку в истории Mongo trades
            added_profit = database.check_and_fix_executed_order(
                order_id=m_id,
                symbol=bot.symbol,
                side=mongo_order["side"],
                price=exec_price,
                qty=mongo_order["qty"],
                purchase_price=buy_price
            )

            # А: Если исполнился ордер ПРОДАЖИ (Тейк-Профит)
            if mongo_order["side"] == "Sell":
                if m_id in bot.active_sell_orders:
                    bot.active_sell_orders.remove(m_id)
                bot.total_profit += added_profit
                bot.total_balance += added_profit
                sell_executed = True

                # Уведомление в Telegram об исполнении продажи (асинхронно).
                notifications.notify_sell_filled(
                    bot, exec_price, mongo_order["qty"], added_profit,
                    purchase_price=buy_price, source="резервный аудит"
                )

                if len(bot.active_sell_orders) == 0:
                    logger.info("🎯 Резервный аудит: Все продажи закрыты! Перезапуск цикла...")
                    bot.is_cycle_active = False

            # Б: Если исполнился ордер ПОКУПКИ (Страховочный шаг)
            elif mongo_order["side"] == "Buy":
                logger.info(f"🚨 Резервный аудит зафиксировал исполнение BUY ордера {m_id}. Создаем Тейк-Профит...")

                exec_price = float(mongo_order["price"])
                exec_qty = float(mongo_order["qty"])

                # 1. Математически рассчитываем параметры нового Тейк-Профита (Продажи)
                tp_price = bot.round_price(exec_price * (1 + 0.011))
                tp_qty = bot.round_qty(exec_qty * 0.998, tp_price)

                # 2. ПРИНУДИТЕЛЬНО ВЫСТАВЛЯЕМ ОРДЕР НА ПРОДАЖУ НА БИРЖУ
                s_id = bot.place_order_safe(side="Sell", qty=tp_qty, price=tp_price)
                if s_id:
                    bot.active_sell_orders.append(s_id)
                    if not hasattr(bot, 'order_purchase_prices'):
                        bot.order_purchase_prices = {}
                    bot.order_purchase_prices[s_id] = exec_price
                    # Фиксируем цену закупки и цену ордера для корректного профита
                    database.add_active_order(s_id, bot.symbol, "Sell", exec_price, tp_qty, order_price=tp_price)
                    logger.info(f"🟢 Резервный аудит успешно выставил Sell ордер: {s_id} на цену {tp_price}")
                else:
                    logger.error("❌ Резервный аудит: не удалось выставить Тейк-Профит по исполненному BUY!")

                # 3. Сдвигаем сетку Мартингейла и ставим следующий страховочный BUY.
                # Правило A: следующий BUY - на 0.9% ниже цены исполненной покупки.
                bot.current_buy_budget *= 1.1
                bot.last_buy_price = exec_price
                bot.place_insurance_buy()

                # Уведомление в Telegram об исполнении покупки (асинхронно).
                notifications.notify_buy_filled(
                    bot, exec_price, exec_qty, source="резервный аудит"
                )

    # Грейс-период: сразу после старта цикла сетку не трогаем.
    if time.time() - bot.start_time < AUDIT_GRACE_PERIOD:
        return "grace"

    # Если продаж в сетке не осталось (всё исполнилось) либо сетка не выставилась -
    # считаем цикл завершённым и просим вызывающий код запустить новый.
    if len(current_exchange_sells) == 0 and len(bot.active_sell_orders) == 0:
        bot.is_cycle_active = False
        return "finished"

    # 3. Трейлинг страховки (Правило B): переставляем BUY только после
    #    исполнения ПРОДАЖИ (цена пошла вверх) и только ВВЕРХ -
    #    на 1.5% ниже ближайшего (минимального) ордера продажи.
    if sell_executed and bot.is_cycle_active and insurance_buy_order and len(current_exchange_sells) > 0:
        current_buy_price = float(insurance_buy_order.get("price", 0))
        lowest_sell_price = min([float(s["price"]) for s in current_exchange_sells])
        target_buy_price = bot.round_price(lowest_sell_price * (1 - 0.015))

        # Правило B никогда не двигает BUY вниз
        if target_buy_price > current_buy_price and (target_buy_price - current_buy_price) > (current_buy_price * 0.0005):
            market_price = bot.get_market_price()
            # Защита от ErrCode 170193: лимитная покупка не может быть выше рынка.
            if market_price > 0 and target_buy_price >= market_price:
                logger.info("⚠️ Правило B: целевая цена BUY выше рынка - оставляем текущий ордер без изменений.")
            else:
                next_buy_qty = bot.round_qty(bot.current_buy_budget / target_buy_price, target_buy_price)
                # Сначала выставляем НОВЫЙ ордер и только после успеха отменяем
                # старый - так страховка не «теряется» из-за отклонённого ордера.
                new_buy_id = bot.place_order_safe(side="Buy", qty=next_buy_qty, price=target_buy_price)
                if new_buy_id:
                    bot.next_buy_order_id = new_buy_id
                    logger.info(f"🔄 Правило B: страховочный BUY переставлен на {target_buy_price} (ордер {new_buy_id})")
                    try:
                        database.remove_active_order(insurance_buy_order.get("orderId"))
                        bot.session.cancel_order(category="spot", symbol=bot.symbol, orderId=insurance_buy_order.get("orderId"))
                    except Exception as cancel_err:
                        logger.error(f"Не удалось отменить старый страховочный BUY: {cancel_err}")
                else:
                    logger.error("❌ Правило B: не удалось переставить страховочный BUY - сохраняем прежний ордер.")

    # 4. СТОРОЖ: если цикл активен и есть продажи, но страховочного BUY
    #    нет на бирже - восстанавливаем его (Правило B, под низкой продажей).
    if bot.is_cycle_active and insurance_buy_order is None and len(current_exchange_sells) > 0:
        if time.time() - bot._last_insurance_attempt >= INSURANCE_RETRY_INTERVAL:
            lowest_sell_price = min([float(s["price"]) for s in current_exchange_sells])
            logger.warning("🛡️ Страховочный BUY отсутствует на бирже - восстанавливаем его.")
            bot.place_insurance_buy(bot.round_price(lowest_sell_price * (1 - 0.015)))

    return "ok"

def run_bot_in_background(api_key, api_secret, symbol, shared_state):
    try:
        # Контур торговли выбирает пользователь на панели: боевой счёт или
        # демо-режим Bybit (у них РАЗНЫЕ ключи и разные адреса API).
        demo_mode = bool(shared_state.get("demo_mode", False))
        mode_label = "демо (demo trading)" if demo_mode else "реальный счёт"
        status_str = f"Запуск на паре {symbol} ({mode_label})..."
        database.save_system_status(status_str, 0.0, symbol)

        from bot import MartingaleGridBot
        bot = MartingaleGridBot(api_key=api_key, api_secret=api_secret, symbol=symbol,
                                testnet=False, demo=demo_mode)
        shared_state["instance"] = bot

        # Проверяем доступ к API ДО торговли: иначе бот «молча» крутил бы цикл,
        # панель показывала бы «Работает», а биржа отклоняла бы каждый ордер
        # (ErrCode 10003, если ключ боевого аккаунта передан в демо-контур и наоборот).
        api_ok, api_error = bot.verify_api_credentials()
        if not api_ok:
            logger.error(f"❌ Нет доступа к API Bybit ({bot.environment_label}): {api_error}")
            logger.error("   Проверьте, что API-ключ создан в том же контуре: боевой аккаунт "
                         "(api.bybit.com) либо демо-аккаунт (api-demo.bybit.com).")
            database.save_system_status(
                f"Ошибка: ключ не подходит для контура {bot.environment_label} 🔴", 0.0, symbol)
            return

        active_capital, capital_source = resolve_cycle_capital(bot, shared_state)
        logger.info(f"💰 Капитал цикла: {active_capital:.2f} USDT ({capital_source})")

        has_saved_state = bot.recover_state_from_exchange()
        if not has_saved_state:
            # Минимальный капитал для новой сетки: иначе 4 продажи по ~5%
            # не пройдут minOrderAmt и сетка будет несбалансированной.
            min_cycle_capital = bot.min_notional * MIN_CYCLE_NOTIONAL_FACTOR
            if active_capital < min_cycle_capital:
                message = (f"Ошибка: недостаточно USDT ({active_capital:.2f} < "
                           f"{min_cycle_capital:.2f}) 🔴")
                logger.error(f"❌ {message}")
                database.save_system_status(message, active_capital, symbol)
                return
            started = bot.start_new_cycle(active_capital)
        else:
            # При восстановлении капитал берём из настроек панели/кошелька, иначе
            # в статусе и на веб-панели будет отображаться 0.
            bot.total_balance = active_capital
            started = True

        # Если стартовый ордер не встал — «Работает» не пишем, иначе панель
        # врала бы: статус активен, а на бирже ни одного ордера.
        if not started:
            logger.error(f"❌ Цикл не начат: стартовый ордер на бирже не выставлен ({bot.environment_label}).")
            database.save_system_status(f"Ошибка: не удалось начать цикл ({symbol}) 🔴", 0.0, symbol)
            return

        status_str = f"Работает 🟢 (Пара: {symbol})"
        database.save_system_status(status_str, bot.total_balance, symbol)
        bot.start_time = time.time()

        while True:
            # 1. СНАЧАЛА проверяем сигнал остановки и НЕ перезаписываем его статусом «Работает».
            current_status, _, _ = database.get_system_status()
            if "Остановлен" in current_status or bot.stop_requested or shared_state.get("stop_requested"):
                bot.is_cycle_active = False
                bot.cancel_all_orders()
                database.save_system_status("Остановлен 🛑", bot.total_balance, symbol)
                logger.info("🛑 Получен сигнал остановки. Фоновый поток бота завершён.")
                break

            # 2. Если цикл завершился сам (все продажи закрыты) — запускаем новый.
            #    Статус «Работает» пишем ТОЛЬКО после успешного старта цикла.
            if not bot.is_cycle_active:
                with bot.lock:
                    bot.cancel_all_orders()
                    cycle_capital, capital_source = resolve_cycle_capital(bot, shared_state)
                    logger.info(f"💰 Капитал цикла: {cycle_capital:.2f} USDT ({capital_source})")
                    min_cycle_capital = bot.min_notional * MIN_CYCLE_NOTIONAL_FACTOR
                    cycle_error = ""
                    if cycle_capital < min_cycle_capital:
                        cycle_error = (f"Ошибка: недостаточно USDT ({cycle_capital:.2f} < "
                                       f"{min_cycle_capital:.2f}) 🔴")
                        started = False
                    else:
                        started = bot.start_new_cycle(cycle_capital)
                        bot.start_time = time.time()
                if not started:
                    if cycle_error:
                        logger.error(f"❌ {cycle_error}")
                        database.save_system_status(cycle_error, cycle_capital, symbol)
                    else:
                        logger.error(f"❌ Не удалось начать новый цикл ({symbol}). "
                                     f"Повтор через {START_RETRY_DELAY:.0f} с.")
                        database.save_system_status(
                            f"Ошибка: не удалось начать цикл ({symbol}) 🔴", bot.total_balance, symbol)
                    time.sleep(START_RETRY_DELAY)
                    continue
                database.save_system_status(status_str, bot.total_balance, symbol)
                continue

            # 3. Цикл реально активен — обновляем статус «Работает» с актуальным балансом.
            database.save_system_status(status_str, bot.total_balance, symbol)

            # 4. Один проход аудита строго под блокировкой: общий код с офлайн-бэктестом,
            #    чтобы правила A/B и сторож существовали ровно в одном месте.
            if not bot.lock.acquire(timeout=10):
                logger.warning("Аудит: блокировка занята, пропускаем тик.")
                time.sleep(1)
                continue
            try:
                run_single_audit(bot)
            except Exception as audit_error:
                logger.error(f"Ошибка фонового аудита: {audit_error}")
            finally:
                bot.lock.release()

            # 5. Пауза до следующего тика. Грейс-период и завершение цикла
            #    отработают наверху цикла при следующей итерации.
            time.sleep(1)

    except Exception as e:
        logger.error(f"Сбой фонового потока: {e}")
        database.save_system_status(f"Ошибка: {str(e)} 🔴", 0.0, symbol)


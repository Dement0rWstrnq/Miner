import time
import math
import logging
import database
import notifications

logger = logging.getLogger("MartingaleWSBot")

class BotCycles:
    def recover_state_from_exchange(self):
        logger.info("🔍 Запуск модуля 'Подсейв': восстановление состояния после сбоя связи...")
        try:
            # 1. Запрашиваем актуальные ордера с биржи
            res = self.session.get_open_orders(category="spot", symbol=self.symbol)
            open_orders = res.get("result", {}).get("list", [])
            
            exchange_order_ids = [order.get("orderId") for order in open_orders]
            
            # 2. Вытаскиваем то, что было сохранено в нашей БД до сбоя
            db_grid = database.get_active_grid_clean(self.symbol)
            
            if not exchange_order_ids:
                logger.info("На бирже нет открытых ордеров. Начинаем чистый цикл.")
                database.clear_active_grid(self.symbol)
                return False

            logger.info(f"Найдено ордеров на бирже: {len(exchange_order_ids)}, в БД: {len(db_grid)}")
            
            self.active_sell_orders = []
            self.next_buy_order_id = None
            if not hasattr(self, 'order_purchase_prices'):
                self.order_purchase_prices = {}

            # Синхронизируем: переносим данные из БД в оперативную память бота
            for db_order in db_grid:
                o_id = db_order["order_id"]
                
                # Если ордер из БД всё еще реально существует на бирже
                if o_id in exchange_order_ids:
                    if db_order["side"] == "Sell":
                        self.active_sell_orders.append(o_id)
                        self.order_purchase_prices[o_id] = db_order["purchase_price"]
                    elif db_order["side"] == "Buy":
                        self.next_buy_order_id = o_id
                        self.current_buy_budget = db_order["qty"] * db_order["purchase_price"]
                        self.last_buy_price = db_order["purchase_price"]
                else:
                    # Если в БД ордер есть, а на бирже его уже нет — значит, он
                    # ИСПОЛНИЛСЯ, пока бот был выключен. Фиксируем сделку в истории,
                    # иначе профит потеряется, а ордер молча исчезнет из сетки.
                    buy_price = db_order.get("purchase_price") if db_order["side"] == "Sell" else None
                    database.check_and_fix_executed_order(
                        order_id=o_id,
                        symbol=self.symbol,
                        side=db_order["side"],
                        price=db_order["price"],
                        qty=db_order["qty"],
                        purchase_price=buy_price
                    )
                    logger.info(f"♻️ Подсейв: ордер {o_id} ({db_order['side']}) исполнился во время простоя — записан в историю.")

            # Чистим БД от фантомных хвостов и добавляем то, чего не хватало
            for o_id in exchange_order_ids:
                if not any(d["order_id"] == o_id for d in db_grid):
                    order_data = next(o for o in open_orders if o.get("orderId") == o_id)
                    side = order_data.get("side")
                    price = float(order_data.get("price", 0))
                    qty = float(order_data.get("qty", 0))
                    
                    if side == "Sell":
                        self.active_sell_orders.append(o_id)
                        self.order_purchase_prices[o_id] = price / 1.011
                        database.add_active_order(o_id, self.symbol, "Sell", price / 1.011, qty)
                    elif side == "Buy":
                        self.next_buy_order_id = o_id
                        self.current_buy_budget = qty * price
                        self.last_buy_price = price
                        database.add_active_order(o_id, self.symbol, "Buy", price, qty)

            if len(self.active_sell_orders) > 0:
                self.is_cycle_active = True
                self.start_time = time.time()
                logger.info(f"✅ Успешная синхронизация! Восстановлено Тейк-Профитов: {len(self.active_sell_orders)}")
                return True
                
            return False
        except Exception as e:
            logger.error(f"Ошибка при восстановлении состояния: {e}")
            return False

    def place_insurance_buy(self, buy_price=None):
        """
        Надёжное выставление страховочного лимитного BUY.
        buy_price=None → Правило A: на 0.9% ниже цены последней закупки.
        Возвращает order_id либо None (с обязательной записью ошибки в лог).
        """
        # Фиксируем время попытки — сторож в фоновом аудите использует это поле
        # как кулдаун, чтобы не спамить биржу и не выставить дубль.
        self._last_insurance_attempt = time.time()
        try:
            if buy_price is None:
                base = self.last_buy_price if self.last_buy_price > 0 else self.start_price
                if base <= 0:
                    base = self.get_market_price()
                buy_price = self.round_price(base * (1 - 0.009))

            # Защита от ErrCode 170193: лимитная покупка на споте не может быть
            # выше рыночной цены, иначе биржа отклоняет ордер и страховка теряется.
            market = self.get_market_price()
            if market > 0 and buy_price >= market:
                logger.warning(f"⚠️ Цена страховки {buy_price} выше рынка {market} — снижаем под рынок.")
                buy_price = self.round_price(market * 0.999)

            budget = self.current_buy_budget if self.current_buy_budget > 0 else self.total_balance * 0.05
            if budget <= 0:
                budget = self.min_notional + 0.1
            qty = self.round_qty(budget / buy_price, buy_price)

            new_id = self.place_order_safe(side="Buy", qty=qty, price=buy_price)
            if new_id:
                self.next_buy_order_id = new_id
                logger.info(f"🛡️ Страховочный BUY выставлен: {new_id} на цену {buy_price} (объём {qty})")
            else:
                logger.error(f"❌ Не удалось выставить страховочный BUY на цену {buy_price}. Повторим позже.")
            return new_id
        except Exception as e:
            logger.error(f"Ошибка выставления страховочного BUY: {e}")
            return None

    def start_new_cycle(self, calculated_balance=None):
        """
        Старт нового торгового цикла: первая рыночная покупка + сетка продаж + страховка.

        calculated_balance=None — взять свободный USDT с кошелька Bybit ПОСЛЕ
        отмены старых ордеров (так ежемесячные пополнения подхватываются на
        старте каждого нового цикла). Явное число передают панель (ручной
        капитал) и офлайн-бэктест.

        Возвращает True, если цикл реально начат (стартовый ордер выставлен),
        и False, если стартовую покупку выставить не удалось. Паузу между
        повторными попытками делает вызывающий код (фоновый поток/main.py),
        чтобы не блокировать поток аудита и корректно реагировать на /stop.
        """
        logger.info(f"=== Запуск нового торгового цикла ({self.environment_label}) ===")
        self.cancel_all_orders()
        self.active_sell_orders = []
        self.next_buy_order_id = None
        self.order_purchase_prices = {}

        # Капитал цикла: явное значение либо свободный USDT с кошелька.
        if calculated_balance is None:
            snapshot = self.get_usdt_wallet_snapshot()
            if snapshot is None:
                logger.error("❌ Не удалось прочитать USDT-баланс кошелька. Повтор попытки позже.")
                return False
            wallet_balance, locked = snapshot
            calculated_balance = max(wallet_balance - locked, 0.0)
            logger.info(f"💰 Капитал с кошелька: {calculated_balance:.2f} USDT "
                        f"(walletBalance {wallet_balance:.2f}, locked {locked:.2f})")

        self.total_balance = float(calculated_balance)
        logger.info(f"💰 Капитал нового цикла: {self.total_balance:.2f} USDT "
                    f"({self.environment_label})")

        # Порог стратегии: 4 продажи по ~5% капитала должны проходить
        # минимальный ордер биржи. Иначе round_qty «дотянет» каждую продажу до
        # min_notional и сетка станет несбалансированной (продаст больше ETH,
        # чем куплено). Для ETHUSDT (minOrderAmt=5) это ~100 USDT.
        min_cycle_capital = self.min_notional * 20
        if self.total_balance < min_cycle_capital:
            logger.error(f"❌ Недостаточно капитала: {self.total_balance:.2f} USDT < "
                         f"{min_cycle_capital:.2f} USDT — минимум для сетки на {self.symbol}.")
            self.is_cycle_active = False
            return False

        # Сбрасываем цену старта, иначе новый цикл унаследует её из прошлого
        # и выставит сетку продаж по устаревшим ценам (биржа их отклонит).
        self.start_price = 0.0

        approx_price = self.get_market_price()
        if not approx_price or approx_price <= 0:
            logger.error("❌ Не удалось получить рыночную цену для старта цикла. Повтор попытки позже.")
            return False

        first_buy_budget = self.total_balance * 0.20
        market_buy_amount = round(first_buy_budget, self.price_scale)

        # ВАЖНО: для спотовой РЫНОЧНОЙ покупки qty — это сумма в USDT,
        # поэтому обязательно указываем marketUnit="quoteCoin".
        market_order_id = self.place_order_safe(
            side="Buy", qty=market_buy_amount, order_type="Market", market_unit="quoteCoin"
        )
        if not market_order_id:
            logger.error("❌ Не удалось выставить стартовую рыночную покупку. Повтор попытки позже.")
            return False
            
        time.sleep(1)
        actual_qty = 0.0
        # Пытаемся несколько раз получить реальную цену исполнения рыночной покупки:
        # из-за задержки биржи история ордера может быть ещё не готова.
        for _ in range(3):
            try:
                order_info = self.session.get_order_history(category="spot", symbol=self.symbol, orderId=market_order_id)
                orders_list = order_info.get("result", {}).get("list", [])
                if orders_list:
                    avg_price = float(orders_list[0].get("avgPrice", 0) or 0)
                    if avg_price > 0:
                        self.start_price = avg_price
                        actual_qty = float(orders_list[0].get("cumExecQty", 0) or 0)
                        break
            except Exception:
                pass
            time.sleep(1)
            
        if self.start_price == 0.0:
            self.start_price = approx_price
            actual_qty = self.round_qty(market_buy_amount / self.start_price, self.start_price)
            
        net_qty = actual_qty * 0.999
        factor = 10 ** self.qty_scale
        sell_part_qty = math.floor((net_qty / 4) * factor) / factor
        sell_part_qty = self.round_qty(sell_part_qty, self.start_price)
        
        # ВОЗВРАЩАЕМ ЦИКЛ СОЗДАНИЯ СЕТКИ ПРОДАЖ (SELL)
        for i in range(1, 5):
            sell_price = self.round_price(self.start_price * (1 + 0.011 * i))
            if i == 4:
                sell_part_qty = math.floor((net_qty - (sell_part_qty * 3)) * 0.998 * factor) / factor
                sell_part_qty = self.round_qty(sell_part_qty, sell_price)

            s_id = self.place_order_safe(side="Sell", qty=sell_part_qty, price=sell_price)
            if s_id:
                self.active_sell_orders.append(s_id)
                if not hasattr(self, 'order_purchase_prices'):
                    self.order_purchase_prices = {}
                self.order_purchase_prices[s_id] = self.start_price
                database.add_active_order(s_id, self.symbol, "Sell", self.start_price, sell_part_qty, order_price=sell_price)

        # Фиксируем бюджет страховочной закупки — от него будет расти
        # мартингейл-объем при каждом исполнении Buy (×1.1).
        target_buy_budget = self.total_balance * 0.05
        if target_buy_budget < self.min_notional:
            target_buy_budget = self.min_notional + 0.1
        self.current_buy_budget = target_buy_budget

        # Страховочный BUY (Правило A): на 0.9% ниже цены стартовой рыночной покупки.
        # Пока цена не пошла вверх, каждый следующий BUY встаёт на 0.9% ниже предыдущей покупки.
        self.last_buy_price = self.start_price
        self.place_insurance_buy(self.round_price(self.start_price * (1 - 0.009)))

        self.start_time = time.time()  # Фиксируем точное время старта
        self.is_cycle_active = True

        # Уведомление в Telegram о старте/перезапуске цикла (асинхронно).
        self.cycle_count += 1
        notifications.notify_cycle_started(
            self,
            restart=self.cycle_count > 1,
            reason="все продажи закрыты" if self.cycle_count > 1 else "старт бота"
        )
        return True
import logging
import database
import notifications

logger = logging.getLogger("MartingaleWSBot")

class BotWebSocket:
    def handle_ws_message(self, message):
        if not self.is_cycle_active: 
            return

        # Синхронизация с фоновым аудитом: WS-поток и поток аудита не должны
        # обрабатывать одно и то же исполнение параллельно (иначе дубли ордеров
        # и «двойной» мартингейл ×1.1 ×1.1).
        with self.lock:
            self._handle_ws_message_locked(message)

    def _handle_ws_message_locked(self, message):
        data_list = message.get("data", [])
        for order in data_list:
            if order.get("symbol") != self.symbol: 
                continue
                
            order_id = str(order.get("orderId", ""))
            side = str(order.get("side", ""))
            status = str(order.get("orderStatus", ""))
            
            exec_qty = float(order.get("execQty", 0) or 0)
            exec_price = float(order.get("avgPrice", 0) or order.get("price", 0))
            exec_fee = float(order.get("execFee", 0) or 0)
            
            if exec_qty > 0:
                logger.info(f"🔔 WS-Событие: Ордер {order_id} ({side}) статус: {status}, объем: {exec_qty} по цене {exec_price}")

            if status in ["Filled", "PartiallyFilled"] and exec_qty > 0:
                # 1. ГАРАНТИРОВАННАЯ ОБРАБОТКА СТРАХОВОЧНОГО ОРДЕРА ПОКУПКИ (Убрали сравнение ID)
                if side == "Buy":
                    logger.info(f"🎯 Зафиксировано исполнение закупки! Выставляем Тейк-Профит...")
                    
                    tp_price = self.round_price(exec_price * (1 + 0.011))
                    
                    # Защита объема: round_qty принудительно дотянет объем до лимита биржи (5 USDT)
                    tp_qty = self.round_qty(exec_qty * 0.998, tp_price)
                    
                    # Выставляем ордер на продажу
                    s_id = self.place_order_safe(side="Sell", qty=tp_qty, price=tp_price)
                    
                    if s_id:
                        self.active_sell_orders.append(s_id)
                        if not hasattr(self, 'order_purchase_prices'):
                            self.order_purchase_prices = {}
                        self.order_purchase_prices[s_id] = exec_price
                        # Синхронизируем Mongo: place_order_safe сохранил цену продажи как
                        # purchase_price, а для расчёта прибыли нужна цена закупки (exec_price).
                        # Без этого резервный аудит при падении WS считал бы профит отрицательным.
                        database.add_active_order(s_id, self.symbol, "Sell", exec_price, tp_qty, order_price=tp_price)
                        logger.info(f"🟢 Успешно выставлен новый Тейк-Профит: ID {s_id} на цену {tp_price}")
                    else:
                        logger.error("❌ Критическая ошибка: лимит Bybit отклонил ордер Sell. Блокируем шаг во избежание рекурсии.")
                        continue

                    # Сдвигаем сетку ниже только при ПОЛНОМ исполнении ордера на покупку
                    if status == "Filled":
                        database.remove_active_order(order_id)
                        
                        # Увеличиваем мартингейл-коэффициент объема (х1.1)
                        self.current_buy_budget *= 1.1
                        # Правило A: следующий BUY — на 0.9% ниже цены только что исполненной покупки
                        self.last_buy_price = exec_price
                        # Выставляем страховку через надёжный помощник: он сам
                        # логирует ошибку и защищает от отклонения биржей.
                        self.place_insurance_buy()

                        # Уведомление в Telegram об исполнении покупки (асинхронно).
                        notifications.notify_buy_filled(
                            self, exec_price, exec_qty, source="WebSocket"
                        )
                
                # 2. ОБРАБОТКА ИСПОЛНЕНИЯ ТЕЙК-ПРОФИТОВ (ПРОДАЖА)
                elif side == "Sell" and order_id in self.active_sell_orders:
                    if status == "Filled":
                        if order_id in self.active_sell_orders:
                            self.active_sell_orders.remove(order_id)
                        
                        database.remove_active_order(order_id)
                        
                        purchase_price = float(self.order_purchase_prices.get(order_id, exec_price / 1.011))
                        trade_profit = (exec_price * exec_qty) - (purchase_price * exec_qty) - exec_fee
                        
                        if trade_profit > 0.0:
                            self.total_profit += trade_profit
                            database.save_trade(order_id, self.symbol, "Sell", exec_price, exec_qty, exec_fee, trade_profit)
                            logger.info(f"💰 Фиксация профита! Ордер {order_id} закрыт. Чистая прибыль: +{trade_profit:.4f} USDT")

                        # Уведомление в Telegram об исполнении продажи (асинхронно).
                        notifications.notify_sell_filled(
                            self, exec_price, exec_qty, trade_profit,
                            purchase_price=purchase_price, source="WebSocket"
                        )

                        if len(self.active_sell_orders) == 0:
                            logger.info("🎯 ВСЕ ОРДЕРА НА ПРОДАЖУ УСПЕШНО ИСПОЛНЕНЫ! Запуск нового чистого цикла.")
                            database.clear_active_grid(self.symbol)
                            self.is_cycle_active = False

                            # Капитал нового цикла берём с кошелька (None): старые
                            # ордера будут отменены внутри start_new_cycle, после
                            # чего locked-суммы освободятся и баланс будет честным.
                            self.start_new_cycle()

            elif status == "Cancelled":
                database.remove_active_order(order_id)
                if side == "Sell" and order_id in self.active_sell_orders: 
                    self.active_sell_orders.remove(order_id)
                elif side == "Buy" and order_id == str(self.next_buy_order_id): 
                    self.next_buy_order_id = None
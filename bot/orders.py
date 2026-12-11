import time
import logging
import database  # Импортируем нашу базу данных

logger = logging.getLogger("MartingaleWSBot")

class BotOrders:
    def place_order_safe(self, side, qty, price=None, order_type="Limit", market_unit=None):
        """
        Безопасное выставление ордера.
        market_unit: для рыночных ордеров спота — "baseCoin" (по умолчанию) или
                     "quoteCoin" (когда qty передан в USDT, например первая закупка).
        """
        try:
            qty = float(qty)
            max_limit = 335000.0 if self.symbol == "BIRBUSDT" else 999999999.0
            
            if order_type == "Limit" and qty > max_limit:
                logger.warning(f"⚠️ Превышен лимит стакана ({max_limit}). Разбиваем ордер...")
                remaining_qty = qty
                last_order_id = None
                
                while remaining_qty > 0:
                    chunk_qty = min(remaining_qty, max_limit)
                    chunk_qty = self.round_qty(chunk_qty, float(price) if price else self.get_market_price())
                    
                    if chunk_qty >= self.min_qty:
                        params = {"category": "spot", "symbol": self.symbol, "side": side, "orderType": order_type, "qty": str(chunk_qty)}
                        if price: params["price"] = str(price)
                        res = self.session.place_order(**params)
                        last_order_id = res.get("result", {}).get("orderId")
                        
                        # СОХРАНЕНИЕ В БД: Записываем каждую часть составного ордера
                        if last_order_id and order_type == "Limit":
                            database.add_active_order(last_order_id, self.symbol, side, float(price) if price else self.get_market_price(), chunk_qty)
                        
                        time.sleep(0.2)
                    remaining_qty -= chunk_qty
                return last_order_id
                
            params = {"category": "spot", "symbol": self.symbol, "side": side, "orderType": order_type, "qty": str(qty)}
            if price: params["price"] = str(price)
            if market_unit: params["marketUnit"] = market_unit
            res = self.session.place_order(**params)
            order_id = res.get("result", {}).get("orderId")
            
            # СОХРАНЕНИЕ В БД: Если это обычный лимитный ордер, заносим его в базу активной сетки
            if order_id and order_type == "Limit":
                database.add_active_order(order_id, self.symbol, side, float(price) if price else self.get_market_price(), qty)
                
            return order_id
        except Exception as e:
            logger.error(f"Критическая ошибка при выставлении ордера {side}: {e}")
            return None

    def cancel_all_orders(self):
        try:
            self.session.cancel_all_orders(category="spot", symbol=self.symbol)
            # СОХРАНЕНИЕ В БД: Раз мы отменили всё на бирже, очищаем активную сетку этой монеты в базе
            database.clear_active_grid(self.symbol)
            logger.info("Все ордера отменены на бирже и в локальной БД.")
        except Exception as e:
            logger.error(f"Не удалось отменить ордера: {e}")
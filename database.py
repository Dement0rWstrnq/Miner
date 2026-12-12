import os
import logging
from pymongo import MongoClient
from datetime import datetime, timezone

logger = logging.getLogger("MartingaleWSBot")

# Подключение к MongoDB. В Docker/на сервере адрес задаётся переменной окружения
# MONGO_URI (например, mongodb://mongo:27017/), локально — localhost по умолчанию.
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017/")
client = MongoClient(MONGO_URI)

db = client["martingale_bot_db"]

trades_collection = db["trades"]
active_grid_collection = db["active_grid"]
system_collection = db["system_status"]  # Новая коллекция

# Индексы для быстродействия
trades_collection.create_index("order_id", unique=True)
active_grid_collection.create_index("order_id", unique=True)
active_grid_collection.create_index("symbol")

def save_system_status(status, balance, symbol):
    """Запись глобального состояния бота в MongoDB для синхронизации процессов."""
    try:
        system_collection.update_one(
            {"_id": "bot_state"},
            {"$set": {
                "status": str(status),
                "balance": float(balance),
                "symbol": str(symbol).upper(),
                "updated_at": datetime.now(timezone.utc)
            }},
            upsert=True
        )
    except Exception as e:
        logger.error(f"Ошибка записи статуса в Mongo: {e}")

def get_system_status():
    """Чтение глобального состояния бота из MongoDB во Flask."""
    try:
        doc = system_collection.find_one({"_id": "bot_state"})
        if doc:
            return doc.get("status", "Остановлен 🛑"), doc.get("balance", 0.0), doc.get("symbol", "BTCUSDT")
        return "Остановлен 🛑", 0.0, "BTCUSDT"
    except Exception:
        return "Остановлен 🛑", 0.0, "BTCUSDT"

def save_trade(order_id, symbol, side, price, qty, fee, profit):
    """Сохранение исполненного ордера в историю сделок Mongo."""
    try:
        trade_doc = {
            "order_id": str(order_id),
            "symbol": str(symbol).upper(),
            "side": str(side),
            "price": float(price),
            "qty": float(qty),
            "fee": float(fee),
            "profit": float(profit),
            "timestamp": datetime.now(timezone.utc)
        }
        trades_collection.update_one(
            {"order_id": str(order_id)},
            {"$set": trade_doc},
            upsert=True
        )
        logger.info(f"💾 [MongoDB] Сделка {order_id} успешно сохранена в историю.")
    except Exception as e:
        logger.error(f"Ошибка записи в Mongo (trades): {e}")

def get_total_profit(symbol):
    """Расчет суммарной чистой прибыли по монете через агрегацию Mongo."""
    try:
        pipeline = [
            {"$match": {"symbol": str(symbol).upper()}},
            {"$group": {"_id": "$symbol", "total": {"$sum": "$profit"}}}
        ]
        result = list(trades_collection.aggregate(pipeline))
        if result and len(result) > 0:
            return float(result[0]["total"])
        return 0.0
    except Exception as e:
        logger.error(f"Ошибка подсчета профита в Mongo: {e}")
        return 0.0

def add_active_order(order_id, symbol, side, purchase_price, qty, order_price=None):
    """Запись ордера текущей активной сетки (слепок стакана).
    purchase_price — цена закупки базового актива (для расчёта профита),
    order_price — цена выставления ордера (лимит)."""
    try:
        order_doc = {
            "order_id": str(order_id),
            "symbol": str(symbol).upper(),
            "side": str(side),
            "purchase_price": float(purchase_price),
            "order_price": float(order_price) if order_price is not None else float(purchase_price),
            "qty": float(qty),
            "updated_at": datetime.now(timezone.utc)
        }
        active_grid_collection.update_one(
            {"order_id": str(order_id)},
            {"$set": order_doc},
            upsert=True
        )
    except Exception as e:
        logger.error(f"Ошибка записи активного ордера in Mongo: {e}")

def remove_active_order(order_id):
    """Удаление ордера из сетки при его исполнении на бирже."""
    try:
        active_grid_collection.delete_one({"order_id": str(order_id)})
    except Exception as e:
        logger.error(f"Ошибка удаления активного ордера из Mongo: {e}")

def clear_active_grid(symbol):
    """Полная очистка сетки по монете при закрытии торгового цикла."""
    try:
        active_grid_collection.delete_many({"symbol": str(symbol).upper()})
        logger.info(f"🧹 [MongoDB] Активная сетка для пары {symbol} полностью зачищена.")
    except Exception as e:
        logger.error(f"Ошибка очистки сетки в Mongo: {e}")

def get_active_grid(symbol):
    """Получить список всех сохраненных активных ордеров из Mongo (для Подсейва)."""
    try:
        cursor = active_grid_collection.find({"symbol": str(symbol).upper()})
        return list(cursor)
    except Exception as e:
        logger.error(f"Ошибка чтения сетки из Mongo: {e}")
        return []

def _to_epoch_seconds(dt):
    """Перевод datetime из Mongo в epoch-секунды UTC (для маркеров графика).
    Старые документы могли писаться «наивным» временем - обрабатываем и это."""
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0

def get_recent_trades(symbol, limit=50):
    """Получить последние закрытые сделки по монете для Flask HTML таблицы.
    Поле ts (epoch-секунды UTC) добавлено для маркеров сделок на графике."""
    try:
        cursor = trades_collection.find({"symbol": str(symbol).upper()}).sort("timestamp", -1).limit(limit)
        trades_list = []
        for doc in cursor:
            time_str = doc["timestamp"].strftime("%Y-%m-%d %H:%M:%S")
            trades_list.append({
                "order_id": doc["order_id"],
                "side": doc["side"],
                "price": doc["price"],
                "qty": doc["qty"],
                "fee": doc["fee"],
                "profit": round(doc["profit"], 4),
                "time": time_str,
                "ts": _to_epoch_seconds(doc["timestamp"])
            })
        return trades_list
    except Exception as e:
        logger.error(f"Ошибка чтения истории из Mongo: {e}")
        return []

def get_active_grid_clean(symbol):
    """Получить список активных ордеров из Mongo для вывода на веб-панель."""
    try:
        cursor = active_grid_collection.find({"symbol": str(symbol).upper()})
        orders = []
        for doc in cursor:
            orders.append({
                "order_id": doc["order_id"],
                "side": doc["side"],
                "price": doc.get("order_price", doc["purchase_price"]),
                "purchase_price": doc["purchase_price"],
                "qty": doc["qty"]
            })
        return orders
    except Exception:
        return []

def check_and_fix_executed_order(order_id, symbol, side, price, qty, purchase_price=None):
    """
    Резервный фиксатор: если ордер исчез с биржи, убираем его из активной сетки
    и записываем в историю trades с расчетом прибыли.
    purchase_price: реальная цена закупки (для продаж). Если не передана,
    используется оценка price / 1.011.
    """
    try:
        # Убираем из активного стакана в Mongo
        active_grid_collection.delete_one({"order_id": str(order_id)})
        
        # Для ордеров Sell рассчитываем чистый профит
        profit = 0.0
        fee = float(qty) * float(price) * 0.001 # 0.1% комиссия спота Bybit
        
        if str(side) == "Sell":
            # Базовая цена закупки: переданная явно либо оценка на 1.1% ниже цены продажи
            if purchase_price is None:
                purchase_price = float(price) / 1.011
            purchase_price = float(purchase_price)
            profit = (float(price) * float(qty)) - (purchase_price * float(qty)) - fee
            
        # Записываем в историю trades
        trade_doc = {
            "order_id": str(order_id),
            "symbol": str(symbol).upper(),
            "side": str(side),
            "price": float(price),
            "qty": float(qty),
            "fee": fee,
            "profit": float(profit),
            "timestamp": datetime.now(timezone.utc)
        }
        trades_collection.update_one(
            {"order_id": str(order_id)},
            {"$set": trade_doc},
            upsert=True
        )
        logger.info(f"🚨 [Резервный Аудит] Ордер {order_id} зафиксирован как исполненный. Профит: +{profit:.4f} USDT")
        return profit
    except Exception as e:
        logger.error(f"Ошибка резервной фиксации ордера: {e}")
        return 0.0
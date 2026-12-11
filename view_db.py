from pymongo import MongoClient

def view_mongo_database():
    client = MongoClient("mongodb://localhost:27017/")
    db = client["martingale_bot_db"]
    
    print("\n" + "="*60 + "\n 📊 [MongoDB] ТАБЛИЦА АКТИВНЫХ ОРДЕРОВ В СТАКАНЕ \n" + "="*60)
    active_orders = list(db["active_grid"].find())
    if not active_orders:
        print("В стакане сейчас нет активных ордеров бота.")
    for row in active_orders:
        print(f"ID: {row.get('order_id')} | Пара: {row.get('symbol')} | Тип: {row.get('side')} | Цена закупки: {row.get('purchase_price')} | Объем: {row.get('qty')}")
        
    print("\n" + "="*60 + "\n 💰 [MongoDB] ИСТОРИЯ ЗАКРЫТЫХ СДЕЛОК И ПРОФИТА \n" + "="*60)
    trades = list(db["trades"].find().sort("timestamp", -1))
    if not trades:
        print("История сделок пока пуста. Ожидаем закрытия Тейк-Профитов...")
    for row in trades:
        time_str = row.get('timestamp').strftime('%Y-%m-%d %H:%M:%S') if row.get('timestamp') else "---"
        print(f"Время: {time_str} | ID: {row.get('order_id')} | Пара: {row.get('symbol')} | Цена продажи: {row.get('price')} | Чистый ПРОФИТ: +{row.get('profit')} USDT")

if __name__ == "__main__":
    view_mongo_database()
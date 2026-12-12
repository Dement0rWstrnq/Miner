"""
Офлайн-бэктест мартингейл-сеточного бота на ИСТОРИЧЕСКИХ свечах Bybit (спот).

Идея: берём реальную историю свечей ETHUSDT с публичного API Bybit и «прокручиваем»
через неё бота — так же, как он крутился бы вживую. Проверяем, что вся торговля
(стартовая закупка, сетка продаж, страховочный BUY, правила A и B, сторож,
перезапуск циклов) отрабатывает корректно — БЕЗ доступа к реальной бирже
и БЕЗ записи в боевую MongoDB.

Ключевые особенности реализации (по сравнению со старой версией файла):
  * Реальные свечи с Bybit (кэш на диске) + синтетический фолбэк без сети.
  * MongoDB полностью подменяется in-memory заглушкой (sys.modules["database"]),
    поэтому прогон не портит боевые данные и не требует запущенной Mongo.
  * Подменяется ТОЛЬКО bot.core.HTTP. Все методы бота (place_order_safe,
    start_new_cycle, handle_ws_message, cancel_all_orders, round_*) исполняются
    как в бою — тестируется реальный код, а не его копия.
  * Резервный аудит (правила A/B, сторож) вызывается из web.background.run_single_audit —
    тем же кодом, что и боевой фоновый поток.

Запуск:
    python backtest_engine.py                            # ETHUSDT, часовые свечи, год
    python backtest_engine.py --days 180 --interval 15
    python backtest_engine.py --drop-ws 0.3 --verbose    # проверить резервный аудит
    python backtest_engine.py --synthetic --days 30      # без сети (синтетика)
    python backtest_engine.py --days 365 --capital 130 --monthly-deposit 100
                                                         # сценарий «130 USDT + 100 USDT/мес»
"""

import argparse
import json
import logging
import math
import os
import random
import sys
import time
import types
from datetime import datetime, timezone

logger = logging.getLogger("MartingaleWSBot")

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(PROJECT_DIR, "backtest_cache")

# Комиссия спотовой торговли Bybit (taker): 0.1%.
SPOT_FEE_RATE = 0.001

# Длительность интервалов Bybit (мс) — для расчёта нужного числа свечей.
INTERVAL_MS = {
    "1": 60_000, "3": 180_000, "5": 300_000, "15": 900_000, "30": 1_800_000,
    "60": 3_600_000, "120": 7_200_000, "240": 14_400_000, "360": 21_600_000,
    "720": 43_200_000, "D": 86_400_000, "W": 604_800_000,
}

class InMemoryDatabase:
    """
    In-memory замена database.py: повторяет публичный контракт модуля, но хранит
    всё в памяти процесса. Это избавляет бэктест от MongoDB, исключает риск
    испортить боевые коллекции и делает прогон полностью детерминированным.
    """

    def __init__(self):
        self.trades = {}   # order_id -> документ сделки
        self.grid = {}     # order_id -> документ активной сетки
        self.status = {"status": "Остановлен 🛑", "balance": 0.0, "symbol": "BTCUSDT"}
        # Счётчики путей фиксации — помогают понять, работал ли резервный аудит.
        self.trades_via_ws = 0
        self.trades_via_audit = 0

    # ---- Сделки ----
    def save_trade(self, order_id, symbol, side, price, qty, fee, profit):
        self.trades[str(order_id)] = {
            "order_id": str(order_id), "symbol": str(symbol).upper(), "side": str(side),
            "price": float(price), "qty": float(qty), "fee": float(fee),
            "profit": float(profit), "timestamp": datetime.now(timezone.utc),
        }
        self.trades_via_ws += 1

    def get_total_profit(self, symbol):
        sym = str(symbol).upper()
        return float(sum(t["profit"] for t in self.trades.values() if t["symbol"] == sym))

    def get_recent_trades(self, symbol, limit=50):
        sym = str(symbol).upper()
        items = sorted((t for t in self.trades.values() if t["symbol"] == sym),
                       key=lambda t: t["timestamp"], reverse=True)[:limit]
        return [{"order_id": t["order_id"], "side": t["side"], "price": t["price"],
                 "qty": t["qty"], "fee": t["fee"], "profit": round(t["profit"], 4),
                 "time": t["timestamp"].strftime("%Y-%m-%d %H:%M:%S")} for t in items]

    # ---- Активная сетка ----
    def add_active_order(self, order_id, symbol, side, purchase_price, qty, order_price=None):
        self.grid[str(order_id)] = {
            "order_id": str(order_id), "symbol": str(symbol).upper(), "side": str(side),
            "purchase_price": float(purchase_price),
            "order_price": float(order_price) if order_price is not None else float(purchase_price),
            "qty": float(qty), "updated_at": datetime.now(timezone.utc),
        }

    def remove_active_order(self, order_id):
        self.grid.pop(str(order_id), None)

    def clear_active_grid(self, symbol):
        sym = str(symbol).upper()
        for oid in [k for k, v in self.grid.items() if v["symbol"] == sym]:
            del self.grid[oid]

    def get_active_grid(self, symbol):
        sym = str(symbol).upper()
        return [dict(v) for v in self.grid.values() if v["symbol"] == sym]

    def get_active_grid_clean(self, symbol):
        sym = str(symbol).upper()
        return [{"order_id": v["order_id"], "side": v["side"],
                 "price": v["order_price"], "purchase_price": v["purchase_price"],
                 "qty": v["qty"]} for v in self.grid.values() if v["symbol"] == sym]

    def check_and_fix_executed_order(self, order_id, symbol, side, price, qty, purchase_price=None):
        self.grid.pop(str(order_id), None)
        fee = float(qty) * float(price) * SPOT_FEE_RATE
        profit = 0.0
        if str(side) == "Sell":
            if purchase_price is None:
                purchase_price = float(price) / 1.011
            profit = (float(price) * float(qty)) - (float(purchase_price) * float(qty)) - fee
        self.trades[str(order_id)] = {
            "order_id": str(order_id), "symbol": str(symbol).upper(), "side": str(side),
            "price": float(price), "qty": float(qty), "fee": fee, "profit": float(profit),
            "timestamp": datetime.now(timezone.utc),
        }
        self.trades_via_audit += 1
        return float(profit)

    # ---- Глобальный статус ----
    def save_system_status(self, status, balance, symbol):
        self.status = {"status": str(status), "balance": float(balance), "symbol": str(symbol).upper()}

    def get_system_status(self):
        return self.status["status"], self.status["balance"], self.status["symbol"]


def install_in_memory_database():
    """
    Подменяет модуль database в sys.modules ДО импорта bot/web. Возвращает экземпляр,
    чтобы бэктест мог читать статистику (сделки, сетку, счётчики путей фиксации).
    """
    db = InMemoryDatabase()
    module = types.ModuleType("database")
    for name in ("save_trade", "get_total_profit", "get_recent_trades", "add_active_order",
                 "remove_active_order", "clear_active_grid", "get_active_grid",
                 "get_active_grid_clean", "check_and_fix_executed_order",
                 "save_system_status", "get_system_status"):
        setattr(module, name, getattr(db, name))
    sys.modules["database"] = module
    return db


# Запасные спецификации рынка, если их не удалось получить с биржи.
DEFAULT_SPECS = {
    "price_scale": 2, "qty_scale": 4, "min_qty": 0.0001, "min_notional": 5.0,
}


class BacktestExchange:
    """
    Виртуальная замена pybit HTTP-сессии. Реализует только те методы, которые
    вызывает бот, и эмулирует спотовый матчинг:
      * Market Buy (marketUnit=quoteCoin) — мгновенное исполнение по текущей цене;
      * Limit Buy/Sell — попадают в стакан и исполняются по диапазону High/Low свечи.
    Баланс ведётся честно (USDT + базовый актив + комиссии), поэтому профит и
    перезапуск циклов считаются на «живых» деньгах.
    """

    def __init__(self, symbol="ETHUSDT", start_price=2600.0, quote_balance=10000.0, specs=None):
        specs = specs or DEFAULT_SPECS
        self.symbol = symbol.upper()
        self.current_price = float(start_price)
        self.quote_balance = float(quote_balance)   # USDT
        self.base_balance = 0.0                     # базовый актив (ETH)
        self.price_scale = int(specs["price_scale"])
        self.qty_scale = int(specs["qty_scale"])
        self.min_qty = float(specs["min_qty"])
        self.min_notional = float(specs["min_notional"])

        self.open_orders = {}     # orderId -> ордер в стакане
        self.order_history = {}   # orderId -> исполненный/отменённый ордер
        self.initial_equity = float(quote_balance)
        self.total_fees = 0.0
        self.rejected_orders = 0
        self._seq = 0

    # ---- служебное ----
    def _new_id(self):
        self._seq += 1
        return f"bt-{self._seq:09d}"

    def _fee(self, qty, price):
        return float(qty) * float(price) * SPOT_FEE_RATE

    def equity(self):
        return self.quote_balance + self.base_balance * self.current_price

    # ---- публичные market endpoints (как у pybit HTTP) ----
    def get_instruments_info(self, **kwargs):
        return {"result": {"list": [{
            "symbol": self.symbol,
            "priceFilter": {"tickSize": str(10 ** -self.price_scale)},
            "lotSizeFilter": {
                "basePrecision": str(10 ** -self.qty_scale),
                "minOrderQty": str(self.min_qty),
                "minOrderAmt": str(self.min_notional),
            },
        }]}}

    def get_tickers(self, **kwargs):
        return {"result": {"list": [{"symbol": self.symbol, "lastPrice": str(self.current_price)}]}}

    def get_wallet_balance(self, **kwargs):
        return {"result": {"list": [{"coin": [{"coin": "USDT", "walletBalance": str(self.quote_balance)}]}]}}

    def get_open_orders(self, category="spot", symbol=None, **kwargs):
        return {"result": {"list": [dict(o) for o in self.open_orders.values()]}}


    # ---- Торговые операции ----
    def place_order(self, category="spot", symbol=None, side=None, orderType="Limit",
                    qty=None, price=None, marketUnit=None, **kwargs):
        qty = float(qty)

        if orderType == "Market":
            return self._market_order(side, qty, marketUnit)

        price = float(price) if price is not None else self.current_price
        # Биржа отклоняет лимитную покупку, если не хватает USDT.
        if side == "Buy" and (qty * price) > self.quote_balance + 1e-9:
            logger.warning(f"⚠️ [Бэктест] Отклонён лимитный BUY {qty}×{price}: не хватает USDT ({self.quote_balance:.2f}).")
            self.rejected_orders += 1
            return {"result": {"orderId": ""}}

        oid = self._new_id()
        self.open_orders[oid] = {
            "orderId": oid, "symbol": self.symbol, "side": side,
            "qty": qty, "price": price, "orderType": "Limit", "orderStatus": "New",
        }
        return {"result": {"orderId": oid}}

    def _market_order(self, side, qty, market_unit):
        price = self.current_price
        oid = self._new_id()

        if side == "Buy" and market_unit == "quoteCoin":
            # qty — это сумма в USDT (первая закупка цикла).
            amount = qty
            if amount > self.quote_balance + 1e-9:
                logger.warning(f"⚠️ [Бэктест] Отклонена рыночная ПОКУПКА: {amount:.2f} > баланса {self.quote_balance:.2f} USDT.")
                self.rejected_orders += 1
                return {"result": {"orderId": ""}}
            base_qty = amount / price
            fee = self._fee(base_qty, price)
            self.quote_balance -= amount + fee
            self.base_balance += base_qty
            self.total_fees += fee
            order = {"orderId": oid, "symbol": self.symbol, "side": "Buy", "orderType": "Market",
                     "avgPrice": price, "cumExecQty": base_qty, "orderStatus": "Filled",
                     "execFee": fee, "marketUnit": market_unit}
        else:
            # Рыночный ордер по базовому активу (на случай расширения логики).
            fee = self._fee(qty, price)
            if side == "Buy":
                if (qty * price) > self.quote_balance + 1e-9:
                    self.rejected_orders += 1
                    return {"result": {"orderId": ""}}
                self.quote_balance -= qty * price + fee
                self.base_balance += qty
            else:
                self.base_balance -= qty
                self.quote_balance += qty * price - fee
            self.total_fees += fee
            order = {"orderId": oid, "symbol": self.symbol, "side": side, "orderType": "Market",
                     "avgPrice": price, "cumExecQty": qty, "orderStatus": "Filled", "execFee": fee}

        self.order_history[oid] = dict(order)
        return {"result": {"orderId": oid}}

    def _execute_limit(self, oid, price):
        """Исполняет лимитный ордер из стакана по заданной цене (матчинг по свече)."""
        order = self.open_orders.get(oid)
        if not order:
            return None
        qty = order["qty"]
        fee = self._fee(qty, price)
        if order["side"] == "Sell":
            self.base_balance -= qty
            self.quote_balance += qty * price - fee
        else:
            self.quote_balance -= qty * price + fee
            self.base_balance += qty
        self.total_fees += fee

        executed = dict(order)
        executed["orderStatus"] = "Filled"
        executed["avgPrice"] = price
        executed["execQty"] = qty
        executed["execFee"] = fee
        del self.open_orders[oid]
        self.order_history[oid] = executed
        return executed

    def cancel_order(self, category="spot", symbol=None, orderId=None, **kwargs):
        oid = str(orderId)
        order = self.open_orders.pop(oid, None)
        if order:
            cancelled = dict(order)
            cancelled["orderStatus"] = "Cancelled"
            self.order_history[oid] = cancelled
            return {"result": {"orderId": oid}}
        return {"result": {}}

    def cancel_all_orders(self, category="spot", symbol=None, **kwargs):
        for oid in list(self.open_orders.keys()):
            cancelled = dict(self.open_orders.pop(oid))
            cancelled["orderStatus"] = "Cancelled"
            self.order_history[oid] = cancelled
        return {"result": {"list": []}}

    def get_order_history(self, category="spot", symbol=None, orderId=None, **kwargs):
        if orderId is not None:
            oid = str(orderId)
            order = self.order_history.get(oid) or self.open_orders.get(oid)
            return {"result": {"list": [dict(order)] if order else []}}
        return {"result": {"list": [dict(o) for o in self.order_history.values()]}}



def _interval_to_ms(interval):
    return INTERVAL_MS.get(str(interval), 3_600_000)


def fetch_instrument_specs(symbol):
    """Пробует взять реальные спецификации пары с публичного API Bybit."""
    try:
        from pybit.unified_trading import HTTP
        session = HTTP(testnet=False, timeout=20)
        info = session.get_instruments_info(category="spot", symbol=symbol)["result"]["list"][0]
        tick = float(info["priceFilter"]["tickSize"])
        base = float(info["lotSizeFilter"]["basePrecision"])
        return {
            "price_scale": int(-math.log10(tick)) if tick < 1 else 0,
            "qty_scale": int(-math.log10(base)) if base < 1 else 0,
            "min_qty": float(info["lotSizeFilter"]["minOrderQty"]),
            "min_notional": float(info["lotSizeFilter"].get("minOrderAmt", 5.0)),
        }
    except Exception as e:
        logger.warning(f"⚠️ Не удалось получить спецификации {symbol} с биржи ({e}) — беру значения по умолчанию.")
        return dict(DEFAULT_SPECS)


def fetch_klines_from_bybit(symbol, interval, days):
    """Скачивает историю свечей с публичного API Bybit (постранично, по 1000 шт)."""
    from pybit.unified_trading import HTTP
    session = HTTP(testnet=False, timeout=20)
    interval_ms = _interval_to_ms(interval)
    target = int(math.ceil(days * 86_400_000 / interval_ms))

    raw = []
    end = None
    while len(raw) < target:
        params = {"category": "spot", "symbol": symbol, "interval": str(interval), "limit": 1000}
        if end is not None:
            params["end"] = end
        page = session.get_kline(**params).get("result", {}).get("list", [])
        if not page:
            break
        raw.extend(page)
        end = int(page[-1][0]) - 1          # сдвигаемся к более старым свечам
        if len(page) < 1000:
            break

    # Bybit отдаёт свечи «новые -> старые». Приводим к хронологии и убираем дубли.
    raw.sort(key=lambda c: int(c[0]))
    seen, candles = set(), []
    for c in raw:
        ts = int(c[0])
        if ts in seen:
            continue
        seen.add(ts)
        candles.append({"time": ts, "open": float(c[1]), "high": float(c[2]),
                        "low": float(c[3]), "close": float(c[4]), "volume": float(c[5])})
    return candles[-target:] if len(candles) > target else candles


def generate_synthetic_candles(interval="60", days=365, start_price=2600.0, seed=42):
    """Резервный генератор синтетических свечей (когда нет доступа к сети)."""
    import numpy as np
    interval_ms = _interval_to_ms(interval)
    n = int(math.ceil(days * 86_400_000 / interval_ms))
    rng = np.random.default_rng(seed)
    dt = interval_ms / 86_400_000.0
    mu, sigma = 0.0001, 0.05
    rets = rng.normal(mu * dt, sigma * math.sqrt(dt), n)
    closes = start_price * np.exp(np.cumsum(rets))

    candles = []
    prev = start_price
    now = int(time.time() * 1000)
    for i, c in enumerate(closes):
        hi = max(prev, c) * (1 + abs(rng.normal(0, 0.015)))
        lo = min(prev, c) * (1 - abs(rng.normal(0, 0.015)))
        candles.append({"time": now - (n - i) * interval_ms, "open": float(prev),
                        "high": float(hi), "low": float(lo), "close": float(c), "volume": 0.0})
        prev = c
    return candles


def load_candles(symbol, interval, days, use_cache=True, synthetic=False, seed=42):
    """Возвращает свечи: из кэша, с Bybit или синтетику (в порядке приоритета)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(CACHE_DIR, f"{symbol}_{interval}_{days}d.json")

    if not synthetic and use_cache and os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("candles"):
                logger.info(f"📦 Свечи загружены из кэша {cache_file}: {len(data['candles'])} шт.")
                return data["candles"]
        except Exception as e:
            logger.warning(f"⚠️ Кэш свечей повреждён ({e}) — перекачиваю.")

    if not synthetic:
        try:
            candles = fetch_klines_from_bybit(symbol, interval, days)
            if candles:
                with open(cache_file, "w", encoding="utf-8") as f:
                    json.dump({"symbol": symbol, "interval": interval, "days": days, "candles": candles}, f)
                logger.info(f"⬇️ Скачано {len(candles)} свечей {symbol} с Bybit и сохранено в кэш.")
                return candles
            logger.warning("⚠️ Bybit вернул пустой список свечей — перехожу на синтетику.")
        except Exception as e:
            logger.warning(f"⚠️ Не удалось скачать свечи с Bybit ({e}) — перехожу на синтетику.")

    candles = generate_synthetic_candles(interval=interval, days=days, seed=seed)
    logger.info(f"🧪 Сгенерировано {len(candles)} синтетических свечей (офлайн-режим).")
    return candles



class BacktestRunner:
    """
    Прогоняет бота по списку свечей. На каждой свече:
      1. обновляет цену и матчит лимитные ордера по диапазону High/Low;
      2. доставляет боту WS-события об исполнениях (как боевой order_stream),
         с возможностью намеренно «терять» часть событий для проверки аудита;
      3. делает один проход резервного аудита (тот же код, что в web/background.py);
      4. при завершении цикла запускает новый;
      5. проверяет согласованность сетки в «БД» и на «бирже».
    """

    def __init__(self, exchange, bot, db, drop_ws_rate=0.0, seed=42,
                 initial_capital=10000.0, monthly_deposit=0.0, deposit_every_days=30.0):
        from web.background import run_single_audit
        self._run_single_audit = run_single_audit

        self.exchange = exchange
        self.bot = bot
        self.db = db
        self.drop_ws_rate = float(drop_ws_rate)
        self.rng = random.Random(seed)
        self.initial_capital = float(initial_capital)

        # Модель регулярных пополнений кошелька: раз в deposit_every_days дней на
        # виртуальный USDT-баланс зачисляется monthly_deposit. Бот увидит эти
        # деньги только при старте следующего цикла (как в боевой логике с
        # чтением баланса с кошелька), поэтому внутри активного цикла сетка и
        # мартингейл не меняются.
        self.monthly_deposit = max(float(monthly_deposit), 0.0)
        self.deposit_every_days = max(float(deposit_every_days), 1.0)
        self.deposit_every_ms = self.deposit_every_days * 86_400_000
        self._next_deposit_ts = None
        self.total_deposited = 0.0
        self.deposit_count = 0

        # Статистика прогона.
        self.candles = 0
        self.cycles = 0
        self.sell_fills = 0
        self.buy_fills = 0
        self.ws_delivered = 0
        self.ws_dropped = 0
        self.min_quote = exchange.quote_balance
        self.max_grid_size = 0
        self.grid_mismatches = 0
        self.grid_mismatch_samples = []
        self.negative_quote_breaches = 0
        self.negative_base_breaches = 0
        self.active_list_mismatches = 0
        self.base_dust_samples = []

        # Считаем циклы и «пыль» базового актива, оставшуюся на старте каждого цикла.
        orig_start = self.bot.start_new_cycle
        def wrapped_start(calculated_balance=None):
            self.cycles += 1
            self.base_dust_samples.append(exchange.base_balance)
            return orig_start(calculated_balance)
        self.bot.start_new_cycle = wrapped_start

    def start(self):
        self.bot.start_new_cycle(self.initial_capital)

    def process_candle(self, candle):
        self.candles += 1
        # Пополнения зачисляем в виртуальный кошелёк до торговли этой свечи:
        # дальше бот сможет использовать их только при старте нового цикла.
        self._apply_deposit_if_due(candle["time"])
        self.exchange.current_price = candle["close"]

        # 1. Матчинг лимитных ордеров по диапазону свечи.
        for order in self._match_limit_orders(candle):
            # 2. WS-событие об исполнении (как боевой order_stream).
            self._deliver_ws(order)

        # 3. Резервный аудит — реальный код из web/background.py.
        self.bot.start_time = 0.0   # часовые свечи >> грейс-периода: аудит активен сразу
        self._run_single_audit(self.bot)

        # 4. Если цикл завершился (через WS или аудит) — запускаем новый.
        if not self.bot.is_cycle_active:
            balance = max(self.bot.get_wallet_balance_usdt(), 0.0) or self.initial_capital
            logger.info(f"🔄 [Бэктест] Новый цикл на свече {_fmt_ts(candle['time'])}: "
                        f"баланс кошелька {balance:.2f} USDT")
            self.bot.start_new_cycle(balance)

        # 5. Проверки консистентности.
        self._check_consistency(candle)


    def _apply_deposit_if_due(self, candle_time_ms):
        """
        Пополнение виртуального USDT-баланса по расписанию (модель ежемесячных
        взносов). Первое пополнение — через deposit_every_days после первой
        свечи, дальше с тем же шагом. Бот подхватит деньги на старте следующего
        цикла через get_wallet_balance_usdt(), как и в боевом режиме.
        """
        if self.monthly_deposit <= 0:
            return
        if self._next_deposit_ts is None:
            self._next_deposit_ts = candle_time_ms + self.deposit_every_ms
        while candle_time_ms >= self._next_deposit_ts:
            self.exchange.quote_balance += self.monthly_deposit
            self.total_deposited += self.monthly_deposit
            self.deposit_count += 1
            logger.info(f"💵 [Бэктест] Пополнение #{self.deposit_count}: "
                        f"+{self.monthly_deposit:.2f} USDT "
                        f"(баланс {self.exchange.quote_balance:.2f})")
            self._next_deposit_ts += self.deposit_every_ms

    def _match_limit_orders(self, candle):
        """
        Определяет, какие лимитные ордера исполнились внутри свечи.
        Заявка на продажу срабатывает, если High свечи дошёл до её цены; заявка на
        покупку — если Low опустился до её цены. Порядок внутри свечи приближаем
        по телу свечи: растущая -> сначала продажи, падающая -> сначала покупки.
        """
        high, low = candle["high"], candle["low"]
        bullish = candle["close"] >= candle["open"]
        snapshot = [dict(o) for o in self.exchange.open_orders.values()]

        sell_hits = sorted((o for o in snapshot if o["side"] == "Sell" and high >= o["price"]),
                           key=lambda o: o["price"])
        buy_hits = sorted((o for o in snapshot if o["side"] == "Buy" and low <= o["price"]),
                          key=lambda o: -o["price"])
        ordered = (sell_hits + buy_hits) if bullish else (buy_hits + sell_hits)

        executed = []
        for o in ordered:
            if o["orderId"] not in self.exchange.open_orders:
                continue  # ордер уже отменён/исполнен в этой же свече
            done = self.exchange._execute_limit(o["orderId"], o["price"])
            if done:
                executed.append(done)
                if done["side"] == "Sell":
                    self.sell_fills += 1
                else:
                    self.buy_fills += 1
        return executed

    def _deliver_ws(self, order):
        """Доставляет боту WS-событие об исполнении (может быть пропущено намеренно)."""
        if self.drop_ws_rate > 0 and self.rng.random() < self.drop_ws_rate:
            self.ws_dropped += 1
            return
        self.ws_delivered += 1
        self.bot.handle_ws_message({"data": [{
            "orderId": order["orderId"], "symbol": self.exchange.symbol, "side": order["side"],
            "orderStatus": "Filled", "execQty": str(order["qty"]), "avgPrice": str(order["price"]),
            "execFee": str(order.get("execFee", 0.0)), "price": str(order["price"]),
        }]})

    def _check_consistency(self, candle):
        """Проверяет базовые инварианты после каждой свечи."""
        quote = self.exchange.quote_balance
        self.min_quote = min(self.min_quote, quote)
        if quote < -1e-6:
            self.negative_quote_breaches += 1
        if self.exchange.base_balance < -1e-9:
            self.negative_base_breaches += 1

        # Активная сетка в «БД» и стакан виртуальной биржи должны совпадать побитово.
        db_ids = set(self.db.grid.keys())
        ex_ids = set(self.exchange.open_orders.keys())
        if db_ids != ex_ids:
            self.grid_mismatches += 1
            if len(self.grid_mismatch_samples) < 5:
                self.grid_mismatch_samples.append((candle["time"], sorted(db_ids ^ ex_ids)))
        self.max_grid_size = max(self.max_grid_size, len(db_ids))

        # Список продаж в памяти бота должен совпадать с продажами в сетке «БД».
        db_sells = {oid for oid, v in self.db.grid.items() if v["side"] == "Sell"}
        if db_sells != set(self.bot.active_sell_orders):
            self.active_list_mismatches += 1


def _fmt_ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def print_report(cfg, candles, runner, exchange, db):
    first, last = candles[0], candles[-1]
    change = (last["close"] - first["open"]) / first["open"] * 100 if first["open"] else 0.0
    base_coin = cfg.symbol[:-4] if cfg.symbol.endswith("USDT") else cfg.symbol

    trades = list(db.trades.values())
    sells = [t for t in trades if t["side"] == "Sell"]
    wins = [t for t in sells if t["profit"] > 0]
    losses = [t for t in sells if t["profit"] <= 0]

    total_profit = db.get_total_profit(cfg.symbol)
    base_value = exchange.base_balance * exchange.current_price
    final_equity = exchange.equity()
    equity_change = final_equity - exchange.initial_equity
    equity_pct = equity_change / exchange.initial_equity * 100 if exchange.initial_equity else 0.0

    # Доходность с учётом пополнений: считаем от ВСЕХ вложенных денег, иначе
    # equity_pct (от стартового капитала) завышает результат при взносах.
    invested = exchange.initial_equity + runner.total_deposited
    result_to_invested = final_equity - invested
    invested_pct = result_to_invested / invested * 100 if invested else 0.0

    ok = lambda cond: "✅" if cond else "❌"
    line = "=" * 64

    print()
    print(line)
    print(f" 🏁 БЭКТЕСТ: {cfg.symbol} · интервал {cfg.interval} · {len(candles)} свечей")
    print(line)
    print(f" Период:                {_fmt_ts(first['time'])} → {_fmt_ts(last['time'])} (UTC)")
    print(f" Цена пары:             {first['open']:.2f} → {last['close']:.2f}  ({change:+.2f}%)")
    print(f" Стартовый капитал:     {exchange.initial_equity:.2f} USDT")
    if runner.monthly_deposit > 0:
        print(f" Пополнения:            {runner.monthly_deposit:.2f} USDT каждые "
              f"{runner.deposit_every_days:.0f} дн. "
              f"(всего {runner.deposit_count} = {runner.total_deposited:.2f} USDT)")
    mode = "синтетика" if cfg.synthetic else "история Bybit"
    if runner.drop_ws_rate > 0:
        mode += f", drop-WS {runner.drop_ws_rate:.0%}"
    print(f" Режим:                 {mode}")
    print(" ── Финансы ──────────────────────────────────────────────────")
    print(f" Остаток USDT:          {exchange.quote_balance:.2f}")
    print(f" Остаток {base_coin:<4}:          {exchange.base_balance:.6f} (≈ {base_value:.2f} USDT)")
    print(f" Итоговый капитал:      {final_equity:.2f} USDT  ({equity_pct:+.2f}%)")
    if runner.monthly_deposit > 0:
        print(f" Вложено всего:         {invested:.2f} USDT "
              f"(старт {exchange.initial_equity:.2f} + {runner.total_deposited:.2f})")
        print(f" Результат к вложенному: {result_to_invested:+.2f} USDT  ({invested_pct:+.2f}%)")
    print(f" Чистая прибыль сделок: {total_profit:+.2f} USDT")
    print(f" Комиссии вирт. биржи:  {exchange.total_fees:.2f} USDT")
    print(" ── Торговля ──────────────────────────────────────────────────")
    print(f" Свечей прокручено:     {runner.candles}")
    print(f" Завершено циклов:      {runner.cycles}")
    print(f" Продаж (Тейк-Профит):  {len(sells)}  (в плюс {len(wins)}, в минус {len(losses)})")
    print(f" Лимитных покупок BUY:  {runner.buy_fills}")
    print(f" Исполнений через WS:   {runner.ws_delivered} (пропущено намеренно {runner.ws_dropped})")
    print(f" Фиксаций через аудит:  {db.trades_via_audit} (страховочный путь, WS был недоступен)")
    print(" ── Проверки корректности ─────────────────────────────────────")
    print(f" {ok(runner.negative_quote_breaches == 0)} Баланс USDT не уходил в минус (минимум {runner.min_quote:.2f})")
    print(f" {ok(runner.negative_base_breaches == 0)} Баланс базового актива не уходил в минус")
    print(f" {ok(runner.grid_mismatches == 0)} Сетка Mongo ↔ биржа совпадала всегда (макс. {runner.max_grid_size})")
    print(f" {ok(runner.active_list_mismatches == 0)} Список продаж бота ↔ сетка Mongo совпадали всегда")
    print(f" {ok(exchange.rejected_orders == 0)} Виртуальная биржа не отклоняла ордера (отказов {exchange.rejected_orders})")
    if losses:
        worst = min(losses, key=lambda t: t["profit"])
        print(f"   ↳ убыточная продажа: цена {worst['price']:.2f}, qty {worst['qty']:.6f}, "
              f"профит {worst['profit']:+.4f} USDT (проверить purchase_price в Mongo)")
    if runner.grid_mismatch_samples:
        print("   ↳ первые расхождения (время, различающиеся id):")
        for ts, ids in runner.grid_mismatch_samples:
            print(f"     {_fmt_ts(ts)}: {ids}")
    if len(runner.base_dust_samples) >= 2:
        d0, d1 = runner.base_dust_samples[0], runner.base_dust_samples[-1]
        print(f" ℹ️ «Пыль» {base_coin} на старте цикла: {d0:.6f} → {d1:.6f} (накопление остатка)")
    print(line)
    print()


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Офлайн-бэктест мартингейл-сеточного бота на свечах Bybit (спот)."
    )
    p.add_argument("--symbol", default="ETHUSDT", help="Торговая пара (по умолчанию ETHUSDT).")
    p.add_argument("--interval", default="60", help="Интервал свечей Bybit: 1,5,15,30,60,240,D (по умолчанию 60).")
    p.add_argument("--days", type=int, default=365, help="Глубина истории в днях (по умолчанию 365).")
    p.add_argument("--capital", type=float, default=10000.0, help="Стартовый капитал в USDT.")
    p.add_argument("--monthly-deposit", type=float, default=0.0,
                   help="Сумма пополнения USDT по расписанию (0 — без пополнений).")
    p.add_argument("--deposit-every-days", type=float, default=30.0,
                   help="Период пополнений в днях (по умолчанию 30).")
    p.add_argument("--drop-ws", type=float, default=0.0,
                   help="Доля намеренно пропускаемых WS-событий (0..1) — проверка резервного аудита.")
    p.add_argument("--seed", type=int, default=42, help="Seed для синтетики и пропуска WS.")
    p.add_argument("--no-cache", action="store_true", help="Не использовать кэш свечей на диске.")
    p.add_argument("--synthetic", action="store_true", help="Не ходить в сеть, сгенерировать синтетические свечи.")
    p.add_argument("--verbose", action="store_true", help="Подробные логи бота (уровень INFO).")
    return p.parse_args(argv)


def setup_logging(verbose):
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                        format="%(asctime)s - %(levelname)s - %(message)s", force=True)


def run_backtest(argv=None):
    cfg = parse_args(argv)
    setup_logging(cfg.verbose)

    # 1. Подменяем Mongo на in-memory ДО импорта bot/web (модули bot/* импортируют database).
    db = install_in_memory_database()

    import bot.core
    from bot import MartingaleGridBot

    # 2. Свечи: кэш -> Bybit -> синтетика.
    candles = load_candles(cfg.symbol, cfg.interval, cfg.days,
                           use_cache=not cfg.no_cache, synthetic=cfg.synthetic, seed=cfg.seed)
    if len(candles) < 10:
        print("❌ Недостаточно свечей для бэктеста.")
        return 1

    # 3. Виртуальная биржа + ЕДИНСТВЕННАЯ подмена: pybit HTTP -> BacktestExchange.
    specs = DEFAULT_SPECS if cfg.synthetic else fetch_instrument_specs(cfg.symbol)
    exchange = BacktestExchange(symbol=cfg.symbol, start_price=candles[0]["close"],
                                quote_balance=cfg.capital, specs=specs)
    bot.core.HTTP = lambda **kwargs: exchange
    trading_bot = MartingaleGridBot(api_key="backtest", api_secret="backtest",
                                    symbol=cfg.symbol, testnet=False)

    # 4. Прогон.
    runner = BacktestRunner(exchange, trading_bot, db, drop_ws_rate=cfg.drop_ws,
                            seed=cfg.seed, initial_capital=cfg.capital,
                            monthly_deposit=cfg.monthly_deposit,
                            deposit_every_days=cfg.deposit_every_days)
    runner.start()
    print(f"🚀 Прогон {len(candles)} свечей {cfg.symbol}...")
    for i, candle in enumerate(candles, 1):
        runner.process_candle(candle)
        if cfg.verbose and i % 1000 == 0:
            print(f"   ... {i}/{len(candles)} свечей, циклов: {runner.cycles}, "
                  f"USDT: {exchange.quote_balance:.2f}")

    # 5. Отчёт.
    print_report(cfg, candles, runner, exchange, db)
    return 0


if __name__ == "__main__":
    sys.exit(run_backtest())


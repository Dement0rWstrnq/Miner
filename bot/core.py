import math
import time
import threading
import logging
from pybit.unified_trading import HTTP

logger = logging.getLogger("MartingaleWSBot")

class BotCore:
    def __init__(self, api_key, api_secret, symbol="BTCUSDT", testnet=False, demo=False):
        self.symbol = symbol.upper()
        self.testnet = testnet
        # ВАЖНО: demo прокидывается в HTTP-сессию явно.
        #   demo=False -> https://api.bybit.com       (боевой аккаунт, боевые ключи)
        #   demo=True  -> https://api-demo.bybit.com  (демо-контур Bybit, НУЖНЫ ОТДЕЛЬНЫЕ
        #                 ключи, созданные в демо-аккаунте)
        # Если перепутать контур и ключи, биржа отвечает ErrCode 10003 «API key is invalid»
        # на каждый place_order — ордера в боевом аккаунте не появятся.
        self.demo = bool(demo)
        self.session = HTTP(
            testnet=self.testnet,
            api_key=api_key,
            api_secret=api_secret,
            recv_window=60000,
            demo=self.demo
        )
        self.total_balance = 0.0
        self.is_cycle_active = False
        self.active_sell_orders = []
        self.next_buy_order_id = None
        self.start_price = 0.0
        self.current_buy_budget = 0.0
        self.total_profit = 0.0
        self.order_purchase_prices = {}
        self.start_time = 0.0
        # Число запущенных торговых циклов (для уведомлений: запуск vs перезапуск).
        self.cycle_count = 0

        # Дополнительные поля для надёжности страховочного BUY и синхронизации потоков.
        self.last_buy_price = 0.0           # цена последней исполненной покупки (Правило A)
        self._last_insurance_attempt = 0.0  # время последней попытки выставить страховку
        self.stop_requested = False         # флаг остановки из веб-панели
        self.lock = threading.Lock()        # защита от гонки WS-потока и фонового аудита

        # Безопасные значения по умолчанию: если спецификация рынка не загрузится,
        # бот всё равно останется в консистентном состоянии и не упадёт с AttributeError.
        self.price_scale = 2
        self.qty_scale = 6
        self.min_qty = 0.000001
        self.min_notional = 1.0

        self._load_symbol_rules()

    @property
    def environment_label(self):
        """Человекочитаемое имя торгового контура (для логов и статуса панели)."""
        if self.testnet:
            return "TESTNET"
        return "ДЕМО (demo trading)" if self.demo else "РЕАЛЬНЫЙ (mainnet)"

    def verify_api_credentials(self):
        """
        Проверка доступа к API Bybit ДО начала торговли: ключ/секрет должны
        подходить выбранному контуру (боевой или демо).

        Возвращает (True, "") при успехе либо (False, текст ошибки).
        Без этой проверки бот «молча» работал бы: панель показывала «Работает»,
        а биржа отклоняла каждый ордер (например ErrCode 10003).
        """
        try:
            self.session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
            logger.info(f"✅ Проверка API Bybit пройдена. Контур: {self.environment_label}.")
            return True, ""
        except Exception as e:
            return False, str(e)

    def _load_symbol_rules(self):
        try:
            res = self.session.get_instruments_info(category="spot", symbol=self.symbol)
            list_info = res.get("result", {}).get("list", [])
            if not list_info:
                raise ValueError(f"Не удалось найти информацию по паре {self.symbol}")
            
            info = list_info[0]
            tick_size = float(info["priceFilter"]["tickSize"])
            base_precision = float(info["lotSizeFilter"]["basePrecision"])
            
            self.price_scale = int(-math.log10(tick_size)) if tick_size < 1 else 0
            self.qty_scale = int(-math.log10(base_precision)) if base_precision < 1 else 0
            self.min_qty = float(info["lotSizeFilter"]["minOrderQty"])
            self.min_notional = float(info["lotSizeFilter"].get("minOrderAmt", 1.0))
        except Exception as e:
            logger.error(f"Ошибка загрузки спецификации рынка: {e}.")

    def get_usdt_wallet_snapshot(self):
        """
        Снимок USDT-баланса UNIFIED-аккаунта: (walletBalance, locked).
        locked — сумма, замороженная под открытые ордера (её нельзя тратить).
        None — если запрос к бирже не удался, чтобы отличать ошибку от нуля.
        """
        try:
            res = self.session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
            list_info = res.get("result", {}).get("list", [])
            if list_info:
                for c in list_info[0].get("coin", []):
                    if c.get("coin") == "USDT":
                        wallet = float(c.get("walletBalance", 0.0) or 0.0)
                        locked = float(c.get("locked", 0.0) or 0.0)
                        return wallet, locked
            return 0.0, 0.0
        except Exception as e:
            logger.error(f"Не удалось получить баланс с биржи: {e}")
            return None

    def get_wallet_balance_usdt(self):
        """USDT на кошельке (walletBalance). 0.0 при ошибке запроса."""
        snapshot = self.get_usdt_wallet_snapshot()
        if snapshot is None:
            return 0.0
        return snapshot[0]

    def get_free_wallet_balance_usdt(self):
        """Свободный USDT для новых ордеров: walletBalance − locked. 0.0 при ошибке."""
        snapshot = self.get_usdt_wallet_snapshot()
        if snapshot is None:
            return 0.0
        wallet, locked = snapshot
        return max(wallet - locked, 0.0)

    def get_market_price(self):
        """Получение последней цены пары с защитой от сетевых сбоев (retry)."""
        last_err = None
        for attempt in range(1, 4):
            try:
                res = self.session.get_tickers(category="spot", symbol=self.symbol)
                return float(res["result"]["list"][0]["lastPrice"])
            except Exception as e:
                last_err = e
                logger.warning(f"⚠️ Не удалось получить цену {self.symbol} (попытка {attempt}/3): {e}")
                time.sleep(1)
        logger.error(f"❌ Не удалось получить рыночную цену {self.symbol}: {last_err}")
        return 0.0

    def round_price(self, price):
        return round(float(price), self.price_scale)

    def round_qty(self, qty, price):
        qty = round(float(qty), self.qty_scale)
        if qty < self.min_qty:
            qty = self.min_qty
        if (qty * price) < self.min_notional:
            qty = math.ceil((self.min_notional / price) * (10**self.qty_scale)) / (10**self.qty_scale)
        return round(qty, self.qty_scale)
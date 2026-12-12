import os
import logging
import threading
import requests

import database

logger = logging.getLogger("MartingaleWSBot")

# Базовый адрес Bot API Telegram.
TELEGRAM_API_BASE = "https://api.telegram.org"

# Таймаут HTTP-запроса к Telegram (сек): не даём сети подвесить поток.
REQUEST_TIMEOUT = 10

# Реквизиты Telegram. Разрешаются по приоритету:
#   1) заданные явно через configure() (веб-панель / CLI);
#   2) переменные окружения TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID;
#   3) значения по умолчанию из кода (DEFAULT_*).
_config = {"bot_token": "", "chat_id": ""}

# Значения по умолчанию (если не заданы ни полями панели, ни переменными окружения).
# ВНИМАНИЕ: бот-токен — секрет. В публичном репозитории он виден всем, кто имеет
# доступ к исходникам; безопаснее держать его в .env (TELEGRAM_BOT_TOKEN).
DEFAULT_BOT_TOKEN = "9291924557:AAF01z9u5FWr3tRfvtuA4LE2cZpig2-54js"
DEFAULT_CHAT_ID = "@secretwork8"


def configure(bot_token, chat_id):
    """
    Явно задать реквизиты Telegram (вызывает веб-панель при /start).
    Пустые значения игнорируются, чтобы форма не затирала уже настроенный токен.
    """
    if bot_token:
        _config["bot_token"] = str(bot_token).strip()
    if chat_id:
        _config["chat_id"] = str(chat_id).strip()


def _resolve_config():
    """Актуальные реквизиты: поля панели/CLI -> переменные окружения -> значения по умолчанию."""
    token = (_config["bot_token"]
             or os.environ.get("TELEGRAM_BOT_TOKEN", "")
             or DEFAULT_BOT_TOKEN)
    chat = (_config["chat_id"]
            or os.environ.get("TELEGRAM_CHAT_ID", "")
            or DEFAULT_CHAT_ID)
    return str(token).strip(), str(chat).strip()


def is_enabled():
    """Уведомления включены, только если заданы и токен, и chat_id."""
    token, chat = _resolve_config()
    return bool(token and chat)


def send_telegram_message(text):
    """
    Отправка текста в Telegram через Bot API.
    Никогда не бросает исключение наверх: сбой уведомления не должен ломать
    торговлю. Возвращает True при успешной отправке.
    """
    token, chat = _resolve_config()
    if not (token and chat):
        return False
    try:
        url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
        resp = requests.post(
            url,
            data={
                "chat_id": chat,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.error(f"❌ Telegram ответил {resp.status_code}: {resp.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.error(f"❌ Не удалось отправить уведомление в Telegram: {e}")
        return False


# --- Форматирование чисел для сообщений --------------------------------------

def _fmt_num(value):
    """Число без лишних нулей (цена, объём): 2500.0 -> '2500', 0.002500 -> '0.0025'."""
    try:
        text = f"{float(value):.8f}".rstrip("0").rstrip(".")
        return text or "0"
    except (TypeError, ValueError):
        return str(value)


def _fmt_money(value):
    """Денежная сумма с двумя знаками и пробелом как разделителем тысяч."""
    try:
        return f"{float(value):,.2f}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def _fmt_signed(value):
    """Знаковая денежная сумма с четырьмя знаками (для профита)."""
    try:
        return f"{float(value):+,.4f}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def _base_coin(symbol):
    """Имя базовой монеты пары: ETHUSDT -> ETH."""
    symbol = str(symbol)
    return symbol[:-4] if symbol.endswith("USDT") else symbol


# --- Асинхронная доставка ----------------------------------------------------

def _dispatch(worker, *args):
    """
    Асинхронная отправка: сеть (запрос свободного баланса и сам Telegram) уходит
    в отдельный daemon-поток. Так торговый поток и аудит не блокируются и не
    держат bot.lock из-за уведомлений.
    """
    if not is_enabled():
        return
    threading.Thread(target=worker, args=args, daemon=True).start()


def _wallet_and_profit(bot):
    """
    Свободный USDT на кошельке и общий профит по паре — общие данные для всех
    уведомлений. Любая ошибка чтения не должна ломать отправку сообщения.
    """
    try:
        free = bot.get_free_wallet_balance_usdt()
    except Exception:
        free = 0.0
    try:
        total_profit = database.get_total_profit(bot.symbol)
    except Exception:
        total_profit = getattr(bot, "total_profit", 0.0)
    return free, total_profit


def _send_buy(bot, price, qty, source):
    try:
        free, total_profit = _wallet_and_profit(bot)
        value = float(price) * float(qty)
        text = "\n".join([
            "🟢 <b>ИСПОЛНЕНА ПОКУПКА</b> (страховочный BUY)",
            f"Пара: {bot.symbol}",
            f"Цена: {_fmt_num(price)}",
            f"Объём: {_fmt_num(qty)} {_base_coin(bot.symbol)} (≈ {_fmt_money(value)} USDT)",
            f"Источник: {source}",
            "──────────────",
            f"💵 Свободно USDT: {_fmt_money(free)}",
            f"📈 Общий профит: {_fmt_signed(total_profit)} USDT",
        ])
        send_telegram_message(text)
    except Exception as e:
        logger.error(f"Ошибка формирования уведомления о покупке: {e}")


def _send_sell(bot, price, qty, profit, purchase_price, source):
    try:
        free, total_profit = _wallet_and_profit(bot)
        lines = [
            "🔴 <b>ИСПОЛНЕНА ПРОДАЖА</b> (Тейк-Профит)",
            f"Пара: {bot.symbol}",
            f"Цена продажи: {_fmt_num(price)}",
            f"Объём: {_fmt_num(qty)} {_base_coin(bot.symbol)}",
        ]
        if purchase_price:
            lines.append(f"Цена закупки: {_fmt_num(purchase_price)}")
        lines.append(f"💰 Профит сделки: {_fmt_signed(profit)} USDT")
        lines.append(f"Источник: {source}")
        lines.append("──────────────")
        lines.append(f"💵 Свободно USDT: {_fmt_money(free)}")
        lines.append(f"📈 Общий профит: {_fmt_signed(total_profit)} USDT")
        send_telegram_message("\n".join(lines))
    except Exception as e:
        logger.error(f"Ошибка формирования уведомления о продаже: {e}")


def _send_cycle(bot, restart, reason):
    try:
        free, total_profit = _wallet_and_profit(bot)
        title = ("🔄 <b>ПЕРЕЗАПУСК ТОРГОВОГО ЦИКЛА</b>" if restart
                 else "🚀 <b>ЗАПУСК ТОРГОВОГО ЦИКЛА</b>")
        lines = [
            title,
            f"Пара: {bot.symbol}",
            f"Капитал цикла: {_fmt_money(bot.total_balance)} USDT",
            f"Цена старта: {_fmt_num(bot.start_price)}",
        ]
        if reason:
            lines.append(f"Причина: {reason}")
        lines.append("──────────────")
        lines.append(f"💵 Свободно USDT: {_fmt_money(free)}")
        lines.append(f"📈 Общий профит: {_fmt_signed(total_profit)} USDT")
        send_telegram_message("\n".join(lines))
    except Exception as e:
        logger.error(f"Ошибка формирования уведомления о цикле: {e}")


# --- Публичные точки входа (их вызывают ядро и аудит) ------------------------

def notify_buy_filled(bot, price, qty, source="WebSocket"):
    """Уведомление об исполнении покупки (страховочный/мартингейл BUY)."""
    _dispatch(_send_buy, bot, price, qty, source)


def notify_sell_filled(bot, price, qty, profit, purchase_price=None, source="WebSocket"):
    """Уведомление об исполнении продажи (Тейк-Профит) с профитом по сделке."""
    _dispatch(_send_sell, bot, price, qty, profit, purchase_price, source)


def notify_cycle_started(bot, restart=False, reason=""):
    """Уведомление о старте/перезапуске торгового цикла."""
    _dispatch(_send_cycle, bot, restart, reason)

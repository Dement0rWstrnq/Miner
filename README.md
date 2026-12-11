# Bybit Spot Martingale Grid Bot

Торговый бот для **спотового** рынка Bybit, реализующий стратегию
**мартингейл + сетка**. Дополняется Flask-веб-панелью для запуска, остановки и
мониторинга. Состояние (активная сетка, история сделок, статус) хранится в
**MongoDB**.

## Требования

- Python 3.10+ (разрабатывалось на 3.15), Windows.
- MongoDB на `mongodb://localhost:27017/` (для боевого запуска и веб-панели).
- Зависимости: см. `requirements.txt`.

## Установка

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Запуск

```powershell
# Боевой/демо запуск бота (CLI + приватный WebSocket)
$env:BYBIT_API_KEY="..."; $env:BYBIT_API_SECRET="..."; $env:BYBIT_SYMBOL="ETHUSDT"
.\.venv\Scripts\python.exe main.py

# Демо-контур Bybit (api-demo.bybit.com) — нужны ОТДЕЛЬНЫЕ демо-ключи
$env:BYBIT_DEMO="1"; .\.venv\Scripts\python.exe main.py

# Веб-панель управления: http://localhost:5000
.\.venv\Scripts\python.exe app.py

# Smoke-тест ядра на моках (без сети)
.\.venv\Scripts\python.exe test_bot.py

# Просмотр содержимого MongoDB
.\.venv\Scripts\python.exe view_db.py
```

## Контур торговли: боевой счёт или демо Bybit

У Bybit **два независимых контура** с разными API-ключами:

| Контур | Адрес API | Ключи |
|---|---|---|
| Боевой счёт (по умолчанию) | `https://api.bybit.com` | из основного аккаунта |
| Демо-режим (demo trading) | `https://api-demo.bybit.com` | созданные в демо-аккаунте Bybit |

Переключение:

- **Веб-панель** — чекбокс «🧪 Демо-режим (demo trading)» в настройках запуска.
- **CLI** — переменная окружения `BYBIT_DEMO=1`.

Если передать ключ не из того контура, биржа отвечает `ErrCode 10003`
(«API key is invalid») на каждый ордер, и на счёте ничего не появится. Поэтому
перед торговлей бот вызывает `verify_api_credentials()`: при неверных ключах в
статусе панели сразу появляется «Ошибка: ключ не подходит для контура ... 🔴»,
а не ложное «Работает 🟢».

## Бэктест на исторических свечах

```powershell
.\.venv\Scripts\python.exe backtest_engine.py                                  # ETHUSDT, часовые свечи, год
.\.venv\Scripts\python.exe backtest_engine.py --days 90 --interval 15 --verbose
.\.venv\Scripts\python.exe backtest_engine.py --drop-ws 0.3                    # проверка резервного аудита
.\.venv\Scripts\python.exe backtest_engine.py --synthetic --days 30            # офлайн, без сети
```

Бэктест скачивает реальную историю свечей Bybit (кэш в `backtest_cache/`),
подменяет MongoDB in-memory заглушкой (боевые данные не затрагиваются) и
прокручивает через виртуальную биржу **реальный код бота**.

## Архитектура

`MartingaleGridBot` — один класс, собранный из четырёх миксинов множественным
наследованием (`bot/__init__.py`), плюс веб-слой и слой БД.

| Слой / модуль | Роль |
|---|---|
| `bot/core.py` — **BotCore** | сессия Bybit HTTP (`demo=<флаг>`: `False` — `api.bybit.com`, `True` — `api-demo.bybit.com`), проверка ключа `verify_api_credentials`, спецификации пары, округления (`round_price` / `round_qty`), `get_market_price`, `get_wallet_balance_usdt` |
| `bot/orders.py` — **BotOrders** | `place_order_safe` (дробление крупных ордеров, запись лимитников в Mongo), `cancel_all_orders` |
| `bot/cycles.py` — **BotCycles** | `recover_state_from_exchange` («Подсейв»: синхронизация БД ↔ биржа при рестарте), `start_new_cycle`, `place_insurance_buy` |
| `bot/websocket.py` — **BotWebSocket** | `handle_ws_message` — реакция на `Filled` / `PartiallyFilled` / `Cancelled` из order-stream |
| `web/routes.py` | Flask Blueprint (`/`, `/start`, `/stop`, `/status`, `/klines`) + `STATE` |
| `web/background.py` | `run_bot_in_background` (фоновый цикл) и `run_single_audit` (один тик резервного аудита) |
| `database.py` | MongoDB: коллекции `trades`, `active_grid`, `system_status` |

Ключевые принципы:

- **Общее состояние — MongoDB.** Flask и поток бота не делят память, а
  синхронизируются через `system_status`. Важно: запускать `app.py` с
  `use_reloader=False`, иначе поток бота продублируется.
- **Резервный аудит.** Раз в секунду `run_single_audit` сверяет открытые ордера
  биржи со слепком в Mongo; если ордер исчез — считает его исполненным и
  выставляет тейк-профит / двигает сетку. Это страховка на случай падения
  WebSocket. Тот же код переиспользует бэктест, поэтому правила A/B живут в
  одном месте и не дублируются.
- **Все ордера — через `place_order_safe`**, чтобы каждый лимитник попадал в
  Mongo `active_grid` и оставался согласованным со стаканом биржи.

## График цены на веб-панели

Над таблицей активной сетки панель рисует график, похожий на биржевой
(TradingView **Lightweight Charts 4.2.0**, подключается с CDN в браузере):

- **Свечи/цена** — публичный market-data Bybit через `GET /klines`
  (API-ключи не нужны), опрос раз в 4 секунды, кэш на сервере 3 секунды.
  Таймфреймы: 1м, 5м, 15м, 1ч, 4ч, 1д; режим «Свечи» или «Линия».
- **Наши ордера** — горизонтальные линии на графике: 🟢 зелёные `BUY`,
  🔴 красные `SELL` (данные из Mongo `active_grid` через `/status`).
  Клик по строке в таблице активной сетки подсвечивает цену ордера жёлтым.
- **Исполненные сделки** — маркеры из истории Mongo `trades` (стрелки над/под
  баром с профитом), поле `ts` в `/status`.
- В шапке карточки — текущая цена и изменение за 24 часа.

График работает и при остановленном боте; если CDN недоступен, выводится
предупреждение, а остальная панель продолжает работать.

## Торговая логика

- Первая **рыночная** покупка — **20%** капитала цикла.
- **Сетка продаж**: 4 уровня с шагом `start_price * (1 + 0.011 * i)` (+1.1%…+4.4%).
- **Тейк-профит** после страховочной покупки: `exec_price * (1 + 0.011)`.
- **Правило A** (сработала покупка, цена пошла вниз): следующий страховочный
  BUY — на **0.9%** ниже цены исполненной покупки.
- **Правило B** (сработала продажа, цена пошла вверх): BUY переставляется на
  **1.5%** ниже ближайшей продажи и **только вверх**.
- **Мартингейл**: объём следующей покупки ×**1.2**.
- Комиссия спота Bybit в расчётах — **0.1%**. Первая страховка — **5%** капитала.

## Структура

```
bot/                 # ядро бота: миксины MartingaleGridBot
│   ├── core.py      # BotCore  — сессия, спецификации, округления, баланс
│   ├── orders.py    # BotOrders — place_order_safe, cancel_all_orders
│   ├── cycles.py    # BotCycles — Подсейв, start_new_cycle, страховка
│   └── websocket.py # BotWebSocket — обработка order-stream
web/
│   ├── routes.py    # Flask Blueprint: /, /start, /stop, /status, /klines + STATE
│   └── background.py# фоновый цикл + run_single_audit (резервный аудит)
templates/index.html # панель: AJAX-опрос /status (1 сек) + график свечей с ордерами
main.py              # CLI-запуск бота + приватный WebSocket
app.py               # Flask-приложение (порт 5000)
database.py          # слой MongoDB (trades / active_grid / system_status)
backtest_engine.py   # офлайн-бэктест (реальные свечи + мок биржи)
test_bot.py          # smoke-тест ядра на моках
view_db.py           # просмотр MongoDB в консоли
backtest_cache/      # кэш скачанных свечей (генерируется, можно удалять)
.clinerules          # правила и контекст проекта (читать перед правками)
```

## Правила проекта `.clinerules`

Файл [`.clinerules`](.clinerules) — это контекст и правила проекта: соглашения
кода, торговая логика и константы, схема MongoDB, описание слоёв, известные
проблемы и подводные камни, а также рабочий процесс (тесты и бэктест). Он
рассчитан в первую очередь на ИИ-агента и новых разработчиков и помогает
держать проект консистентным при доработках.

Перед правкой ядра бота стоит просмотреть:

- §5 — торговая логика и константы;
- §9 — известные проблемы и подводные камни;
- §10 — рабочий процесс и проверки (`python test_bot.py`, бэктест).

## Секреты

API-ключи **не хранятся в коде** — задаются переменными окружения
`BYBIT_API_KEY` / `BYBIT_API_SECRET` перед запуском `main.py`.
Файлы `.env`, логи и виртуальное окружение исключены через `.gitignore`.
